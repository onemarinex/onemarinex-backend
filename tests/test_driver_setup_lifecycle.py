"""Drivers get a generated temporary password from their provider (owner, 25 Dec
2026) and, when they have an email, a single-use setup code. They stay out of
operational routes until they choose their own password. Isolated: in-memory SQLite, email captured by a fake sink."""
import json
from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.db.base import Base
from app.api.v1 import routes_auth, routes_drivers
from app.db.models.aggregator_profile import AggregatorProfile
from app.db.models.driver import Driver
from app.db.models.password_reset import PasswordReset
from app.db.models.user import User
from app.db.session import get_db
from app.services.auth import get_password_hash

PROVIDER_PASSWORD = "provider-fixture-pass"
SUPPLIED_PASSWORD = "qa-provisioning-negative"
NEW_PASSWORD = "driver-chosen-secret"


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr("app.services.attempt_limits.ATTEMPT_COOLDOWN", timedelta(0))
    sent = []
    monkeypatch.setattr(routes_drivers, "send_driver_setup_code",
                        lambda *, to, name, code, hours: sent.append({"to": to, "code": code}) or True)

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        for n in (1, 2):
            user = User(email=f"p{n}@example.com", hashed_password=get_password_hash(PROVIDER_PASSWORD), role="aggregator")
            db.add(user)
            db.flush()
            db.add(AggregatorProfile(user_id=user.id, company_name=f"P{n}", operating_port_id=1))
        db.commit()

    app = FastAPI()
    app.include_router(routes_auth.router, prefix="/auth")
    app.include_router(routes_drivers.router, prefix="/drivers")

    def database():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_db] = database
    with TestClient(app) as client:
        yield client, sent, engine
    engine.dispose()


def provider(client, n=1):
    r = client.post("/auth/login", json={"email": f"p{n}@example.com", "password": PROVIDER_PASSWORD})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["access_token"]}


def create_driver(client, email="driver2@example.test"):
    r = client.post("/drivers/", headers=provider(client), json={
        "name": "QA Driver Two", "email": email, "phone": "+12025550102",
        "vehicle_number": "QA-002", "password": SUPPLIED_PASSWORD,
    })
    assert r.status_code == 200, r.text
    return r


def login(client, email, password):
    return client.post("/drivers/login", json={"email": email, "password": password})


def setup(client, email, code, password=NEW_PASSWORD):
    return client.post("/drivers/setup-password", json={"email": email, "code": code, "new_password": password})


def test_onboarding_issues_a_single_use_code_and_ignores_a_supplied_password(env):
    client, sent, _ = env
    response = create_driver(client)
    body = response.text
    assert SUPPLIED_PASSWORD not in body and "password" not in response.json() and "hashed_password" not in response.json()
    assert len(sent) == 1 and sent[0]["to"] == "driver2@example.test"
    code = sent[0]["code"]
    assert code not in body

    # Neither the provider-supplied value nor the default works.
    assert login(client, "driver2@example.test", SUPPLIED_PASSWORD).status_code == 401
    assert login(client, "driver2@example.test", "driver123").status_code == 401

    assert setup(client, "driver2@example.test", code).status_code == 200
    signed_in = login(client, "driver2@example.test", NEW_PASSWORD)
    assert signed_in.status_code == 200 and signed_in.json()["must_change_password"] is False
    headers = {"Authorization": "Bearer " + signed_in.json()["access_token"]}
    assert client.get("/drivers/profile", headers=headers).status_code == 200

    # Single use: the same code cannot be redeemed again.
    assert setup(client, "driver2@example.test", code, "another-secret-1").status_code == 400
    assert login(client, "driver2@example.test", NEW_PASSWORD).status_code == 200


