"""Profile trust boundaries and concurrency in UUID-isolated PostgreSQL schemas."""
import os
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from datetime import datetime, timedelta, timezone
from threading import Barrier, Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException, Response
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from app.api.v1 import routes_welfare_profile as profile, routes_welfare_team as team
from app.db.models.user import User
from app.db.models.welfare_organization import WelfareMembership, WelfareOrganization, WelfareOrganizationAudit, WelfareScope
from app.db.models.welfare_profile import WelfareProfile, WelfareProfileAudit
from test_welfare_onboarding_migration import revision
from test_welfare_profile import image_content


@pytest.fixture
def profile_postgres():
    url = os.environ.get("WELFARE_PROFILE_POSTGRES_URL")
    if not url:
        pytest.skip("Set WELFARE_PROFILE_POSTGRES_URL to the designated disposable fixture")
    parsed = make_url(url)
    if (parsed.get_backend_name(), parsed.host, parsed.port, parsed.database, parsed.username) != (
        "postgresql", "127.0.0.1", 55957, "company_ops_fixture", "fixture"
    ):
        pytest.fail("Refusing to run outside the designated disposable local fixture")
    schema = f"test_welfare_profile_{uuid4().hex}"
    control = create_engine(url)
    with control.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema} -clock_timeout=5000 -cstatement_timeout=10000"})
    try:
        for model in (User, WelfareOrganization, WelfareScope, WelfareMembership, WelfareOrganizationAudit):
            model.__table__.create(engine)
        with engine.begin() as connection:
            migration = revision("s5a6b7c8d9e0_welfare_profile_branding.py", connection)
            migration.upgrade()
            migration.upgrade()
        with Session(engine) as db:
            now = datetime.now(timezone.utc)
            db.add_all([User(id=n, email=f"fixture{n}@example.com", hashed_password="fixture") for n in range(1, 6)])
            db.flush()
            db.add_all([WelfareOrganization(id=n, legal_name=f"Legal {n}", normalized_name=f"LEGAL {n}", status="ACTIVE", verified_at=now, verified_by_user_id=1) for n in (1, 2)])
            db.flush()
            db.add_all([WelfareScope(organization_id=n, countries=["IN"], modules=[], data_categories=[], aggregate_levels=[], effective_from=now-timedelta(days=1)) for n in (1, 2)])
            for organization, user, role in [(1, 1, "ADMIN"), (2, 2, "ADMIN"), (1, 3, "ANALYST"), (1, 4, "VIEWER"), (1, 5, "ADMIN")]:
                db.add(WelfareMembership(organization_id=organization, user_id=user, role=role, enabled=True))
            db.commit()
        yield engine
    finally:
        engine.dispose()
        with control.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        control.dispose()


def test_migrated_audit_rejects_update_and_delete(profile_postgres):
    with Session(profile_postgres) as db:
        profile.update_profile(1, profile.ProfileIn(display_name="Recorded"), Response(), db, SimpleNamespace(id=1))
    for sql in ("UPDATE welfare_profile_audit SET action='FORGED'", "DELETE FROM welfare_profile_audit"):
        with profile_postgres.begin() as connection:
            with pytest.raises(DBAPIError, match="audit history cannot be changed"):
                connection.execute(text(sql))
            connection.rollback()
    with Session(profile_postgres) as db:
        assert db.query(WelfareProfileAudit).one().action == "PROFILE_UPDATED"
        assert db.get(WelfareProfile, 1).display_name == "Recorded"


