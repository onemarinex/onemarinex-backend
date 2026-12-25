from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from pydantic import ValidationError
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.db.base
from app.db.base import Base
from app.api.v1.routes_auth import ChangePasswordIn, change_password, login, login_unified, LoginIn, reset_password, ResetPasswordIn
from app.api.v1.registration import verify_registration_otp, VerifyOtpIn
from app.db.models.user import User
from app.db.models.password_reset import PasswordReset
from app.db.models.email_verification import EmailVerification
from app.services.auth_sessions import create_session, resolve_session
from app.services.auth import get_password_hash, verify_password


@pytest.fixture
def engine():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


def test_password_change_persists_with_autoflush_disabled_and_revokes_other_sessions(engine):
    with Session(engine, autoflush=False) as db:
        user = User(email="crew@example.com", role="crew", hashed_password=get_password_hash("old-secret"))
        db.add(user)
        db.flush()
        access, _ = create_session(db, user, "user")
        other, _ = create_session(db, user, "user")
        db.commit()
        change_password(ChangePasswordIn(old_password="old-secret", new_password="new-secret"), user, db, "Bearer " + access)
        assert resolve_session(db, access, "user")
        assert resolve_session(db, other, "user") is None
    with Session(engine) as fresh:
        row = fresh.query(User).one()
        assert verify_password("new-secret", row.hashed_password)
        assert not verify_password("old-secret", row.hashed_password)


@pytest.mark.parametrize("route", [login, login_unified])
def test_locked_and_unknown_public_logins_have_same_failure(engine, route):
    with Session(engine) as db:
        db.add(User(email="known@example.com", role="crew", hashed_password="unused",
                    auth_locked_until=datetime.now(timezone.utc) + timedelta(minutes=15)))
        db.commit()
        errors = []
        for email in ["known@example.com", "unknown@example.com"]:
            with pytest.raises(HTTPException) as failure:
                route(LoginIn(email=email, password="wrong"), db)
            errors.append((failure.value.status_code, failure.value.detail, failure.value.headers))
        assert errors == [(401, "Invalid credentials", None)] * 2


def test_reset_budget_is_on_issued_challenge_and_does_not_lock_login(engine):
    with Session(engine) as db:
        user = User(email="reset@example.com", role="crew", hashed_password="old", failed_auth_attempts=2)
        db.add(user)
        db.flush()
        challenge = PasswordReset(user_id=user.id, token="correct", expires_at=datetime.utcnow() + timedelta(minutes=10), max_attempts=2)
        db.add(challenge)
        db.commit()
        def reset(code):
            return reset_password(ResetPasswordIn(email=user.email, code=code, new_password="new-secret"), db)
        with patch("app.api.v1.routes_auth.verify_password", side_effect=lambda value, stored: value == stored):
            for code in ["wrong", "wrong", "correct"]:
                with pytest.raises(HTTPException):
                    reset(code)
        assert challenge.failed_attempts == 2
        assert user.failed_auth_attempts == 2
        assert user.auth_locked_until is None


def test_registration_verification_refreshes_preloaded_attempt_counter(engine):
    with Session(engine, expire_on_commit=False) as db:
        row = EmailVerification(email="otp@example.com", code_hash="123456", attempts=3, expires_at=datetime.utcnow() + timedelta(minutes=10))
        db.add(row)
        db.commit()
        with engine.begin() as connection:
            connection.execute(EmailVerification.__table__.update().values(attempts=4))
        with patch("app.api.v1.registration.verify_password", side_effect=lambda value, stored: value == stored):
            for code, status in [("wrong!", 400), ("123456", 429)]:
                with pytest.raises(HTTPException) as failure:
                    verify_registration_otp(VerifyOtpIn(email=row.email, code=code), db)
                assert failure.value.status_code == status
        assert row.attempts == 5


def test_signup_contradictory_manifest_name_requires_durable_review(engine):
    from app.api.v1.routes_crew import run_signup_linkage
    from app.db.models.crew_profile import CrewProfile
    from app.db.models.vessel import Vessel
    from app.db.models.vessel_crew import VesselCrew
    from app.db.models.crew_identity_conflict import CrewIdentityConflictRecord
    from app.db.models.crew_assignment import CrewAssignment
    with Session(engine) as db:
        user = User(email="signup@example.com", role="crew", hashed_password="x")
        db.add(user)
        db.flush()
        profile = CrewProfile(user_id=user.id, full_name="Alice Smith", rank="AB", nationality="IN", passport_number="P1234567")
        vessel = Vessel(name="Fixture", imo_number="9000013", vessel_type="Cargo")
        db.add_all([profile, vessel])
        db.flush()
        manifest = VesselCrew(vessel_id=vessel.id, name="Bob Jones", rank="AB", nationality="IN", passport_number="P1234567")
        db.add(manifest)
        db.commit()
        assert run_signup_linkage(db, profile) == "AMBIGUOUS"
        assert db.query(CrewAssignment).count() == 0
        assert db.query(CrewIdentityConflictRecord).one().status == "OPEN"
        assert manifest.status != "Mapped"


def test_reset_budget_migration_expires_legacy_challenges_and_roundtrips():
    import importlib.util
    from pathlib import Path
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import text, inspect
    engine = create_engine("sqlite://")
    spec = importlib.util.spec_from_file_location("reset_budget_migration",
        Path(__file__).parents[1] / "alembic/versions/d7b9f1a3c5e7_reset_challenge_budget.py")
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE password_resets (id INTEGER PRIMARY KEY, expires_at DATETIME)"))
        connection.execute(text("INSERT INTO password_resets VALUES (1, '2099-01-01 00:00:00')"))
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            row = connection.execute(text("SELECT expires_at, failed_attempts, max_attempts FROM password_resets")).one()
            assert datetime.fromisoformat(row[0]) <= datetime.utcnow()
            assert row[1:] == (0, 5)
            connection.execute(text("UPDATE password_resets SET expires_at='2099-01-01 00:00:00', failed_attempts=2"))
            migration.upgrade()
            assert connection.execute(text("SELECT expires_at, failed_attempts FROM password_resets")).one() == ("2099-01-01 00:00:00", 2)
            migration.downgrade()
        assert {column["name"] for column in inspect(connection).get_columns("password_resets")} == {"id", "expires_at"}
    engine.dispose()


@pytest.mark.parametrize("weak", ["", "x", "short-1", "old-secret"])
def test_password_change_refuses_blank_short_or_unchanged_passwords(engine, weak):
    with Session(engine) as db:
        user = User(email="crew@example.com", role="crew", hashed_password=get_password_hash("old-secret"))
        db.add(user)
        db.commit()
        # Too short is refused by the shared password rule; unchanged by the route.
        with pytest.raises((HTTPException, ValidationError)):
            change_password(ChangePasswordIn(old_password="old-secret", new_password=weak), user, db, None)
        assert verify_password("old-secret", user.hashed_password)


def test_a_successful_reset_lifts_the_login_lockout(engine):
    with Session(engine) as db:
        user = User(email="locked@example.com", role="crew", hashed_password=get_password_hash("old-secret"),
                    failed_auth_attempts=5, auth_locked_until=datetime.now(timezone.utc) + timedelta(minutes=15))
        db.add(user)
        db.flush()
        db.add(PasswordReset(user_id=user.id, token=get_password_hash("123456"), expires_at=datetime.utcnow() + timedelta(minutes=10)))
        db.commit()
        reset_password(ResetPasswordIn(email=user.email, code="123456", new_password="new-secret"), db)
        assert login(LoginIn(email=user.email, password="new-secret"), db).access_token
