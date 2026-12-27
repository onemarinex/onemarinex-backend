from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.v1 import routes_welfare_onboarding as routes, routes_welfare_profile, routes_welfare_workspace
from app.api.v1.routes_auth import authorized_workspaces, get_current_user, get_current_user_optional
from app.db.models.shipping_company import ShippingCompany, CompanyUserMembership
from fastapi import Response
from app.db.models.user import User
from app.db.models.port_rule import PortRule
from app.db.models.port import Port
from app.db.models.port_geography import PortGeography
from app.db.models.welfare_organization import (WelfareInvitation, WelfareMembership, WelfareOnboardingAudit,
    WelfareOnboardingDraft, WelfareOrganization, WelfareScope, WelfareScopePort)
from app.db.models.welfare_profile import WelfareProfile, WelfareProfileAudit
from app.db.session import get_db
from app.services.welfare_access import may_access_welfare_aggregate


@pytest.fixture
def api():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    for model in (User, Port, PortGeography, PortRule, ShippingCompany, CompanyUserMembership, WelfareOrganization, WelfareScope, WelfareScopePort, WelfareMembership, WelfareOnboardingDraft, WelfareOnboardingAudit, WelfareInvitation, WelfareProfile, WelfareProfileAudit):
        model.__table__.create(engine)
    with Session(engine) as db:
        db.add_all([User(id=1, email="admin@example.invalid", hashed_password="test"),
            User(id=2, email="invited@example.com", hashed_password="test"),
            Port(id=1, name="Demo", code="demo", canonical_key="demo"),
            PortGeography(port_id=1, country_code="IN", evidence_reference="reviewed", updated_by_user_id=1)])
        db.commit()
        app = FastAPI()
        app.include_router(routes.router, prefix="/drafts")
        app.include_router(routes.invitation_router, prefix="/invitations")
        app.include_router(routes_welfare_workspace.router, prefix="/organizations")
        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1, email="admin@example.invalid", role="superadmin")
        app.dependency_overrides[get_current_user_optional] = lambda: app.dependency_overrides[get_current_user]()
        with TestClient(app, base_url="https://testserver") as client:
            yield client, app, db
    engine.dispose()


def test_draft_lifecycle_is_audited_without_granting_access(api):
    client, _, db = api
    created = client.post("/drafts", json={"legal_name": "Example", "proposed_scope": {"countries": ["IN"], "port_ids": [1], "modules": ["overview"]}})
    assert created.status_code == 201
    draft_id = created.json()["id"]
    assert client.put(f"/drafts/{draft_id}", json={"legal_name": "Updated"}).json()["details"]["legal_name"] == "Updated"
    assert client.post(f"/drafts/{draft_id}/reject", json={"reason": "  "}).status_code == 422
    assert client.post(f"/drafts/{draft_id}/reject", json={"reason": " Evidence needed "}).json()["rejection_reason"] == "Evidence needed"
    assert client.put(f"/drafts/{draft_id}", json={}).status_code == 409
    assert client.post(f"/drafts/{draft_id}/reject", json={"reason": "Again"}).status_code == 409
    assert [row["action"] for row in client.get(f"/drafts/{draft_id}/audit").json()] == ["CREATED", "UPDATED", "REJECTED"]
    assert db.query(WelfareOnboardingDraft).count() == 1
    assert client.get("/drafts").json()["total"] == 1


def test_only_superadmin_can_read_or_modify_drafts(api):
    client, app, db = api
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1, role="crew")
    assert client.get("/drafts").status_code == 403
    assert client.post("/drafts", json={"legal_name": "No access"}).status_code == 403
    assert db.query(WelfareOnboardingDraft).count() == 0


def test_draft_rejects_invalid_scope_and_unknown_fields(api):
    client, _, db = api
    assert client.post("/drafts", json={"proposed_scope": {"port_ids": [-1]}}).status_code == 422
    assert client.post("/drafts", json={"proposed_scope": {"country": "IN"}}).status_code == 422
    assert db.query(WelfareOnboardingDraft).count() == 0


def complete_draft(client):
    data = {"legal_name": "Example Welfare", "organization_type": "nonprofit", "country": "India",
        "registration_number": "123", "contact_name": "Contact", "contact_email": "contact@example.com",
        "evidence_reference": "reviewed evidence", "initial_admin_email": "invited@example.com",
        "proposed_scope": {"countries": ["IN"], "port_ids": [1], "modules": ["overview"],
            "data_categories": ["calls"], "aggregate_levels": ["port"], "effective_from": datetime.now(timezone.utc).isoformat()}}
    created = client.post("/drafts", json=data)
    assert created.status_code == 201
    return created.json()["id"]


