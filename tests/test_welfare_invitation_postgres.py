"""Invitation lock-order proof in an explicitly selected, per-test disposable schema."""
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException, Response
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.api.v1 import routes_welfare_onboarding as onboarding, routes_welfare_team as team
from app.db.models.user import User
from app.db.models.welfare_organization import (WelfareInvitation, WelfareMembership,
    WelfareOnboardingAudit, WelfareOnboardingDraft, WelfareOrganization,
    WelfareOrganizationAudit, WelfareScope)


@pytest.fixture
def invitation_postgres():
    url = os.environ.get("WELFARE_INVITATION_POSTGRES_URL")
    if not url:
        pytest.skip("Set WELFARE_INVITATION_POSTGRES_URL to the designated disposable fixture")
    parsed = make_url(url)
    if (parsed.get_backend_name(), parsed.host, parsed.port, parsed.database, parsed.username) != (
        "postgresql", "127.0.0.1", 55957, "company_ops_fixture", "fixture"
    ):
        pytest.fail("Refusing to run outside the designated disposable local fixture")
    schema = f"test_welfare_invitation_{uuid4().hex}"
    control = create_engine(url)
    with control.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema} -clock_timeout=5000 -cstatement_timeout=10000"})
    try:
        for model in (User, WelfareOrganization, WelfareScope, WelfareMembership, WelfareOnboardingDraft,
                      WelfareOnboardingAudit, WelfareInvitation, WelfareOrganizationAudit):
            model.__table__.create(engine)
        with Session(engine) as db:
            now = datetime.now(timezone.utc)
            db.add(User(id=1, email="admin@example.com", hashed_password="fixture")); db.flush()
            db.add(WelfareOrganization(id=1, legal_name="Fixture", normalized_name="FIXTURE", status="ACTIVE", verified_at=now, verified_by_user_id=1)); db.flush()
            db.add(WelfareScope(organization_id=1, countries=["IN"], modules=["overview"], data_categories=["calls"], aggregate_levels=["port"], effective_from=now - timedelta(days=1)))
            db.add(WelfareMembership(organization_id=1, user_id=1, role="ADMIN", enabled=True))
            db.add(WelfareOnboardingDraft(id=1, organization_id=1, status="COMPLETED", payload={"initial_admin_email": "admin@example.com"}, created_by_user_id=1))
            db.commit()
        yield engine
    finally:
        engine.dispose()
        with control.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        control.dispose()


def test_locked_draft_uses_no_key_update(invitation_postgres):
    from sqlalchemy import event
    statements = []
    def capture(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement)
    event.listen(invitation_postgres, "before_cursor_execute", capture)
    try:
        with Session(invitation_postgres) as db:
            onboarding.load(db, 1, lock=True)
        assert any("FOR NO KEY UPDATE" in statement for statement in statements)
    finally:
        event.remove(invitation_postgres, "before_cursor_execute", capture)


@pytest.mark.parametrize("action, expected", [("suspend", 200), ("recover", 409)])
def test_team_invitation_and_onboarding_draft_lock_do_not_deadlock(invitation_postgres, monkeypatch, action, expected):
    organization_locked, draft_locked = Event(), Event()
    original_audit, original_load = team.audit_invitation, onboarding.load
    monkeypatch.setattr(team.mail, "is_configured", lambda: True)
    monkeypatch.setattr(team.mail, "send_email", lambda *args: True)

    def audit_after_draft_lock(*args):
        organization_locked.set()
        assert draft_locked.wait(5)
        return original_audit(*args)

    def signal_locked_draft(*args, **kwargs):
        row = original_load(*args, **kwargs)
        draft_locked.set()
        return row

    monkeypatch.setattr(team, "audit_invitation", audit_after_draft_lock)
    monkeypatch.setattr(onboarding, "load", signal_locked_draft)

    def invite():
        with Session(invitation_postgres) as db:
            return team.create_invitation(1, team.InvitationCreate(email="new@example.com", role="VIEWER"),
                Response(), db, SimpleNamespace(id=1))["status"]

    def change_organization():
        assert organization_locked.wait(5)
        with Session(invitation_postgres) as db:
            try:
                if action == "suspend":
                    onboarding.suspend_organization(1, onboarding.SuspensionIn(reason="Reviewed"), db, SimpleNamespace(id=1))
                else:
                    onboarding.recover_organization(1, onboarding.RecoveryIn(reason="Reviewed"), db, SimpleNamespace(id=1))
                return 200
            except HTTPException as error:
                db.rollback()
                return error.status_code

    with ThreadPoolExecutor(max_workers=2) as workers:
        invitation = workers.submit(invite)
        changed = workers.submit(change_organization)
        assert invitation.result(timeout=15) == "PENDING"
        assert changed.result(timeout=15) == expected
    with Session(invitation_postgres) as db:
        assert db.query(WelfareInvitation).count() == 1
        assert db.query(WelfareOnboardingAudit).filter_by(action="TEAM_INVITATION_SENT").count() == 1
        assert db.get(WelfareOrganization, 1).status == ("SUSPENDED" if action == "suspend" else "ACTIVE")


