"""Modules 05/09 boundaries: typed principal claims (F05-01/F09-01), reset-code
attempt limit (F05-04), provider gate, driver email uniqueness, the provider-
visible onboarding flag, and driver password-change sessions.
In-memory SQLite through the real routes; email goes to a fake sink."""
from jose import jwt
import pytest
from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.api.v1 import routes_drivers
from app.core.config import settings
from app.db.models.aggregator_profile import AggregatorProfile
from app.db.models.auth_session import AuthSession
from app.db.models.driver import Driver
from app.db.models.password_reset import PasswordReset
from app.db.models.user import User
from app.services.auth import get_password_hash
from app.services.auth_sessions import create_session, resolve_session
from tests.test_driver_setup_lifecycle import (  # noqa: F401 -- `env` is the shared fixture
    NEW_PASSWORD, create_driver, env, login, provider, setup,
)


def enrolled_driver(client, sent, email="driver2@example.test"):
    driver = create_driver(client, email).json()
    assert setup(client, email, sent[-1]["code"]).status_code == 200
    return driver


def bearer(response):
    return {"Authorization": "Bearer " + response.json()["access_token"]}


def test_tokens_carry_kind_and_id_and_each_dependency_accepts_only_its_own(env):
    client, sent, engine = env
    driver = enrolled_driver(client, sent, "p1@example.com")  # same email as provider user 1
    user_login = client.post("/auth/login", json={"email": "p1@example.com", "password": "provider-fixture-pass"})
    driver_login = login(client, "p1@example.com", NEW_PASSWORD)
    user_token, driver_token = user_login.json()["access_token"], driver_login.json()["access_token"]

    claims = jwt.get_unverified_claims(driver_token)
    assert (claims["pk"], claims["pid"]) == ("driver", driver["id"])
    assert jwt.get_unverified_claims(user_token)["pk"] == "user"

    assert client.get("/drivers/profile", headers=bearer(user_login)).status_code == 401
    assert client.get("/drivers/profile", headers=bearer(driver_login)).status_code == 200
    assert client.get("/drivers/", headers=bearer(driver_login)).status_code == 401  # user-only route

    refreshed = client.post("/drivers/refresh", json={"refresh_token": driver_login.json()["refresh_token"]})
    assert jwt.get_unverified_claims(refreshed.json()["access_token"])["pk"] == "driver"
    assert client.post("/auth/refresh", json={"refresh_token": refreshed.json()["refresh_token"]}).status_code == 401

    with Session(engine) as db:
        # A signed token whose claims disagree with its session is refused by both kinds.
        forged = jwt.encode({**claims, "pk": "user"}, settings.SECRET_KEY, algorithm=settings.ALGORITHM)
        assert resolve_session(db, forged, "driver") is None and resolve_session(db, forged, "user") is None
        wrong_id = jwt.encode({**claims, "pid": driver["id"] + 99}, settings.SECRET_KEY, algorithm=settings.ALGORITHM)
        assert resolve_session(db, wrong_id, "driver") is None
        # Owner decision: tokens minted before the claims existed are refused (one forced sign-in).
        row = db.get(Driver, driver["id"])
        access, _ = create_session(db, row, "driver")
        legacy = jwt.get_unverified_claims(access)
        legacy.pop("pk"), legacy.pop("pid")
        db.commit()
        legacy_token = jwt.encode(legacy, settings.SECRET_KEY, algorithm=settings.ALGORITHM)
        assert resolve_session(db, legacy_token, "driver") is None
        assert resolve_session(db, legacy_token, "user") is None
        assert resolve_session(db, access, "driver")[0].id == row.id


def test_user_reset_code_guessing_is_locked_out_without_touching_the_password(env, monkeypatch):
    client, _, engine = env
    monkeypatch.setattr("app.api.v1.routes_auth.mail_ready", lambda: True)
    monkeypatch.setattr("app.api.v1.routes_auth.send_password_reset_code", lambda **kwargs: True)
    with Session(engine) as db:
        db.add(User(email="crew@example.com", hashed_password=get_password_hash("crew-original-1"), role="crew"))
        db.commit()
    assert client.post("/auth/forgot-password", json={"email": "crew@example.com"}).status_code == 200
    with Session(engine) as db:
        # Known code for the test; the stored value is a hash like production.
        db.query(PasswordReset).update({"token": get_password_hash("424242")})
        db.commit()

    def attempt(code):
        return client.post("/auth/reset-password", json={"email": "crew@example.com", "code": code, "new_password": "attacker-pass-1"})

    statuses = [attempt("000000").status_code for _ in range(5)]
    assert statuses == [400] * 5
    assert attempt("424242").status_code == 400  # the right code no longer helps
    assert client.post("/auth/login", json={"email": "crew@example.com", "password": "crew-original-1"}).status_code == 200
    with Session(engine) as db:
        from app.services.auth import verify_password
        user = db.query(User).filter_by(email="crew@example.com").one()
        assert verify_password("crew-original-1", user.hashed_password)
        assert db.query(PasswordReset).count() == 1