def test_activation_invites_and_acceptance_requires_same_identity(api, monkeypatch):
    client, app, db = api
    tokens = []
    monkeypatch.setattr(routes.mail, "is_configured", lambda: True)
    def send(address, subject, body):
        tokens.append(urlsplit(body.split("Open ")[1].split(" within")[0]).fragment)
        return True
    monkeypatch.setattr(routes.mail, "send_email", send)
    draft = complete_draft(client)
    assert client.post(f"/drafts/{draft}/complete", json={"confirm_evidence_reviewed": False}).status_code == 422
    response = client.post(f"/drafts/{draft}/complete", json={"confirm_evidence_reviewed": True})
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "COMPLETED"
    assert db.query(WelfareOrganization).count() == 1
    assert db.query(WelfareMembership).count() == 0
    invitation = db.query(WelfareInvitation).one()
    assert tokens[0] not in invitation.token_hash
    assert client.post("/invitations/accept", json={"token": tokens[0]}).status_code == 403
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=2, email="invited@example.com", role="crew")
    accepted = client.post("/invitations/accept", json={"token": tokens[0]})
    assert accepted.status_code == 200, accepted.text
    assert db.query(WelfareMembership).one().role == "ADMIN"
    assert client.post("/invitations/accept", json={"token": tokens[0]}).status_code == 410


def test_blockers_name_the_field_and_the_unmapped_port(api):
    client, _, db = api
    db.add(Port(id=2, name="Unmapped Port", code="unmapped", canonical_key="unmapped"))
    db.commit()
    draft = complete_draft(client)
    assert client.get(f"/drafts/{draft}").json()["blockers"] == []
    details = client.get(f"/drafts/{draft}").json()["details"]
    details["contact_email"] = "not-an-email"
    details["proposed_scope"].update(port_ids=[1, 2], modules=["overview", "facilities"], effective_from=None)
    blockers = client.put(f"/drafts/{draft}", json=details).json()["blockers"]
    assert {item["field"] for item in blockers} == {
        "contact_email", "port_ids", "data_categories", "aggregate_levels", "effective_from"}
    port, = [item for item in blockers if item["field"] == "port_ids"]
    assert "Unmapped Port" in port["message"] and port["ports"] == [{"id": 2, "name": "Unmapped Port"}]
    refused = client.post(f"/drafts/{draft}/complete", json={"confirm_evidence_reviewed": True})
    assert refused.status_code == 422 and "Unmapped Port" in refused.json()["detail"]
    details["proposed_scope"].update(modules=["overviews"])
    assert any("overviews" in item["message"] for item in client.put(f"/drafts/{draft}", json=details).json()["blockers"])


def test_invitation_status_is_reported_apart_from_the_organization(api, monkeypatch):
    client, _, db = api
    monkeypatch.setattr(routes.mail, "is_configured", lambda: True)
    monkeypatch.setattr(routes.mail, "send_email", lambda *args: False)
    draft = complete_draft(client)
    failed = client.post(f"/drafts/{draft}/complete", json={"confirm_evidence_reviewed": True})
    assert "invited@example.com" in failed.json()["detail"]

    def state():
        row = client.get(f"/drafts/{draft}").json()
        assert row["organization_status"] == "ACTIVE" and row["invitation"]["email"] == "invited@example.com"
        return row["invitation"]["status"]
    assert state() == "FAILED"
    monkeypatch.setattr(routes.mail, "send_email", lambda *args: True)
    assert client.post(f"/drafts/{draft}/invitation/retry").status_code == 200
    assert state() == "SENT" and db.query(WelfareOrganization).count() == 1
    latest = db.query(WelfareInvitation).order_by(WelfareInvitation.id.desc()).first()
    latest.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.commit()
    assert state() == "EXPIRED"
    latest.accepted_at = datetime.now(timezone.utc)
    db.commit()
    assert state() == "ACCEPTED"


def test_delivery_failure_rolls_back_and_retry_invalidates_old_token(api, monkeypatch):
    client, app, db = api
    tokens = []
    monkeypatch.setattr(routes.mail, "is_configured", lambda: True)
    monkeypatch.setattr(routes.mail, "send_email", lambda *args: False)
    draft = complete_draft(client)
    assert client.post(f"/drafts/{draft}/complete", json={"confirm_evidence_reviewed": True}).status_code == 503
    assert db.query(WelfareOrganization).count() == 1
    assert client.get(f"/drafts/{draft}").json()["status"] == "COMPLETED"
    assert db.query(WelfareInvitation).one().revoked_at is not None
    def send(address, subject, body):
        tokens.append(urlsplit(body.split("Open ")[1].split(" within")[0]).fragment)
        return True
    monkeypatch.setattr(routes.mail, "send_email", send)
    assert client.post(f"/drafts/{draft}/invitation/retry").status_code == 200
    assert client.post(f"/drafts/{draft}/invitation/retry").status_code == 200
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=2, email="invited@example.com", role="crew")
    assert client.post("/invitations/accept", json={"token": tokens[0]}).status_code == 410
    assert client.post("/invitations/accept", json={"token": tokens[1]}).status_code == 200


