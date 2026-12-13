"""Run only against an explicitly supplied disposable local PostgreSQL fixture."""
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
from sqlalchemy.orm import Session

from app.api.v1.routes_welfare_team import MemberChange, update_member
from app.db.models.user import User
from app.db.models.port import Port
from app.db.models.port_geography import PortGeography
from app.services.welfare_access import may_access_welfare_aggregate
from app.db.models.welfare_organization import WelfareMembership, WelfareOrganization, WelfareOrganizationAudit, WelfareScope, WelfareScopePort


@pytest.fixture
def postgres_fixture():
    url = os.environ.get("WELFARE_TEAM_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set WELFARE_TEAM_TEST_DATABASE_URL to the disposable local fixture database")
    parsed = make_url(url)
    if (parsed.get_backend_name(), parsed.host, parsed.port, parsed.database, parsed.username) not in {
        ("postgresql", "127.0.0.1", 58684, "welfare_fixture", "postgres"),
        ("postgresql", "127.0.0.1", 55957, "company_ops_fixture", "fixture"),
    }:
        pytest.fail("Refusing to run outside the designated disposable local fixture")
    schema = f"test_welfare_team_{uuid4().hex}"
    control = create_engine(url)
    with control.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    try:
        for model in (User, Port, PortGeography, WelfareOrganization, WelfareScope, WelfareScopePort, WelfareMembership, WelfareOrganizationAudit):
            model.__table__.create(engine)
        with Session(engine) as db:
            now = datetime.now(timezone.utc)
            db.add_all([User(id=i, email=f"user{i}@example.test", hashed_password="test") for i in (1, 2)])
            db.flush()
            db.add(WelfareOrganization(id=1, legal_name="Fixture", normalized_name="FIXTURE", status="ACTIVE", verified_at=now, verified_by_user_id=1))
            db.flush()
            db.add(WelfareScope(organization_id=1, countries=["IN"], modules=["overview"], data_categories=["calls"], aggregate_levels=["port"], export_allowed=True, effective_from=now - timedelta(days=1)))
            db.add(Port(id=1, name="Fixture Port", code="fixture", canonical_key="fixture"))
            db.flush()
            db.add(PortGeography(port_id=1, country_code="IN", evidence_reference="reviewed", updated_by_user_id=1))
            db.flush()
            db.add(WelfareScopePort(organization_id=1, port_id=1))
            db.add_all([WelfareMembership(id=i, organization_id=1, user_id=i, role="ADMIN", enabled=True) for i in (1, 2)])
            db.commit()
        yield engine
    finally:
        engine.dispose()
        with control.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        control.dispose()


def test_concurrent_admin_removals_preserve_one_active_admin(postgres_fixture):
    engine = postgres_fixture
    for _ in range(5):
        with Session(engine) as db:
            for member in db.query(WelfareMembership).all():
                member.role, member.enabled = "ADMIN", True
            db.query(WelfareOrganizationAudit).delete()
            db.commit()
        barrier = Barrier(2)

        def remove_other(actor_id):
            with Session(engine) as db:
                barrier.wait(timeout=10)
                try:
                    update_member(1, 3 - actor_id, MemberChange(role="VIEWER", enabled=True), Response(), db, SimpleNamespace(id=actor_id))
                    return 200
                except HTTPException as error:
                    db.rollback()
                    return error.status_code

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(remove_other, (1, 2)))
        assert sorted(results) == [200, 404]
        with Session(engine) as db:
            assert db.query(WelfareMembership).filter_by(organization_id=1, role="ADMIN", enabled=True).count() == 1
            assert db.query(WelfareOrganizationAudit).count() == 1


@pytest.mark.parametrize("change", ["demote", "disable", "suspend"])
def test_aggregate_and_access_removal_serialize_on_organization(postgres_fixture, change):
    engine = postgres_fixture
    started = Event()
    params = {"user_id": 2, "organization_id": 1, "module": "overview", "data_category": "calls", "aggregate_level": "port", "port_ids": {1}, "export": change == "demote", "lock": True}
    def revoke():
        with Session(engine) as db:
            started.set()
            if change in ("demote", "disable"):
                update_member(1, 2, MemberChange(role="VIEWER" if change == "demote" else "ADMIN", enabled=change == "demote"), Response(), db, SimpleNamespace(id=1))
            else:
                organization = db.query(WelfareOrganization).filter_by(id=1).with_for_update().one()
                organization.status = "SUSPENDED"
                db.commit()
    with Session(engine) as reader:
        assert may_access_welfare_aggregate(reader, **params)
        with ThreadPoolExecutor(max_workers=1) as workers:
            future = workers.submit(revoke)
            assert started.wait(timeout=5)
            with pytest.raises(TimeoutError):
                future.result(timeout=0.25)
            reader.commit()
            future.result(timeout=5)
    with Session(engine) as db:
        assert not may_access_welfare_aggregate(db, **params)
