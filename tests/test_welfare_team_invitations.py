from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import urlsplit

from app.api.v1 import routes_welfare_onboarding as onboarding, routes_welfare_team as team
from app.api.v1.routes_auth import get_current_user
from app.db.models.user import User
from app.db.models.welfare_organization import WelfareInvitation, WelfareMembership, WelfareOnboardingAudit
from test_welfare_onboarding import api, complete_draft  # noqa: F401


def test_team_invitation_lifecycle_and_scope(api, monkeypatch):
    client, app, db = api
    app.include_router(team.router, prefix="/organizations/{organization_id}/team")
    tokens = []
    monkeypatch.setattr(onboarding.mail, "is_configured", lambda: True)
    monkeypatch.setattr(onboarding.mail, "send_email", lambda address, subject, body: tokens.append(urlsplit(body.split("Open ")[1].split(" within")[0]).fragment) or True)
    draft = complete_draft(client)
    organization = client.post(f"/drafts/{draft}/complete", json={"confirm_evidence_reviewed": True}).json()["organization_id"]
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=2, email="invited@example.com", role="crew")
    assert client.post("/invitations/accept", json={"token": tokens[-1]}).status_code == 200
    base = f"/organizations/{organization}/team/invitations"
    created = client.post(base, json={"email": "New@Example.com", "role": "ANALYST"})
    assert created.status_code == 201, created.text
    invite = created.json()
    first_token = tokens[-1]
    assert invite["email"] == "new@example.com" and invite["status"] == "PENDING"
    assert first_token not in db.get(WelfareInvitation, invite["id"]).token_hash
    assert client.get(base).headers["cache-control"] == "private, no-store"
    assert client.post(f"{base}/{invite['id']}/resend").status_code == 201
    assert client.post("/invitations/accept", json={"token": first_token}).status_code == 410
    assert client.post(f"{base}/{invite['id']}/revoke").status_code == 409
    latest = client.get(base).json()["items"][0]
    assert client.post(f"{base}/{latest['id']}/revoke").json()["status"] == "REVOKED"
    assert client.post(f"{base}/{latest['id']}/resend").status_code == 201
    newest = db.query(WelfareInvitation).order_by(WelfareInvitation.id.desc()).first()
    newest.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.commit()
    assert client.get(base).json()["items"][0]["status"] == "EXPIRED"
    assert client.post("/invitations/accept", json={"token": tokens[-1]}).status_code == 410
    assert db.query(WelfareOnboardingAudit).filter_by(action="TEAM_INVITATION_REVOKED").count() == 1
    assert "TEAM_INVITATION_REVOKED" in [event["action"] for event in client.get(f"/organizations/{organization}/team/invitation-activity").json()["items"]]
    assert client.post(base, json={"email": "invited@example.com", "role": "VIEWER"}).status_code == 409
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1, email="admin@example.invalid", role="crew")
    assert client.get(base).status_code == 404
    assert client.post(f"{base}/{latest['id']}/resend").status_code == 404


def test_delivery_failure_and_existing_membership_cannot_change_access(api, monkeypatch):
    client, app, db = api
    app.include_router(team.router, prefix="/organizations/{organization_id}/team")
    tokens = []
    monkeypatch.setattr(onboarding.mail, "is_configured", lambda: True)
    monkeypatch.setattr(onboarding.mail, "send_email", lambda address, subject, body: tokens.append(urlsplit(body.split("Open ")[1].split(" within")[0]).fragment) or True)
    draft = complete_draft(client)
    organization = client.post(f"/drafts/{draft}/complete", json={"confirm_evidence_reviewed": True}).json()["organization_id"]
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=2, email="invited@example.com", role="crew")
    assert client.post("/invitations/accept", json={"token": tokens[-1]}).status_code == 200
    base = f"/organizations/{organization}/team/invitations"
    monkeypatch.setattr(onboarding.mail, "send_email", lambda *args: False)
    assert client.post(base, json={"email": "other@example.com", "role": "VIEWER"}).status_code == 503
    assert client.get(base).json()["items"][0]["status"] == "REVOKED"
    assert db.query(WelfareOnboardingAudit).filter_by(action="TEAM_INVITATION_FAILED").count() == 1
    monkeypatch.setattr(onboarding.mail, "send_email", lambda address, subject, body: tokens.append(urlsplit(body.split("Open ")[1].split(" within")[0]).fragment) or True)
    db.get(User, 1).email = "admin@example.com"
    db.commit()
    assert client.post(base, json={"email": "admin@example.com", "role": "VIEWER"}).status_code == 201
    db.add(WelfareMembership(organization_id=organization, user_id=1, role="ADMIN", enabled=True))
    db.commit()
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1, email="admin@example.com", role="crew")
    assert client.post("/invitations/accept", json={"token": tokens[-1]}).status_code == 409
    member = db.query(WelfareMembership).filter_by(organization_id=organization, user_id=1).one()
    assert member.enabled and member.role == "ADMIN"