def test_revoked_expired_and_suspended_invitations_cannot_grant_access(api, monkeypatch):
    client, app, db = api
    tokens = []
    monkeypatch.setattr(routes.mail, "is_configured", lambda: True)
    def send(address, subject, body):
        tokens.append(urlsplit(body.split("Open ")[1].split(" within")[0]).fragment)
        return True
    monkeypatch.setattr(routes.mail, "send_email", send)
    draft = complete_draft(client)
    assert client.post(f"/drafts/{draft}/complete", json={"confirm_evidence_reviewed": True}).status_code == 200
    assert client.post(f"/drafts/{draft}/invitation/revoke").status_code == 200
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=2, email="invited@example.com", role="crew")
    assert client.post("/invitations/accept", json={"token": tokens[-1]}).status_code == 410
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1, email="admin@example.invalid", role="superadmin")
    assert client.post(f"/drafts/{draft}/invitation/retry").status_code == 200
    latest = db.query(WelfareInvitation).order_by(WelfareInvitation.id.desc()).first()
    latest.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.commit()
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=2, email="invited@example.com", role="crew")
    assert client.post("/invitations/accept", json={"token": tokens[-1]}).status_code == 410
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1, email="admin@example.invalid", role="superadmin")
    assert client.post(f"/drafts/{draft}/suspend", json={"reason": "Review"}).status_code == 200
    assert client.post(f"/drafts/{draft}/recover", json={"reason": "Reviewed"}).status_code == 200
    assert len(tokens) == 3
    assert [event["action"] for event in client.get(f"/drafts/{draft}/audit").json()][-3:] == ["SUSPENDED", "RECOVERED", "INVITATION_SENT"]
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=2, email="invited@example.com", role="crew")
    assert client.post("/invitations/accept", json={"token": tokens[-1]}).status_code == 200


def test_invitation_is_never_sent_if_activation_commit_fails(api, monkeypatch):
    client, _, db = api
    draft = complete_draft(client)
    calls = []
    monkeypatch.setattr(routes.mail, "is_configured", lambda: True)
    monkeypatch.setattr(routes.mail, "send_email", lambda *args: calls.append(args) or True)
    monkeypatch.setattr(db, "commit", lambda: (_ for _ in ()).throw(RuntimeError("commit failed")))
    with pytest.raises(RuntimeError, match="commit failed"):
        client.post(f"/drafts/{draft}/complete", json={"confirm_evidence_reviewed": True})
    assert calls == []
    db.rollback()


def test_cookie_invitation_and_membership_are_rechecked(api, monkeypatch):
    client, app, db = api
    tokens = []
    monkeypatch.setattr(routes.mail, "is_configured", lambda: True)
    def send(address, subject, body):
        tokens.append(urlsplit(body.split("Open ")[1].split(" within")[0]).fragment)
        return True
    monkeypatch.setattr(routes.mail, "send_email", send)
    draft = complete_draft(client)
    response = client.post(f"/drafts/{draft}/complete", json={"confirm_evidence_reviewed": True})
    organization_id = response.json()["organization_id"]
    start = client.post("/invitations/session", json={"token": tokens[0]})
    assert start.status_code == 200
    assert "HttpOnly" in start.headers["set-cookie"]
    # Cookie path follows production route, not this fixture's shortened prefix.
    context = start.cookies.get(routes.INVITATION_COOKIE)
    client.cookies.set(routes.INVITATION_COOKIE, context, path="/invitations")
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=2, email="invited@example.com", role="crew")
    assert client.post("/invitations/accept", json={}).status_code == 200
    workspace = client.get(f"/organizations/{organization_id}/me")
    assert workspace.status_code == 200
    assert workspace.json()["ports"] == [{"id": 1, "name": "Demo", "timezone": "Asia/Kolkata"}]
    actor = db.get(User, 2)
    spaces = authorized_workspaces(Response(), current_user=actor, db=db)["workspaces"]
    assert f"/welfare-organization/{organization_id}" in [entry["path"] for entry in spaces]
    organization = db.get(WelfareOrganization, organization_id)
    organization.status = "SUSPENDED"
    db.commit()
    assert client.get(f"/organizations/{organization_id}/me").status_code == 404
    spaces = authorized_workspaces(Response(), current_user=actor, db=db)["workspaces"]
    assert f"/welfare-organization/{organization_id}" not in [entry["path"] for entry in spaces]


