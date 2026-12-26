from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

import app.db.base  # noqa: F401
from app.api.v1 import routes_auth, routes_drivers, routes_users
from app.db.models.aggregator_profile import AggregatorProfile
from app.db.models.auth_session import AuthSession
from app.db.models.agent_profile import AgentProfile
from app.db.models.driver import Driver
from app.db.models.email_verification import EmailVerification
from app.db.models.login_event import LoginEvent
from app.db.models.password_reset import PasswordReset
from app.db.models.user import User
from app.db.session import get_db
from app.services.auth import create_access_token, get_password_hash


@pytest.fixture
def client():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    for table in (User.__table__, AggregatorProfile.__table__, Driver.__table__, AgentProfile.__table__, AuthSession.__table__, LoginEvent.__table__, EmailVerification.__table__, PasswordReset.__table__):
        table.create(engine)
    with Session(engine) as db:
        db.add(User(email="crew-fixture@example.com", hashed_password=get_password_hash("fixture-password"), role="crew"))
        db.add(Driver(aggregator_id=1, name="Fixture Driver", email="driver-fixture@example.com", phone="0000000000", vehicle_number="TEST", hashed_password=get_password_hash("fixture-password"), is_temp_password=0))
        db.add(EmailVerification(email="vendor-fixture@example.com", code_hash=get_password_hash("123456"), expires_at=datetime.utcnow() + timedelta(minutes=10)))
        db.commit()
    app = FastAPI()
    app.include_router(routes_auth.router, prefix="/auth")
    app.include_router(routes_users.router, prefix="/users")
    app.include_router(routes_drivers.router, prefix="/drivers")

    def database():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_db] = database
    with TestClient(app) as client:
        yield client
    engine.dispose()


def login(client):
    response = client.post("/auth/login", json={"email": "crew-fixture@example.com", "password": "fixture-password"})
    assert response.status_code == 200, response.text
    return response.json()


def test_user_session_refresh_and_logout(client):
    tokens = login(client)
    headers = {"Authorization": "Bearer " + tokens["access_token"]}
    assert client.get("/users/me", headers=headers).status_code == 200
    renewed = client.post("/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert renewed.status_code == 200
    assert client.post("/auth/refresh", json={"refresh_token": tokens["refresh_token"]}).status_code == 401
    new_tokens = renewed.json()
    assert client.post("/auth/logout", json={"refresh_token": tokens["refresh_token"]}).status_code == 204
    assert client.get("/users/me", headers=headers).status_code == 401
    assert client.get("/users/me", headers={"Authorization": "Bearer " + new_tokens["access_token"]}).status_code == 401
    assert client.post("/auth/refresh", json={"refresh_token": new_tokens["refresh_token"]}).status_code == 401


def test_legacy_token_without_a_session_is_rejected(client):
    token = create_access_token("crew-fixture@example.com")
    assert client.get("/users/me", headers={"Authorization": "Bearer " + token}).status_code == 401


def test_signup_issues_a_usable_session(client):
    body = {"email": "vendor-fixture@example.com", "password": "fixture-password", "role": "vendor"}
    assert client.post("/auth/signup", json=body).status_code == 422  # no emailed code
    assert client.post("/auth/signup", json={**body, "otp": "000000"}).status_code == 400
    assert client.post("/auth/signup", json={**body, "email": "someone-else@example.com", "otp": "123456"}).status_code == 400
    response = client.post("/auth/signup", json={**body, "otp": "123456"})
    assert response.status_code == 201, response.text
    tokens = response.json()
    assert client.get("/users/me", headers={"Authorization": "Bearer " + tokens["access_token"]}).status_code == 200
    assert client.post("/auth/logout", json={"refresh_token": tokens["refresh_token"]}).status_code == 204


def test_logout_can_revoke_a_session_when_only_its_access_token_is_available(client):
    tokens = login(client)
    headers = {"Authorization": "Bearer " + tokens["access_token"]}
    assert client.post("/auth/logout", headers=headers, json={}).status_code == 204
    assert client.get("/users/me", headers=headers).status_code == 401
    assert client.post("/auth/refresh", json={"refresh_token": tokens["refresh_token"]}).status_code == 401


@pytest.mark.parametrize("prefix,change,profile,method,email", [
    ("/auth", "/auth/change-password", "/users/me", "POST", "crew-fixture@example.com"),
    ("/drivers", "/drivers/update-password", "/drivers/profile", "POST", "driver-fixture@example.com"),
    ("/drivers", "/drivers/profile", "/drivers/profile", "PATCH", "driver-fixture@example.com"),
])
def test_password_change_preserves_only_changing_session(client, monkeypatch, prefix, change, profile, method, email):
    monkeypatch.setattr("app.services.attempt_limits.ATTEMPT_COOLDOWN", timedelta(0))
    credentials = {"email": email, "password": "fixture-password"}
    current, other = [client.post(prefix + "/login", json=credentials).json() for _ in range(2)]
    headers = {"Authorization": "Bearer " + current["access_token"]}
    change_response = client.request(method, change, headers=headers, json={
        "old_password": credentials["password"], "new_password": "new-fixture-password",
    })
    assert change_response.status_code == 200, change_response.text
    assert client.get(profile, headers=headers).status_code == 200
    assert client.get(profile, headers={"Authorization": "Bearer " + other["access_token"]}).status_code == 401
    assert client.post(prefix + "/refresh", json={"refresh_token": other["refresh_token"]}).status_code == 401
    renewed = client.post(prefix + "/refresh", json={"refresh_token": current["refresh_token"]})
    assert renewed.status_code == 200
    assert client.post(prefix + "/logout", json={"refresh_token": renewed.json()["refresh_token"]}).status_code == 204
    assert client.get(profile, headers=headers).status_code == 401
    assert client.post(prefix + "/login", json=credentials).status_code == 401
    assert client.post(prefix + "/login", json={**credentials, "password": "new-fixture-password"}).status_code == 200


def test_driver_session_refresh_and_logout(client):
    response = client.post("/drivers/login", json={"email": "driver-fixture@example.com", "password": "fixture-password"})
    assert response.status_code == 200, response.text
    tokens = response.json()
    headers = {"Authorization": "Bearer " + tokens["access_token"]}
    assert client.get("/drivers/profile", headers=headers).status_code == 200
    renewed = client.post("/drivers/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert renewed.status_code == 200
    assert client.post("/drivers/refresh", json={"refresh_token": tokens["refresh_token"]}).status_code == 401
    assert client.post("/drivers/logout", json={"refresh_token": tokens["refresh_token"]}).status_code == 204
    assert client.get("/drivers/profile", headers=headers).status_code == 401
    assert client.post("/drivers/refresh", json={"refresh_token": renewed.json()["refresh_token"]}).status_code == 401
