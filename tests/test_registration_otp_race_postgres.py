"""Distinct wrong guesses share one serialized registration challenge budget."""
import os
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from datetime import datetime, timedelta
from threading import Event
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.api.v1 import registration
from app.db.models.email_verification import EmailVerification


def test_two_wrong_guesses_exhaust_registration_challenge(monkeypatch):
    url = os.environ.get("WELFARE_INVITATION_POSTGRES_URL")
    if not url:
        pytest.skip("Designated disposable PostgreSQL fixture is not configured")
    parsed = make_url(url)
    if (parsed.get_backend_name(), parsed.host, parsed.port, parsed.database, parsed.username) != (
        "postgresql", "127.0.0.1", 55957, "company_ops_fixture", "fixture"
    ):
        pytest.fail("Refusing to run outside the designated disposable local fixture")
    schema = "registration_otp_" + uuid4().hex
    control = create_engine(url)
    with control.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema} -clock_timeout=5000 -cstatement_timeout=10000"})
    try:
        EmailVerification.__table__.create(engine)
        with Session(engine) as db:
            db.add(EmailVerification(email="crew@example.com", code_hash="123456", attempts=3,
                                    expires_at=datetime.utcnow() + timedelta(minutes=10)))
            db.commit()
        acquired, release, second_loaded = Event(), Event(), Event()
        def verify(code, stored):
            if code == "000000":
                acquired.set()
                assert release.wait(5)
            return code == stored
        monkeypatch.setattr(registration, "verify_password", verify)
        def attempt(code):
            with Session(engine) as db:
                # Mimic a dependency preloading the challenge before waiting on its lock.
                held_challenge = db.query(EmailVerification).one()
                if code == "111111":
                    second_loaded.set()
                try:
                    registration.verify_registration_otp(registration.VerifyOtpIn(email="crew@example.com", code=code), db)
                    return 200
                except HTTPException as exc:
                    assert held_challenge.attempts >= 3
                    return exc.status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(attempt, "000000")
            assert acquired.wait(5)
            second = pool.submit(attempt, "111111")
            assert second_loaded.wait(5)
            try:
                with pytest.raises(TimeoutError):
                    second.result(timeout=0.2)
            finally:
                release.set()
            assert first.result(timeout=5) == second.result(timeout=5) == 400
        assert attempt("123456") == 429
        with Session(engine) as db:
            assert db.query(EmailVerification).one().attempts == 5
    finally:
        engine.dispose()
        with control.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        control.dispose()