def test_expired_and_wrong_codes_fail_like_an_unknown_email(env):
    client, sent, engine = env
    create_driver(client)
    code = sent[0]["code"]
    wrong = setup(client, "driver2@example.test", "000000" if code != "000000" else "111111")
    unknown = setup(client, "nobody@example.test", code)
    assert (wrong.status_code, wrong.json()) == (unknown.status_code, unknown.json()) == (400, {"detail": "Invalid or expired setup code"})

    with Session(engine) as db:
        db.query(PasswordReset).update({"expires_at": datetime.utcnow() - timedelta(seconds=1)})
        db.commit()
    assert setup(client, "driver2@example.test", code).status_code == 400
    assert login(client, "driver2@example.test", NEW_PASSWORD).status_code == 401


def test_setup_code_is_expired_at_exact_boundary(env, monkeypatch):
    client, sent, engine = env
    create_driver(client)
    now = datetime(2026, 12, 9, 12)
    with Session(engine) as db:
        db.query(PasswordReset).update({"expires_at": now})
        db.commit()
    class Clock(datetime):
        @classmethod
        def utcnow(cls):
            return now
    monkeypatch.setattr(routes_drivers, 'datetime', Clock)
    assert setup(client, 'driver2@example.test', sent[0]['code']).status_code == 400
    with Session(engine) as db:
        assert db.query(PasswordReset).count() == 1


def test_provider_reset_revokes_sessions_and_returns_only_a_new_temporary_password(env):
    client, sent, _ = env
    create_driver(client)
    first_code = sent[0]["code"]
    assert setup(client, "driver2@example.test", first_code).status_code == 200
    old_session = login(client, "driver2@example.test", NEW_PASSWORD).json()
    old_headers = {"Authorization": "Bearer " + old_session["access_token"]}
    driver_id = client.get("/drivers/profile", headers=old_headers).json()["id"]

    reset = client.post(f"/drivers/{driver_id}/reset-password", headers=provider(client),
                        json={"new_password": "provider-picked-1"})
    assert reset.status_code == 200
    assert set(reset.json()) == {"message", "email_sent", "sign_in_name", "temporary_password"} and reset.json()["email_sent"] is True
    assert "driver123" not in reset.text and "provider-picked-1" not in reset.text
    reset_code = sent[-1]["code"]
    assert reset_code not in reset.text

    # All pre-reset credentials stop working; provider-chosen and default values never work.
    assert client.get("/drivers/profile", headers=old_headers).status_code == 401
    assert client.post("/drivers/refresh", json={"refresh_token": old_session["refresh_token"]}).status_code == 401
    for password in (NEW_PASSWORD, "provider-picked-1", "driver123"):
        assert login(client, "driver2@example.test", password).status_code == 401
    assert setup(client, "driver2@example.test", first_code, "reused-code-pass").status_code == 400

    assert setup(client, "driver2@example.test", reset_code, "after-reset-pass").status_code == 200
    assert login(client, "driver2@example.test", "after-reset-pass").status_code == 200


def test_foreign_provider_cannot_reset_and_no_code_is_issued(env):
    client, sent, _ = env
    create_driver(client)
    with_code = len(sent)
    driver_id = client.get("/drivers/", headers=provider(client)).json()[0]["id"]
    assert client.post(f"/drivers/{driver_id}/reset-password", headers=provider(client, 2)).status_code == 404
    assert len(sent) == with_code


def test_public_reset_request_does_not_disclose_membership(env):
    client, _, engine = env
    create_driver(client)
    known = client.post("/drivers/request-reset", json={"email": "driver2@example.test"})
    unknown = client.post("/drivers/request-reset", json={"email": "nobody@example.test"})
    assert (known.status_code, known.json()) == (unknown.status_code, unknown.json())
    assert known.status_code == 200
    with Session(engine) as db:
        assert db.query(Driver).filter(Driver.email == "driver2@example.test").one().is_reset_requested == 1