def test_inactive_provider_cannot_create_or_reset_drivers(env):
    client, sent, engine = env
    driver = create_driver(client).json()
    headers = provider(client)
    with Session(engine) as db:
        db.query(AggregatorProfile).update({"status": "Inactive"})
        db.commit()
    created = client.post("/drivers/", headers=headers, json={
        "name": "X", "email": "x@example.test", "phone": "1", "vehicle_number": "V"})
    assert created.status_code == 403
    assert client.post(f"/drivers/{driver['id']}/reset-password", headers=headers).status_code == 403
    assert len(sent) == 1
    with Session(engine) as db:
        assert db.query(Driver).count() == 1


def test_driver_email_is_unique_case_insensitively_across_providers(env):
    client, sent, _ = env
    create_driver(client, "Dup@Example.test")
    again = client.post("/drivers/", headers=provider(client, 2), json={
        "name": "Y", "email": "dup@example.TEST", "phone": "2", "vehicle_number": "V2"})
    assert again.status_code == 409 and len(sent) == 1
    assert sent[0]["to"] == "dup@example.test"  # stored normalised


def test_provider_sees_onboarding_state_including_a_failed_email(env, monkeypatch):
    client, sent, engine = env
    with monkeypatch.context() as patch:
        patch.setattr(routes_drivers, "send_driver_setup_code", lambda **kwargs: False)
        failed = create_driver(client, "late@example.test").json()
    assert (failed["email_sent"], failed["setup_status"]) == (False, "temporary_password")
    with Session(engine) as db:
        assert db.query(PasswordReset).count() == 0  # no undeliverable code left redeemable

    ok = create_driver(client, "ok@example.test").json()
    assert ok["setup_status"] == "temporary_password"
    listed = {d["email"]: d["setup_status"] for d in client.get("/drivers/", headers=provider(client)).json()}
    assert listed == {"late@example.test": "temporary_password", "ok@example.test": "temporary_password"}

    assert setup(client, "ok@example.test", sent[-1]["code"]).status_code == 200
    listed = {d["email"]: d["setup_status"] for d in client.get("/drivers/", headers=provider(client)).json()}
    assert listed["ok@example.test"] is None


def test_driver_profile_password_change_keeps_only_this_session_and_email_stays_unique(env):
    client, sent, engine = env
    enrolled_driver(client, sent, "one@example.test")
    enrolled_driver(client, sent, "two@example.test")
    this, other = login(client, "one@example.test", NEW_PASSWORD), login(client, "one@example.test", NEW_PASSWORD)

    taken = client.patch("/drivers/profile", headers=bearer(this), json={"email": "TWO@example.test"})
    assert taken.status_code == 409
    short = client.patch("/drivers/profile", headers=bearer(this), json={"old_password": NEW_PASSWORD, "new_password": "short"})
    wrong = client.patch("/drivers/profile", headers=bearer(this), json={"old_password": "nope-nope", "new_password": "long-enough-1"})
    assert (short.status_code, wrong.status_code) == (422, 400)
    assert client.get("/drivers/profile", headers=bearer(other)).status_code == 200  # failed changes revoke nothing

    changed = client.patch("/drivers/profile", headers=bearer(this), json={"old_password": NEW_PASSWORD, "new_password": "long-enough-1"})
    assert changed.status_code == 200
    assert client.get("/drivers/profile", headers=bearer(this)).status_code == 200
    assert client.get("/drivers/profile", headers=bearer(other)).status_code == 401
    with Session(engine) as db:
        assert db.query(AuthSession).filter(AuthSession.revoked_at.is_(None)).count() >= 1


def test_setup_code_redemption_tolerates_legacy_duplicate_emails(env):
    client, sent, engine = env
    with Session(engine) as db:
        # Existing data may already hold a duplicate; code-level uniqueness does not rewrite it.
        db.add(Driver(aggregator_id=2, name="Legacy", email="shared@example.test", phone="9",
                      vehicle_number="L", hashed_password=get_password_hash("legacy-pass-1")))
        db.commit()
    with Session(engine) as db:
        db.add(Driver(aggregator_id=1, name="New", email="shared@example.test", phone="8",
                      vehicle_number="N", is_temp_password=1))
        db.commit()
        new_id = db.query(Driver.id).filter_by(name="New").scalar()
    assert client.post(f"/drivers/{new_id}/reset-password", headers=provider(client)).json()["email_sent"] is True
    assert setup(client, "shared@example.test", sent[-1]["code"]).status_code == 200
    with Session(engine) as db:
        assert db.get(Driver, new_id).is_temp_password == 0


