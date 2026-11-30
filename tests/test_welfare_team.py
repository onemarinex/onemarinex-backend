from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.v1.routes_auth import get_current_user
from app.api.v1.routes_welfare_team import router
from app.db.models.user import User
from app.db.models.welfare_organization import WelfareMembership, WelfareOrganization, WelfareOrganizationAudit, WelfareScope
from app.db.session import get_db


@pytest.fixture
def api():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    for model in (User, WelfareOrganization, WelfareScope, WelfareMembership, WelfareOrganizationAudit):
        model.__table__.create(engine)
    with Session(engine, expire_on_commit=False) as db:
        now = datetime.now(timezone.utc)
        db.add_all([User(id=i, email=f"user{i}@example.test", hashed_password="test") for i in range(1, 5)])
        db.add_all([WelfareOrganization(id=i, legal_name=f"Org {i}", normalized_name=f"ORG {i}", status="ACTIVE", verified_at=now, verified_by_user_id=1) for i in (1, 2)])
        db.add_all([WelfareScope(organization_id=i, countries=["IN"], modules=["overview"], data_categories=["calls"], aggregate_levels=["port"], effective_from=now - timedelta(days=1)) for i in (1, 2)])
        db.add_all([WelfareMembership(id=1, organization_id=1, user_id=1, role="ADMIN", enabled=True),
                    WelfareMembership(id=2, organization_id=1, user_id=2, role="ADMIN", enabled=True),
                    WelfareMembership(id=3, organization_id=1, user_id=3, role="VIEWER", enabled=True),
                    WelfareMembership(id=4, organization_id=2, user_id=4, role="ADMIN", enabled=True)])
        db.commit()
        app = FastAPI()
        app.include_router(router, prefix="/organizations/{organization_id}/team")
        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1)
        with TestClient(app) as client:
            yield client, db, app
    engine.dispose()


def test_scoped_admin_only_and_no_cross_organization_targets(api):
    client, db, app = api
    response = client.get('/organizations/1/team/members')
    assert response.status_code == 200
    assert response.headers['cache-control'] == 'private, no-store'
    assert {item['id'] for item in response.json()['items']} == {1, 2, 3}
    assert client.put('/organizations/1/team/members/4', json={'role': 'VIEWER', 'enabled': False}).status_code == 404
    assert client.get('/organizations/2/team/members').status_code == 404
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=3)
    assert client.get('/organizations/1/team/members').status_code == 404
    assert client.put('/organizations/1/team/members/1', json={'role': 'VIEWER', 'enabled': True}).status_code == 404
    assert client.get('/organizations/1/team/activity').status_code == 404
    assert db.query(WelfareOrganizationAudit).count() == 0


def test_last_active_admin_is_preserved_and_changes_are_audited(api):
    client, db, app = api
    assert client.put('/organizations/1/team/members/2', json={'role': 'ANALYST', 'enabled': True}).status_code == 200
    assert client.put('/organizations/1/team/members/1', json={'role': 'VIEWER', 'enabled': True}).status_code == 409
    assert client.put('/organizations/1/team/members/1', json={'role': 'ADMIN', 'enabled': False}).status_code == 409
    assert client.put('/organizations/1/team/members/3', json={'role': 'ADMIN', 'enabled': True}).status_code == 200
    assert client.put('/organizations/1/team/members/1', json={'role': 'ADMIN', 'enabled': False}).status_code == 200
    assert client.get('/organizations/1/team/members').status_code == 404
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=3)
    events = client.get('/organizations/1/team/activity').json()['items']
    assert len(events) == 3
    assert events[0]['previous'] == {'role': 'ADMIN', 'enabled': True}
    assert events[0]['current'] == {'role': 'ADMIN', 'enabled': False}
    assert client.put('/organizations/1/team/members/3', json={'role': 'ADMIN', 'enabled': True}).status_code == 200
    assert db.query(WelfareOrganizationAudit).count() == 3


def test_revoked_or_expired_access_is_rechecked(api):
    client, db, _ = api
    member = db.get(WelfareMembership, 1)
    member.enabled = False
    db.commit()
    assert client.get('/organizations/1/team/members').status_code == 404
    member.enabled = True
    organization = db.get(WelfareOrganization, 1)
    organization.status = 'SUSPENDED'
    db.commit()
    assert client.get('/organizations/1/team/members').status_code == 404
    organization.status = 'ACTIVE'
    db.get(WelfareScope, 1).effective_until = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.commit()
    assert client.put('/organizations/1/team/members/2', json={'role': 'VIEWER', 'enabled': False}).status_code == 404
