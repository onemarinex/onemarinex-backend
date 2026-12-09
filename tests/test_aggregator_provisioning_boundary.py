"""PD-09 / F08-01 / F08-06: only the Central Super Admin creates or edits aggregators."""
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.db.base  # noqa: F401
from app.api.v1 import registration
from app.db.models.agent_profile import AgentProfile
from app.db.models.aggregator_profile import AggregatorProfile, aggregator_authorized_agencies
from app.db.models.shipping_company import CompanyAuditEvent
from app.db.models.auth_session import AuthSession
from app.db.models.driver import Driver
from app.db.models.user import User
from app.db.session import get_db
from app.services.auth import verify_password
from app.services.auth_sessions import create_session, resolve_session

import pytest

NEW_AGG = {
    "email": "new-provider@example.com",
    "password": "secret123",
    "full_name": "New Contact",
    "mobile_number": "+10000000002",
    "company_name": "New Cabs",
    "operating_port_id": 1,
}


@pytest.fixture()
def env():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    from app.db.base import Base
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)
    db = SessionLocal()
    admin = User(id=1, email="admin@example.com", hashed_password="x", role="superadmin")
    owner = User(id=2, email="agg@example.com", hashed_password="x", role="aggregator", mobile_number="+10000000001")
    db.add_all([admin, owner])
    db.add(AggregatorProfile(id=7, user_id=2, company_name="Old Cabs", operating_port_id=1, status="Active"))
    db.flush()
    tokens = {
        "admin": create_session(db, admin, "user")[0],
        "owner": create_session(db, owner, "user"),
    }
    db.commit()

    api = FastAPI()
    api.include_router(registration.router, prefix="/api/v1/registration")

    def _db():
        s = SessionLocal()
        try:
            yield s
        finally:
            s.close()

    api.dependency_overrides[get_db] = _db
    yield TestClient(api), db, tokens
    db.close()
    engine.dispose()


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def test_public_and_non_admin_creation_is_refused_without_effect(env):
    client, db, tokens = env
    assert client.post("/api/v1/registration/aggregator", json=NEW_AGG).status_code == 401
    owner_access = tokens["owner"][0]
    assert client.post("/api/v1/registration/aggregator", json=NEW_AGG, headers=_auth(owner_access)).status_code == 403
    assert db.query(User).filter(User.email == NEW_AGG["email"]).count() == 0
    assert db.query(AggregatorProfile).count() == 1


def test_super_admin_creates_without_receiving_the_new_accounts_session(env):
    client, db, tokens = env
    res = client.post("/api/v1/registration/aggregator", json=NEW_AGG, headers=_auth(tokens["admin"]))
    assert res.status_code == 201, res.text
    body = res.json()
    assert "access_token" not in body and "refresh_token" not in body
    user = db.query(User).filter(User.email == NEW_AGG["email"]).one()
    assert user.role == "aggregator"
    assert db.query(AggregatorProfile).filter(AggregatorProfile.user_id == user.id).one().contact_person == "New Contact"
    assert db.query(AuthSession).filter(AuthSession.user_id == user.id).count() == 0


def test_unauthenticated_or_non_admin_update_cannot_replace_credentials(env):
    client, db, tokens = env
    takeover = {"email": "attacker@example.com", "password": "hijacked1", "status": "Active"}
    assert client.put("/api/v1/registration/aggregator/7", json=takeover).status_code == 401
    owner_access = tokens["owner"][0]
    assert client.put("/api/v1/registration/aggregator/7", json=takeover, headers=_auth(owner_access)).status_code == 403
    db.expire_all()
    owner = db.get(User, 2)
    assert owner.email == "agg@example.com" and owner.hashed_password == "x"
    assert resolve_session(db, owner_access, "user") is not None


def test_only_super_admin_changes_availability_or_agencies(env):
    client, db, tokens = env
    agent = User(id=3, email="agent@example.com", hashed_password="x", role="agent")
    db.add(agent)
    db.add(AgentProfile(id=30, user_id=3, agency_name="A1", location="Port"))
    db.commit()
    agent_access = create_session(db, agent, "user")[0]
    db.commit()
    change = {"crew_requests_enabled": False, "agency_transfers_enabled": False, "authorized_agency_ids": [30]}
    for token in (None, tokens["owner"][0], agent_access):
        res = client.put("/api/v1/registration/aggregator/7", json=change, headers=_auth(token) if token else {})
        assert res.status_code in (401, 403), res.text
    db.expire_all()
    profile = db.get(AggregatorProfile, 7)
    assert (profile.crew_requests_enabled, profile.agency_transfers_enabled, profile.authorized_agency_ids) == (True, True, [])
    assert db.query(CompanyAuditEvent).count() == 0


def test_super_admin_suspension_preserves_the_account_and_revokes_old_bearers(env):
    client, db, tokens = env
    owner_access, owner_refresh = tokens["owner"]
    res = client.put("/api/v1/registration/aggregator/7", json={"status": "Suspended"}, headers=_auth(tokens["admin"]))
    assert res.status_code == 200, res.text
    db.expire_all()
    profile = db.get(AggregatorProfile, 7)
    assert (profile.id, profile.user_id, profile.company_name, profile.status) == (7, 2, "Old Cabs", "Suspended")
    assert resolve_session(db, owner_access, "user") is None
    assert resolve_session(db, owner_refresh, "user", "refresh") is None


def test_super_admin_password_reset_revokes_and_non_credential_edit_keeps_sessions(env):
    client, db, tokens = env
    owner_access = tokens["owner"][0]
    res = client.put("/api/v1/registration/aggregator/7", json={"company_name": "Renamed Cabs"}, headers=_auth(tokens["admin"]))
    assert res.status_code == 200, res.text
    assert resolve_session(db, owner_access, "user") is not None
    res = client.put("/api/v1/registration/aggregator/7", json={"password": "newpass1"}, headers=_auth(tokens["admin"]))
    assert res.status_code == 200, res.text
    db.expire_all()
    assert verify_password("newpass1", db.get(User, 2).hashed_password)
    assert resolve_session(db, owner_access, "user") is None