def test_current_roles_and_tenant_logos_are_isolated(profile_postgres):
    with Session(profile_postgres) as db:
        first = profile.update_logo(1, profile.LogoIn(content=image_content("red")), Response(), db, SimpleNamespace(id=1))
        second = profile.update_logo(2, profile.LogoIn(content=image_content("blue")), Response(), db, SimpleNamespace(id=2))
        assert first["logo"] != second["logo"]
        for user in (3, 4):
            assert profile.get_profile(1, Response(), db, SimpleNamespace(id=user))["logo"] == first["logo"]
            with pytest.raises(HTTPException) as denied:
                profile.update_logo(1, profile.LogoIn(content=image_content()), Response(), db, SimpleNamespace(id=user))
            assert denied.value.status_code == 404
            db.rollback()
            with pytest.raises(HTTPException):
                profile.list_activity(1, Response(), 0, 25, db, SimpleNamespace(id=user))
            db.rollback()
        for operation in (
            lambda: profile.get_profile(1, Response(), db, SimpleNamespace(id=2)),
            lambda: profile.remove_logo(1, Response(), db, SimpleNamespace(id=2)),
            lambda: profile.update_profile(1, profile.ProfileIn(display_name="Other tenant"), Response(), db, SimpleNamespace(id=2)),
        ):
            with pytest.raises(HTTPException) as denied:
                operation()
            assert denied.value.status_code == 404
            db.rollback()
        assert profile.get_profile(1, Response(), db, SimpleNamespace(id=1))["logo"] == first["logo"]
        assert profile.get_profile(2, Response(), db, SimpleNamespace(id=2))["logo"] == second["logo"]
        assert db.query(WelfareProfileAudit).count() == 2


def test_profile_and_audit_are_atomic_on_real_foreign_key_failure(profile_postgres, monkeypatch):
    with Session(profile_postgres) as db:
        profile.update_profile(1, profile.ProfileIn(display_name="Original"), Response(), db, SimpleNamespace(id=1))
    def invalid_audit(db, organization_id, actor_id, action, previous, current):
        db.add(WelfareProfileAudit(organization_id=organization_id, actor_id=999999, action=action, previous=previous, current=current))
    monkeypatch.setattr(profile, "audit", invalid_audit)
    with Session(profile_postgres) as db:
        with pytest.raises(IntegrityError):
            profile.update_profile(1, profile.ProfileIn(display_name="Must roll back"), Response(), db, SimpleNamespace(id=1))
        db.rollback()
        assert db.get(WelfareProfile, 1).display_name == "Original"
        assert db.query(WelfareProfileAudit).count() == 1


@pytest.mark.parametrize("change", ["demote", "disable", "suspend"])
def test_waiting_logo_write_rechecks_access_after_organization_lock(profile_postgres, change):
    started = Event()
    def write_logo():
        with Session(profile_postgres) as db:
            started.set()
            try:
                profile.update_logo(1, profile.LogoIn(content=image_content()), Response(), db, SimpleNamespace(id=5))
                return 200
            except HTTPException as error:
                db.rollback()
                return error.status_code
    with Session(profile_postgres) as writer:
        organization = team.current_admin(writer, 1, 1)
        with ThreadPoolExecutor(max_workers=1) as workers:
            pending = workers.submit(write_logo)
            assert started.wait(5)
            with pytest.raises(TimeoutError):
                pending.result(timeout=0.2)
            if change == "suspend":
                organization.status = "SUSPENDED"
                writer.commit()
            else:
                member = writer.query(WelfareMembership).filter_by(organization_id=1, user_id=5).one()
                team.update_member(1, member.id, team.MemberChange(role="VIEWER" if change == "demote" else "ADMIN", enabled=change != "disable"), Response(), writer, SimpleNamespace(id=1))
            assert pending.result(timeout=5) == 404
    with Session(profile_postgres) as db:
        assert db.get(WelfareProfile, 1) is None
        assert db.query(WelfareProfileAudit).count() == 0


def test_simultaneous_first_profile_and_logo_creation_preserve_both(profile_postgres):
    barrier = Barrier(2)
    def update_details():
        with Session(profile_postgres) as db:
            barrier.wait(5)
            return profile.update_profile(1, profile.ProfileIn(display_name="Concurrent"), Response(), db, SimpleNamespace(id=1))
    def update_logo():
        with Session(profile_postgres) as db:
            barrier.wait(5)
            return profile.update_logo(1, profile.LogoIn(content=image_content()), Response(), db, SimpleNamespace(id=1))
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = [workers.submit(update_details), workers.submit(update_logo)]
        for result in results:
            result.result(timeout=10)
    with Session(profile_postgres) as db:
        saved = db.get(WelfareProfile, 1)
        assert saved.display_name == "Concurrent" and saved.logo_png
        assert {audit.action for audit in db.query(WelfareProfileAudit)} == {"PROFILE_UPDATED", "LOGO_UPDATED"}