def test_activated_access_and_details_change_in_place_with_a_reason(api, monkeypatch):
    client, app, db = api
    monkeypatch.setattr(routes.mail, "is_configured", lambda: True)
    monkeypatch.setattr(routes.mail, "send_email", lambda *a: True)
    app.include_router(routes_welfare_profile.router, prefix="/organizations/{organization_id}/profile")
    db.add_all([Port(id=2, name="Second", code="second", canonical_key="second"), Port(id=3, name="Abroad", code="abroad", canonical_key="abroad"),
                PortGeography(port_id=2, country_code="IN", evidence_reference="r", updated_by_user_id=1),
                PortGeography(port_id=3, country_code="SG", evidence_reference="r", updated_by_user_id=1)])
    db.commit()
    draft_id = complete_draft(client)
    saved = client.get(f"/drafts/{draft_id}").json()["details"]
    scope = saved["proposed_scope"]
    assert client.put(f"/drafts/{draft_id}/access", json={**scope, "reason": "x"}).status_code == 409  # still a draft
    assert client.post(f"/drafts/{draft_id}/complete", json={"confirm_evidence_reviewed": True}).status_code == 200
    organization_id = db.query(WelfareOrganization.id).scalar()
    db.add(WelfareMembership(organization_id=organization_id, user_id=2, role="ADMIN", enabled=True))
    db.commit()

    def allowed(port, export=False):
        return may_access_welfare_aggregate(db, user_id=2, organization_id=organization_id, module="overview",
                                            data_category="calls", aggregate_level="port", port_ids={port}, export=export)

    assert (allowed(1), allowed(2), allowed(1, True)) == (True, False, False)
    start = scope["effective_from"]
    for wrong in ({"port_ids": [3]}, {"port_ids": []}, {"modules": ["facilities"]}, {"modules": ["secret"]}, {"reason": "  "},
                  {"effective_from": None}, {"effective_until": start}, {"initial_admin_email": "x@example.com"}):
        assert client.put(f"/drafts/{draft_id}/access", json={**scope, "reason": "Wrong", **wrong}).status_code == 422, wrong
    assert db.query(WelfareProfileAudit).count() == 0
    changed = client.put(f"/drafts/{draft_id}/access", json={**scope, "port_ids": [2], "export_allowed": True, "reason": " New agreement "})
    assert changed.status_code == 200, changed.text
    assert changed.json()["details"]["proposed_scope"]["port_ids"] == [2]
    assert client.get(f"/drafts/{draft_id}").json()["details"]["proposed_scope"]["export_allowed"] is True
    assert (allowed(1), allowed(2), allowed(2, True)) == (False, True, True)
    # Saving the same scope again is not a change.
    client.put(f"/drafts/{draft_id}/access", json={**changed.json()["details"]["proposed_scope"], "reason": "Again"})

    fields = {key: saved[key] for key in ("legal_name", "organization_type", "country", "registration_number", "contact_name", "contact_email", "evidence_reference")}
    assert client.put(f"/drafts/{draft_id}/organization", json={**fields, "contact_email": "not-an-email", "reason": "x"}).status_code == 422
    assert client.put(f"/drafts/{draft_id}/organization", json={**fields, "initial_admin_email": "x@example.com", "reason": "x"}).status_code == 422
    renamed = client.put(f"/drafts/{draft_id}/organization", json={**fields, "legal_name": "Renamed  Welfare", "reason": "Name certificate"})
    assert renamed.json()["details"]["legal_name"] == db.get(WelfareOrganization, organization_id).legal_name == "Renamed Welfare"
    db.add(WelfareOrganization(legal_name="Taken", normalized_name="TAKEN", status="DRAFT"))
    db.commit()
    assert client.put(f"/drafts/{draft_id}/organization", json={**fields, "legal_name": "taken", "reason": "x"}).status_code == 409

    events = [event for event in client.get(f"/drafts/{draft_id}/audit").json() if "previous" in event]
    assert [(event["action"], event["details"], event["actor"]) for event in events] == [
        ("ACCESS_CHANGED", "New agreement", "admin@example.invalid"), ("ORGANIZATION_UPDATED", "Name certificate", "admin@example.invalid")]
    assert (events[0]["previous"]["port_ids"], events[0]["current"]["port_ids"]) == ([1], [2])
    assert events[0]["created_at"]
    assert client.post(f"/drafts/{draft_id}/suspend", json={"reason": "Pause"}).status_code == 200
    assert not allowed(2)
    assert client.post(f"/drafts/{draft_id}/recover", json={"reason": "Resume"}).status_code == 200
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=2, email="invited@example.com", role="welfare")
    assert client.put(f"/drafts/{draft_id}/access", json={**scope, "reason": "Mine"}).status_code == 403
    assert client.put(f"/drafts/{draft_id}/organization", json={**fields, "reason": "Mine"}).status_code == 403
    # HeyPorts' own reason and evidence are not shown to the organization.
    assert client.get(f"/organizations/{organization_id}/profile/activity").json()["total"] == 0
