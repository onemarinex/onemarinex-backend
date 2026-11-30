"""Invitation delivery truthfulness, isolated on in-memory SQLite; mail is mocked.

Covers the shared contract used by member invites and the onboarding
first-admin invite (F13-02): the invitation commits before any email is sent;
the delivery outcome is recorded on it; a refused or failed send revokes that
undelivered link, keeps any earlier link usable, is audited, and says 503.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.v1 import routes_company_onboarding as onboarding, routes_company_staff as staff
from app.api.v1.routes_auth import get_current_user
from app.api.v1.routes_shipping_company import current_company_member
from app.db.models.company_invitation import CompanyInvitation
from app.db.models.company_profile import CompanyOnboardingDraft, CompanyProfile
from app.db.models.shipping_company import CompanyAuditEvent, CompanyUserMembership, ShippingCompany
from app.db.models.user import User
from app.db.session import get_db
from app.services import email as mail

DRAFT = dict(
    legal_name="New Shipping Company", country="India", registration_number="REG",
    address="Registered address", representative_name="Rep", email="NewAdmin@Example.com",
    evidence_type="company_register", evidence_reference="PROOF", authority_evidence="Checked",
)


@pytest.fixture
def api():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    for model in (User, ShippingCompany, CompanyUserMembership, CompanyAuditEvent,
                  CompanyProfile, CompanyOnboardingDraft, CompanyInvitation):
        model.__table__.create(engine)
    with Session(engine) as db:
        db.add_all([
            User(id=1, email="sa@example.invalid", hashed_password="x", role="superadmin"),
            User(id=2, email="admin@example.invalid", hashed_password="x"),
            ShippingCompany(id=10, legal_name="Existing Co", normalized_name="EXISTING CO", status="VERIFIED"),
            CompanyUserMembership(id=20, company_id=10, user_id=2, role="ADMIN", enabled=True),
        ])
        db.commit()
        actor = {"user": db.get(User, 1)}
        app = FastAPI()
        app.include_router(onboarding.router, prefix="/onboarding")
        app.include_router(staff.router, prefix="/staff")
        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[get_current_user] = lambda: actor["user"]
        app.dependency_overrides[current_company_member] = lambda: (
            db.get(ShippingCompany, 10), db.get(CompanyUserMembership, 20))
        with TestClient(app, raise_server_exceptions=False) as client:
            yield client, db, actor
    engine.dispose()


def failures(db):
    return [(e.target_type, e.target_id, e.company_id, e.after_state)
            for e in db.query(CompanyAuditEvent).filter_by(action="invitation_delivery_failed")]


def complete(client, send):
    draft = client.post("/onboarding", json=DRAFT).json()
    with patch.object(mail, "is_configured", return_value=True), \
            patch.object(mail, "send_email", **send) as sent:
        return draft["id"], client.post(f"/onboarding/{draft['id']}/complete"), sent


def test_onboarding_first_admin_invite_accepted(api):
    client, db, _ = api
    draft_id, response, sent = complete(client, {"return_value": True})
    assert response.status_code == 200
    assert response.json()["status"] == "COMPLETED"
    assert sent.call_count == 1 and "/company-invitation#" in sent.call_args.args[2]
    company_id = response.json()["company_id"]
    invitation = db.query(CompanyInvitation).filter_by(company_id=company_id).one()
    assert (invitation.email, invitation.role) == ("newadmin@example.com", "ADMIN")
    assert db.query(CompanyAuditEvent).filter_by(action="initial_administrator_invited").count() == 1
    assert failures(db) == []


@pytest.mark.parametrize("send", [{"return_value": False}, {"side_effect": OSError("smtp down")}],
                         ids=["refused", "raised"])
def test_onboarding_first_admin_invite_failure_is_recorded_and_recoverable(api, send):
    client, db, _ = api
    draft_id, response, _ = complete(client, send)
    assert response.status_code == 503
    assert "not sent" in response.json()["detail"]
    db.expire_all()
    # F13-02: onboarding committed first; only the undelivered link is revoked.
    assert db.get(CompanyOnboardingDraft, draft_id).status == "COMPLETED"
    company = db.query(ShippingCompany).filter_by(normalized_name="NEW SHIPPING COMPANY").one()
    invitation = db.query(CompanyInvitation).one()
    assert (invitation.delivery_status, invitation.delivery_attempts) == ("FAILED", 1)
    assert invitation.revoked_at is not None
    assert db.query(CompanyAuditEvent).filter_by(action="initial_administrator_invited").count() == 0
    assert failures(db) == [("company_onboarding_draft", draft_id, company.id,
                             {"email": "newadmin@example.com", "role": "ADMIN"})]
    status = client.get(f"/onboarding/{draft_id}").json()["first_admin_invitation"]
    assert (status["delivery_status"], status["can_resend"]) == ("FAILED", True)
    # Completing again is a no-op; the first-admin resend is the recovery path.
    with patch.object(mail, "is_configured", return_value=True), \
            patch.object(mail, "send_email", return_value=True) as sent:
        again = client.post(f"/onboarding/{draft_id}/complete")
        assert again.status_code == 200 and sent.call_count == 0
        retry = client.post(f"/onboarding/{draft_id}/invitation/resend")
    assert retry.status_code == 201 and sent.call_count == 1
    assert retry.json()["first_admin_invitation"]["delivery_status"] == "SENT"
    db.expire_all()
    assert db.query(CompanyInvitation).filter_by(revoked_at=None).count() == 1


def test_commit_failure_sends_nothing(api):
    """The defect itself: a transaction that does not commit must not email a link."""
    client, db, actor = api
    actor["user"] = db.get(User, 2)
    original = db.commit
    calls = {"n": 0}

    def failing_commit():
        calls["n"] += 1
        if calls["n"] == 1:
            db.rollback()
            raise RuntimeError("database unavailable")
        return original()

    with patch.object(mail, "is_configured", return_value=True), \
            patch.object(mail, "send_email", return_value=True) as sent, \
            patch.object(db, "commit", side_effect=failing_commit):
        response = client.post("/staff/invitations", json={"email": "Crew@Example.com"})
    assert response.status_code == 500
    assert sent.call_count == 0
    assert db.query(CompanyInvitation).count() == 0


def test_member_invite_success_records_delivery_and_supersedes_older_link(api):
    client, db, actor = api
    actor["user"] = db.get(User, 2)
    with patch.object(mail, "is_configured", return_value=True), \
            patch.object(mail, "send_email", return_value=True):
        first = client.post("/staff/invitations", json={"email": "Crew@Example.com"})
        second = client.post("/staff/invitations", json={"email": "Crew@Example.com"})
    assert first.status_code == second.status_code == 201
    assert second.json()["delivery_status"] == "SENT"
    db.expire_all()
    rows = db.query(CompanyInvitation).order_by(CompanyInvitation.id).all()
    assert [(r.delivery_status, r.delivery_attempts, r.revoked_at is None) for r in rows] == [
        ("SENT", 1, False), ("SENT", 1, True)]
    assert db.query(CompanyAuditEvent).filter_by(action="invitation_sent", target_id=rows[1].id).count() == 1


@pytest.mark.parametrize("send", [{"return_value": False}, {"side_effect": OSError("smtp down")}],
                         ids=["refused", "raised"])
def test_member_invite_failure_uses_same_contract(api, send):
    client, db, actor = api
    actor["user"] = db.get(User, 2)
    with patch.object(mail, "is_configured", return_value=True), \
            patch.object(mail, "send_email", **send):
        response = client.post("/staff/invitations", json={"email": "Crew@Example.com"})
    assert response.status_code == 503
    db.expire_all()
    row = db.query(CompanyInvitation).one()
    assert (row.delivery_status, row.delivery_attempts, row.revoked_at is not None) == ("FAILED", 1, True)
    assert db.query(CompanyAuditEvent).filter_by(action="invitation_sent").count() == 0
    assert failures(db) == [("company_membership", row.id, 10, {"email": "crew@example.com", "role": "VIEWER"})]


# Super Admin recovery of the onboarding first-admin invitation (F13-02, M13-03/04).
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote


def token_in(sent):
    return unquote(sent.call_args.args[2].split("#")[1].split()[0].rstrip("."))


def onboarded(client, db):
    draft_id, response, sent = complete(client, {"return_value": True})
    assert response.status_code == 200
    return draft_id, response.json()["company_id"], token_in(sent)


def resend(client, draft_id, send={"return_value": True}):
    with patch.object(mail, "is_configured", return_value=True), \
            patch.object(mail, "send_email", **send) as sent:
        return client.post(f"/onboarding/{draft_id}/invitation/resend"), sent


def expire(db, company_id):
    for row in db.query(CompanyInvitation).filter_by(company_id=company_id):
        row.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    db.commit()


def accept(client, token):
    return client.post("/staff/invitations/accept",
                       json={"token": token, "name": "New Admin", "password": "secret123"})


def test_expired_first_admin_invitation_is_reissued_once_and_old_link_dies(api):
    client, db, actor = api
    draft_id, company_id, first_token = onboarded(client, db)
    expire(db, company_id)
    status = client.get(f"/onboarding/{draft_id}").json()["first_admin_invitation"]
    assert (status["state"], status["can_resend"], status["email"]) == ("EXPIRED", True, "newadmin@example.com")

    response, sent = resend(client, draft_id)
    assert response.status_code == 201
    assert response.json()["first_admin_invitation"]["state"] == "PENDING"
    assert sent.call_count == 1 and sent.call_args.args[0] == "newadmin@example.com"
    new_token = token_in(sent)
    rows = db.query(CompanyInvitation).filter_by(company_id=company_id).order_by(CompanyInvitation.id).all()
    assert len(rows) == 2 and rows[0].revoked_at and not rows[1].revoked_at
    assert {r.role for r in rows} == {"ADMIN"} and all(r.token_hash != new_token for r in rows)
    assert db.query(CompanyAuditEvent).filter_by(
        action="initial_administrator_reinvited", company_id=company_id, actor_user_id=1).count() == 1

    actor["user"] = None  # invitee has no account yet
    assert accept(client, first_token).status_code == 410
    assert accept(client, new_token).status_code == 200
    assert accept(client, new_token).status_code == 410
    assert db.query(CompanyUserMembership).filter_by(company_id=company_id, role="ADMIN", enabled=True).count() == 1

    actor["user"] = db.get(User, 1)
    assert client.get(f"/onboarding/{draft_id}").json()["first_admin_invitation"]["can_resend"] is False
    blocked, sent = resend(client, draft_id)
    assert blocked.status_code == 409 and sent.call_count == 0


def test_resend_while_pending_supersedes_the_unexpired_link(api):
    client, db, actor = api
    draft_id, company_id, first_token = onboarded(client, db)
    response, _ = resend(client, draft_id)
    assert response.status_code == 201
    actor["user"] = None
    assert accept(client, first_token).status_code == 410


@pytest.mark.parametrize("send", [{"return_value": False}, {"side_effect": OSError("smtp down")}],
                         ids=["refused", "raised"])
def test_failed_resend_keeps_previous_link_and_is_audited(api, send):
    client, db, actor = api
    draft_id, company_id, first_token = onboarded(client, db)
    response, _ = resend(client, draft_id, send)
    assert response.status_code == 503 and "previous link is unchanged" in response.json()["detail"]
    db.expire_all()
    rows = db.query(CompanyInvitation).filter_by(company_id=company_id).order_by(CompanyInvitation.id).all()
    assert [(r.delivery_status, r.revoked_at is None) for r in rows] == [("SENT", True), ("FAILED", False)]
    assert db.query(CompanyAuditEvent).filter_by(action="initial_administrator_reinvited").count() == 0
    assert ("company_membership", rows[1].id, company_id, {"email": "newadmin@example.com", "role": "ADMIN"}) in failures(db)
    actor["user"] = None
    assert accept(client, first_token).status_code == 200


def test_resend_refused_for_non_superadmin_suspended_company_draft_or_taken_address(api):
    client, db, actor = api
    draft = client.post("/onboarding", json=DRAFT).json()
    blocked, sent = resend(client, draft["id"])
    assert blocked.status_code == 409 and sent.call_count == 0  # not completed

    draft_id, company_id, _ = onboarded(client, db)
    actor["user"] = db.get(User, 2)
    assert resend(client, draft_id)[0].status_code == 403
    assert client.get(f"/onboarding/{draft_id}").status_code == 403
    actor["user"] = db.get(User, 1)

    db.get(ShippingCompany, company_id).status = "SUSPENDED"
    db.commit()
    blocked, sent = resend(client, draft_id)
    assert blocked.status_code == 409 and sent.call_count == 0
    db.get(ShippingCompany, company_id).status = "VERIFIED"

    # The invitee joined another company meanwhile: acceptance would fail, so do not send.
    db.add_all([User(id=3, email="newadmin@example.com", hashed_password="x"),
                CompanyUserMembership(company_id=10, user_id=3, role="VIEWER", enabled=True)])
    db.commit()
    blocked, sent = resend(client, draft_id)
    assert blocked.status_code == 409 and sent.call_count == 0
    assert db.query(CompanyInvitation).filter_by(company_id=company_id).count() == 1