def test_signup_otp_resend_is_limited_and_a_new_code_has_its_own_guess_budget(monkeypatch):
    """F05-03: used-up guesses do not spoil the next code; codes are limited per hour instead."""
    from datetime import datetime, timedelta

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.pool import StaticPool

    from app.api.v1 import registration
    from app.db.models.email_verification import EmailVerification
    from app.db.session import get_db

    monkeypatch.setattr(registration, "send_email_verification_code", lambda **kwargs: True)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    User.__table__.create(engine)
    EmailVerification.__table__.create(engine)
    api = FastAPI()
    api.include_router(registration.router, prefix="/registration")

    def database():
        with Session(engine) as db:
            yield db

    api.dependency_overrides[get_db] = database
    client = TestClient(api)
    send = lambda: client.post("/registration/send-otp", json={"email": "new@example.com"})  # noqa: E731

    assert send().status_code == 200
    assert send().status_code == 429  # within the cooldown
    with Session(engine) as db:
        db.query(EmailVerification).update({"attempts": 5, "created_at": datetime.utcnow() - timedelta(minutes=2)})
        db.commit()
    assert send().status_code == 200
    with Session(engine) as db:
        assert db.query(EmailVerification.attempts).order_by(EmailVerification.id.desc()).first()[0] == 0

    def age(minutes):
        with Session(engine) as db:
            db.query(EmailVerification).update({"created_at": datetime.utcnow() - timedelta(minutes=minutes)})
            db.commit()

    for _ in range(3):
        age(2)
        assert send().status_code == 200
    age(2)
    sixth = send()
    assert sixth.status_code == 429 and "hour" in sixth.json()["detail"]
    age(61)
    assert send().status_code == 200
    with Session(engine) as db:
        assert db.query(EmailVerification).count() == 1  # rows older than the window are dropped


def test_signup_mail_failure_keeps_the_earlier_code_and_starts_no_wait(monkeypatch):
    from datetime import datetime, timedelta
    from app.api.v1 import registration
    from app.db.models.email_verification import EmailVerification
    from sqlalchemy import create_engine

    engine = create_engine('sqlite:///:memory:')
    User.__table__.create(engine)
    EmailVerification.__table__.create(engine)
    monkeypatch.setattr(registration, 'send_email_verification_code', lambda **kwargs: False)
    with Session(engine) as db:
        now = datetime.utcnow()
        db.add(EmailVerification(email='new@example.com', code_hash='old', attempts=3,
                                 created_at=now - timedelta(minutes=2), expires_at=now + timedelta(minutes=5)))
        db.commit()
        with pytest.raises(HTTPException) as error:
            registration.send_registration_otp(registration.SendOtpIn(email='new@example.com'), db=db)
        assert error.value.status_code == 503
        assert db.query(EmailVerification).one().attempts == 3
        with pytest.raises(HTTPException) as retry:
            registration.send_registration_otp(registration.SendOtpIn(email='new@example.com'), db=db)
        assert retry.value.status_code == 503
    engine.dispose()


def test_reset_reports_a_broken_mail_server_the_same_way_for_every_email(env, monkeypatch):
    client, _, engine = env
    monkeypatch.setattr("app.services.email.SMTP_HOST", "")
    with Session(engine) as db:
        db.add(User(email="known@example.com", hashed_password=get_password_hash("crew-original-1"), role="crew"))
        db.commit()
    known, unknown = (client.post("/auth/forgot-password", json={"email": e}) for e in ("known@example.com", "nobody@example.com"))
    assert known.status_code == unknown.status_code == 503 and known.json() == unknown.json()
    with Session(engine) as db:
        assert db.query(PasswordReset).count() == 0
    monkeypatch.setattr("app.api.v1.routes_auth.mail_ready", lambda: True)
    monkeypatch.setattr("app.api.v1.routes_auth.send_password_reset_code", lambda **kwargs: False)
    known, unknown = (client.post("/auth/forgot-password", json={"email": e}) for e in ("known@example.com", "nobody@example.com"))
    assert known.status_code == unknown.status_code == 200 and known.json() == unknown.json()


def test_shared_login_serves_drivers_and_refuses_retired_ones(env):
    client, _, engine = env
    with Session(engine) as db:
        provider = db.query(AggregatorProfile).first()
        db.add(User(email="both@example.com", hashed_password=get_password_hash("agent-pass-1"), role="crew"))
        for email, status in (("Both@example.com", "Available"), ("gone@example.com", "Retired")):
            db.add(Driver(aggregator_id=provider.id, name="D", email=email, phone="+919000000009", status=status,
                          vehicle_number="V", hashed_password=get_password_hash("driver-pass-1"), is_temp_password=0))
        db.commit()

    def sign_in(email, password):
        return client.post("/auth/login-unified", json={"email": email, "password": password})

    # More driver sign-ins than the attempt limit must not lock the user account.
    assert {sign_in("both@example.com", "driver-pass-1").json()["role"] for _ in range(7)} == {"driver"}
    assert sign_in("both@example.com", "agent-pass-1").json()["role"] == "crew"
    assert sign_in("both@example.com", "wrong-pass-1").status_code == 401
    assert sign_in("gone@example.com", "driver-pass-1").status_code == 403