def test_recovery_does_not_send_unusable_invitation_for_disabled_admin(api, monkeypatch):
    client, app, db = api
    tokens = []
    monkeypatch.setattr(onboarding.mail, "is_configured", lambda: True)
    monkeypatch.setattr(onboarding.mail, "send_email", lambda address, subject, body: tokens.append(urlsplit(body.split("Open ")[1].split(" within")[0]).fragment) or True)
    draft = complete_draft(client)
    organization = client.post(f"/drafts/{draft}/complete", json={"confirm_evidence_reviewed": True}).json()["organization_id"]
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=2, email="invited@example.com", role="crew")
    assert client.post("/invitations/accept", json={"token": tokens[-1]}).status_code == 200
    member = db.query(WelfareMembership).filter_by(organization_id=organization, user_id=2).one()
    member.enabled = False
    db.commit()
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1, email="admin@example.invalid", role="superadmin")
    assert client.post(f"/drafts/{draft}/invitation/retry").status_code == 409
    assert client.post(f"/drafts/{draft}/suspend", json={"reason": "Review"}).status_code == 200
    response = client.post(f"/drafts/{draft}/recover", json={"reason": "Reviewed"})
    assert response.status_code == 409 and "membership recovery" in response.json()["detail"]
    assert len(tokens) == 1
    assert not member.enabled


def suspended_initial_admin(api, monkeypatch):
    from app.db.models.welfare_organization import WelfareOrganizationAudit
    client, app, db = api
    WelfareOrganizationAudit.__table__.create(db.get_bind(), checkfirst=True)
    tokens = []
    monkeypatch.setattr(onboarding.mail, "is_configured", lambda: True)
    monkeypatch.setattr(onboarding.mail, "send_email", lambda address, subject, body: tokens.append(urlsplit(body.split("Open ")[1].split(" within")[0]).fragment) or True)
    draft = complete_draft(client)
    organization = client.post(f"/drafts/{draft}/complete", json={"confirm_evidence_reviewed": True}).json()["organization_id"]
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=2, email="invited@example.com", role="crew")
    assert client.post("/invitations/accept", json={"token": tokens[-1]}).status_code == 200
    member = db.query(WelfareMembership).filter_by(organization_id=organization, user_id=2).one()
    member.enabled = False
    db.commit()
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1, email="admin@example.invalid", role="superadmin")
    assert client.post(f"/drafts/{draft}/suspend", json={"reason": "Review"}).status_code == 200
    return draft, organization, member, tokens


