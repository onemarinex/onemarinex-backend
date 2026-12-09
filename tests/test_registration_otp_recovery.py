"""F05-02 / M05-02 / M04-06 / M04-07: a correctable signup error keeps the OTP.

The challenge used to be deleted and committed before any account validation,
so a duplicate mobile, a bad nationality or a bad passport burned the code and
the corrected retry failed with "Invalid or expired verification code". Now
the challenge is consumed only in the transaction that creates the account.
D07-R01: passport and nationality are both required and dedupe as a pair.

SQLite in-memory, synthetic identities, no email sent (code row is seeded).
"""
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.db.base  # noqa: F401
from app.api.v1.registration import CrewRegistrationIn, register_crew
from app.db.models.auth_session import AuthSession
from app.db.models.crew_profile import CrewProfile
from app.db.models.driver import Driver
from app.db.models.email_verification import EmailVerification
from app.db.models.user import User

CODE = "123456"
EMAIL = "p-signup@example.com"


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    for model in (User, Driver, AuthSession, CrewProfile, EmailVerification):
        model.__table__.create(engine)
    with Session(engine) as session, \
         patch("app.api.v1.registration.verify_password", side_effect=lambda v, h: v == h), \
         patch("app.api.v1.registration.get_password_hash", side_effect=lambda v: v), \
         patch("app.api.v1.routes_crew.sync_crew_manifest_helper", return_value=None), \
         patch("app.services.historical_linkage.link_historical_assignments", return_value=None):
        yield session
    engine.dispose()


def _seed_otp(db, email=EMAIL):
    db.add(EmailVerification(email=email, code_hash=CODE,
                             expires_at=datetime.utcnow() + timedelta(minutes=10)))
    db.commit()


def _body(**overrides):
    data = dict(email=EMAIL, password="synthetic-pass", mobile_number="+910000000001",
                otp=CODE, full_name="Synthetic Crew", rank="able_seaman",
                nationality="IN", passport_number="QA6723148")
    data.update(overrides)
    return CrewRegistrationIn(**data)


def _status(db, body):
    with pytest.raises(HTTPException) as exc:
        register_crew(body, db=db)
    db.rollback()  # what get_db's session close does after an error
    return exc.value.status_code


def test_registration_challenge_is_expired_at_exact_boundary(db):
    from app.api.v1.registration import VerifyOtpIn, verify_registration_otp
    now = datetime(2026, 12, 9, 12)
    db.add(EmailVerification(email=EMAIL, code_hash=CODE, expires_at=now))
    db.commit()
    with patch('app.api.v1.registration.datetime') as clock:
        clock.utcnow.return_value = now
        with pytest.raises(HTTPException) as error:
            verify_registration_otp(VerifyOtpIn(email=EMAIL, code=CODE), db=db)
        assert error.value.status_code == 400
        assert _status(db, _body()) == 400
    assert db.query(User).filter_by(email=EMAIL).count() == 0
    assert db.query(EmailVerification).one().verified is False


@pytest.mark.parametrize("bad, expected", [
    ({"mobile_number": "+910000000099"}, 409),  # mobile already used by Q
    ({"nationality": "XX"}, 422),
    ({"nationality": "OTHER"}, 422),
    ({"passport_number": "NOT_PROVIDED"}, 422),
    ({"passport_number": None}, 422),
    ({"passport_number": "  "}, 422),
])
def test_correctable_error_keeps_challenge_then_one_account(db, bad, expected):
    db.add(User(email="q-other@example.com", mobile_number="+910000000099",
                hashed_password="x", role="crew"))
    _seed_otp(db)

    assert _status(db, _body(**bad)) == expected
    assert db.query(User).filter(User.email == EMAIL).count() == 0
    assert db.query(EmailVerification).filter(EmailVerification.email == EMAIL).count() == 1

    register_crew(_body(), db=db)  # corrected retry, same code
    assert db.query(User).filter(User.email == EMAIL).count() == 1
    assert db.query(EmailVerification).filter(EmailVerification.email == EMAIL).count() == 0
    # single use: the same code cannot create anything again
    assert _status(db, _body(email=EMAIL)) in (400, 409)


def test_wrong_code_counts_and_is_not_consumed(db):
    _seed_otp(db)
    assert _status(db, _body(otp="000000")) == 400
    rec = db.query(EmailVerification).one()
    assert rec.attempts == 1
    register_crew(_body(), db=db)
    assert db.query(EmailVerification).count() == 0


def test_commit_failure_restores_challenge(db):
    _seed_otp(db)
    with patch("app.api.v1.registration.create_session", side_effect=RuntimeError("flush fault")):
        assert _status(db, _body()) == 500
    assert db.query(User).filter(User.email == EMAIL).count() == 0
    assert db.query(EmailVerification).count() == 1
    register_crew(_body(), db=db)
    assert db.query(User).filter(User.email == EMAIL).count() == 1


def test_passport_dedupes_on_nationality_pair(db):
    _seed_otp(db)
    register_crew(_body(), db=db)

    second = "q-signup@example.com"
    _seed_otp(db, second)
    # same normalized pair -> duplicate, challenge kept
    assert _status(db, _body(email=second, mobile_number="+910000000002",
                             passport_number="QA 6723148")) == 409
    assert db.query(EmailVerification).filter(EmailVerification.email == second).count() == 1
    # same passport, different valid nationality -> separate person
    register_crew(_body(email=second, mobile_number="+910000000002",
                        passport_number="QA 6723148", nationality="PH"), db=db)
    profiles = db.query(CrewProfile).order_by(CrewProfile.id).all()
    assert [(p.passport_number, p.nationality) for p in profiles] == [
        ("QA6723148", "IN"), ("QA6723148", "PH")]