def pending_invitation(engine):
    import hashlib
    token = "fixture-invitation-token-with-at-least-32-characters"
    with Session(engine) as db:
        db.add(User(id=2, email="new@example.com", hashed_password="fixture")); db.flush()
        invitation = WelfareInvitation(organization_id=1, email="new@example.com", role="ANALYST",
            token_hash=hashlib.sha256(token.encode()).hexdigest(), invited_by_user_id=1,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=48))
        db.add(invitation); db.commit()
        return invitation.id, token


def accept_token(engine, token):
    with Session(engine) as db:
        try:
            onboarding.accept_invitation(onboarding.AcceptInvitationIn(token=token), SimpleNamespace(cookies={}),
                Response(), db, SimpleNamespace(id=2, email="new@example.com"))
            return 200
        except HTTPException as error:
            db.rollback()
            return error.status_code


@pytest.mark.parametrize("change", ["revoke", "resend"])
def test_acceptance_rechecks_invitation_after_waiting_for_team_change(invitation_postgres, monkeypatch, change):
    from concurrent.futures import TimeoutError
    invitation_id, token = pending_invitation(invitation_postgres)
    monkeypatch.setattr(team.mail, "is_configured", lambda: True)
    monkeypatch.setattr(team.mail, "send_email", lambda *args: True)
    started = Event()
    def accept():
        started.set()
        return accept_token(invitation_postgres, token)
    with Session(invitation_postgres) as writer:
        team.current_admin(writer, 1, 1)
        with ThreadPoolExecutor(max_workers=1) as workers:
            waiting = workers.submit(accept)
            assert started.wait(5)
            with pytest.raises(TimeoutError):
                waiting.result(timeout=0.2)
            if change == "revoke":
                team.revoke_team_invitation(1, invitation_id, Response(), writer, SimpleNamespace(id=1))
            else:
                team.resend_team_invitation(1, invitation_id, Response(), writer, SimpleNamespace(id=1))
            assert waiting.result(timeout=5) == 410
    with Session(invitation_postgres) as db:
        assert db.query(WelfareMembership).filter_by(user_id=2).count() == 0
        assert db.get(WelfareInvitation, invitation_id).revoked_at is not None


def test_simultaneous_acceptance_creates_one_membership(invitation_postgres):
    from threading import Barrier
    _, token = pending_invitation(invitation_postgres)
    barrier = Barrier(2)
    def accept():
        barrier.wait(5)
        return accept_token(invitation_postgres, token)
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = [workers.submit(accept), workers.submit(accept)]
        assert sorted(result.result(timeout=10) for result in results) == [200, 410]
    with Session(invitation_postgres) as db:
        assert db.query(WelfareMembership).filter_by(user_id=2, role="ANALYST", enabled=True).count() == 1
        assert db.query(WelfareOnboardingAudit).filter_by(action="INVITATION_ACCEPTED").count() == 1


def test_simultaneous_initial_admin_recovery_restores_once(invitation_postgres):
    from threading import Barrier
    with Session(invitation_postgres) as db:
        db.get(WelfareOrganization, 1).status = "SUSPENDED"
        db.query(WelfareMembership).one().enabled = False
        db.commit()
    barrier = Barrier(2)
    def recover():
        with Session(invitation_postgres) as db:
            barrier.wait(5)
            try:
                onboarding.recover_organization(1, onboarding.RecoveryIn(reason="Identity rechecked", restore_initial_admin=True), db, SimpleNamespace(id=1))
                return 200
            except HTTPException as error:
                db.rollback()
                return error.status_code
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = [workers.submit(recover), workers.submit(recover)]
        assert sorted(result.result(timeout=10) for result in results) == [200, 409]
    with Session(invitation_postgres) as db:
        assert db.query(WelfareMembership).filter_by(role="ADMIN", enabled=True).count() == 1
        assert db.query(WelfareOrganizationAudit).filter_by(action="INITIAL_ADMIN_RESTORED").count() == 1
        assert db.query(WelfareOnboardingAudit).filter_by(action="RECOVERED").count() == 1