def test_explicit_initial_admin_recovery_is_scoped_and_audited(api, monkeypatch):
    from app.db.models.welfare_organization import WelfareOrganization, WelfareOrganizationAudit
    client, app, db = api
    draft, organization, member, tokens = suspended_initial_admin(api, monkeypatch)
    other = WelfareOrganization(legal_name="Other", normalized_name="OTHER", status="SUSPENDED")
    db.add(other); db.flush()
    other_member = WelfareMembership(organization_id=other.id, user_id=2, role="ADMIN", enabled=False)
    db.add(other_member)
    pending = WelfareInvitation(organization_id=organization, email="invited@example.com", role="ADMIN", token_hash="pending-initial", invited_by_user_id=1, expires_at=datetime.now(timezone.utc) + timedelta(days=1))
    unrelated = WelfareInvitation(organization_id=organization, email="other@example.com", role="VIEWER", token_hash="pending-unrelated", invited_by_user_id=1, expires_at=datetime.now(timezone.utc) + timedelta(days=1))
    db.add_all([pending, unrelated]); db.commit()
    response = client.post(f"/drafts/{draft}/recover", json={"reason": "Identity rechecked", "restore_initial_admin": True})
    assert response.status_code == 200, response.text
    db.refresh(member); db.refresh(other_member); db.refresh(pending); db.refresh(unrelated)
    assert member.enabled and member.role == "ADMIN"
    assert not other_member.enabled
    assert pending.revoked_at and not unrelated.revoked_at
    assert len(tokens) == 1
    audit = db.query(WelfareOrganizationAudit).one()
    assert (audit.organization_id, audit.actor_id, audit.target_membership_id, audit.action) == (organization, 1, member.id, "INITIAL_ADMIN_RESTORED")
    assert audit.previous == {"role": "ADMIN", "enabled": False}
    assert audit.current == {"role": "ADMIN", "enabled": True}
    events = db.query(WelfareOnboardingAudit).filter_by(draft_id=draft).order_by(WelfareOnboardingAudit.id).all()
    assert [event.action for event in events][-2:] == ["INITIAL_ADMIN_RESTORED", "RECOVERED"]
    assert events[-2].details == "Identity rechecked"
    assert client.post(f"/drafts/{draft}/recover", json={"reason": "Retry", "restore_initial_admin": True}).status_code == 409
    assert db.query(WelfareOrganizationAudit).count() == 1


def test_initial_admin_restoration_requires_superadmin_reason_and_exact_existing_admin(api, monkeypatch):
    from app.db.models.welfare_organization import WelfareOrganizationAudit
    client, app, db = api
    draft, organization, member, _ = suspended_initial_admin(api, monkeypatch)
    body = {"reason": "Reviewed", "restore_initial_admin": True}
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=2, email="invited@example.com", role="crew")
    assert client.post(f"/drafts/{draft}/recover", json=body).status_code == 403
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1, email="admin@example.invalid", role="superadmin")
    assert client.post(f"/drafts/{draft}/recover", json={**body, "reason": "  "}).status_code == 422
    assert client.post(f"/drafts/{draft}/recover", json={**body, "membership_id": member.id}).status_code == 422
    member.role = "VIEWER"; db.commit()
    assert client.post(f"/drafts/{draft}/recover", json=body).status_code == 409
    member.role = "ADMIN"
    db.get(User, 2).email = "changed@example.com"; db.commit()
    assert client.post(f"/drafts/{draft}/recover", json=body).status_code == 409
    db.get(User, 2).email = "invited@example.com"
    db.add(User(email="INVITED@example.com", hashed_password="test")); db.commit()
    assert client.post(f"/drafts/{draft}/recover", json=body).status_code == 409
    assert not member.enabled and db.query(WelfareOrganizationAudit).count() == 0


def test_initial_admin_restoration_never_changes_membership_when_another_admin_exists(api, monkeypatch):
    from app.db.models.welfare_organization import WelfareOrganizationAudit
    client, _, db = api
    draft, organization, member, _ = suspended_initial_admin(api, monkeypatch)
    db.add(WelfareMembership(organization_id=organization, user_id=1, role="ADMIN", enabled=True)); db.commit()
    assert client.post(f"/drafts/{draft}/recover", json={"reason": "Reviewed", "restore_initial_admin": True}).status_code == 409
    assert not member.enabled
    assert client.post(f"/drafts/{draft}/recover", json={"reason": "Resume access"}).status_code == 200
    assert not member.enabled and db.query(WelfareOrganizationAudit).count() == 0