def test_provisional_driver_is_kept_out_of_operational_routes_until_enrollment(env):
    client, _, engine = env
    # A legacy driver still on a provider-set temporary password.
    with Session(engine) as db:
        db.add(Driver(aggregator_id=1, name="Legacy", email="legacy@example.test", phone="0", vehicle_number="L-1",
                      hashed_password=get_password_hash("legacy-temp-pass"), is_temp_password=1))
        db.commit()
    signed_in = login(client, "legacy@example.test", "legacy-temp-pass")
    assert signed_in.status_code == 200 and signed_in.json()["must_change_password"] is True
    headers = {"Authorization": "Bearer " + signed_in.json()["access_token"]}
    for path in ("/drivers/profile", "/drivers/assigned-rides", "/drivers/rides"):
        assert client.get(path, headers=headers).status_code == 403, path
    for path in ("/drivers/rides/1/accept", "/drivers/rides/1/arrive"):
        assert client.post(path, headers=headers).status_code == 403, path

    changed = client.post("/drivers/update-password", headers=headers,
                          json={"old_password": "legacy-temp-pass", "new_password": "legacy-own-pass"})
    assert changed.status_code == 200 and "legacy-own-pass" not in json.dumps(changed.json())
    assert client.get("/drivers/profile", headers=headers).status_code == 200


def test_provider_can_retry_after_setup_email_fails(env, monkeypatch):
    client, sent, _ = env
    with monkeypatch.context() as patch:
        patch.setattr(routes_drivers, "send_driver_setup_code", lambda **kwargs: False)
        driver = create_driver(client).json()
    assert driver["email_sent"] is False
    response = client.post(f"/drivers/{driver['id']}/reset-password", headers=provider(client))
    assert response.json()["email_sent"] is True
    assert setup(client, sent[0]["to"], sent[0]["code"]).status_code == 200


def test_a_setup_code_lifts_the_drivers_login_lockout(env):
    client, sent, engine = env
    create_driver(client)
    with Session(engine) as db:
        db.query(Driver).update({"failed_auth_attempts": 5, "auth_locked_until": datetime.utcnow() + timedelta(minutes=15)})
        db.commit()
    assert client.post("/drivers/setup-password", json={
        "email": "driver2@example.test", "code": sent[-1]["code"], "new_password": NEW_PASSWORD}).status_code == 200
    assert login(client, "driver2@example.test", NEW_PASSWORD).status_code == 200


def test_a_driver_without_email_signs_in_with_the_driver_id_and_must_change_password(env):
    client, sent, engine = env
    made = client.post("/drivers/", headers=provider(client), json={
        "name": "No Email", "phone": "+12025550109", "vehicle_number": "QA-009"})
    assert made.status_code == 200, made.text
    driver = made.json()
    assert sent == [] and driver["email_sent"] is False

    def sign_in(password):
        return client.post("/auth/login-unified", json={"email": driver["hpid"], "password": password})

    first = sign_in(driver["temporary_password"])
    assert first.status_code == 200 and first.json()["must_change_password"] is True
    headers = {"Authorization": "Bearer " + first.json()["access_token"]}
    assert client.get("/drivers/profile", headers=headers).status_code == 403
    assert client.post("/drivers/update-password", headers=headers, json={
        "old_password": driver["temporary_password"], "new_password": NEW_PASSWORD}).status_code == 200
    assert sign_in(driver["temporary_password"]).status_code == 401
    assert sign_in(NEW_PASSWORD).json()["must_change_password"] is False

    reset = client.post(f"/drivers/{driver['id']}/reset-password", headers=provider(client)).json()
    assert reset["sign_in_name"] == driver["hpid"]
    assert sign_in(NEW_PASSWORD).status_code == 401
    assert sign_in(reset["temporary_password"]).json()["must_change_password"] is True


def test_changing_the_temporary_password_kills_the_emailed_code(env):
    client, sent, _ = env
    temporary = create_driver(client).json()["temporary_password"]
    headers = {"Authorization": "Bearer " + login(client, "driver2@example.test", temporary).json()["access_token"]}
    assert client.post("/drivers/update-password", headers=headers, json={
        "old_password": temporary, "new_password": NEW_PASSWORD}).status_code == 200
    assert setup(client, "driver2@example.test", sent[0]["code"], "someone-else-1").status_code == 400
