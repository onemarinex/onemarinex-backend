"""M04-07 / D07-R01: concurrent sign-ups for one (passport, nationality) pair.

The duplicate check is a read, so two transactions could both pass it. The
registration takes a transaction lock on the pair first; this proves a second
sign-up waits for the first and then gets 409. Runs only against a disposable
local PostgreSQL named by REGISTRATION_POSTGRES_URL, in a throwaway schema.
"""
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

import app.db.base  # noqa: F401
from app.api.v1.registration import CrewRegistrationIn, register_crew
from app.db.models.crew_profile import CrewProfile
from app.db.models.email_verification import EmailVerification
from app.db.models.user import User

PASSPORT, NATIONALITY = "QA6723148", "IN"


@pytest.fixture
def engine():
    url = os.environ.get("REGISTRATION_POSTGRES_URL")
    if not url:
        pytest.skip("Set REGISTRATION_POSTGRES_URL to a disposable local PostgreSQL")
    parsed = make_url(url)
    if parsed.get_backend_name() != "postgresql" or parsed.host != "127.0.0.1":
        pytest.fail("Refusing to run outside a local disposable PostgreSQL")
    schema = f"test_reg_lock_{uuid4().hex}"
    control = create_engine(url)
    with control.begin() as c:
        c.execute(text(f'CREATE SCHEMA "{schema}"'))
    eng = create_engine(url, connect_args={"options": f"-csearch_path={schema} -clock_timeout=10000"})
    try:
        app.db.base.Base.metadata.create_all(eng)
        yield eng
    finally:
        eng.dispose()
        with control.begin() as c:
            c.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        control.dispose()


def test_second_signup_for_same_pair_waits_then_is_refused(engine):
    email = "second@example.com"
    body = CrewRegistrationIn(email=email, password="synthetic-pass", otp="123456",
                              mobile_number="+910000000002", full_name="Second",
                              rank="able_seaman", nationality=NATIONALITY,
                              passport_number=PASSPORT)
    with Session(engine) as s:
        s.add(EmailVerification(email=email, code_hash="123456",
                                expires_at=datetime.utcnow() + timedelta(minutes=10)))
        s.commit()
    first = Session(engine)
    # Stand in for an in-flight first sign-up: holds the pair lock, row not yet committed.
    first.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
                  {"k": f"crew-signup:{NATIONALITY}:{PASSPORT}"})
    user = User(email="first@example.com", name="First", role="crew", hashed_password="x")
    first.add(user)
    first.flush()
    first.add(CrewProfile(user_id=user.id, full_name="First", rank="other",
                          nationality=NATIONALITY, passport_number=PASSPORT))
    first.flush()

    def second():
        with Session(engine) as s:
            try:
                register_crew(body, db=s)
                return 201
            except HTTPException as exc:
                return exc.status_code

    with patch("app.api.v1.registration.verify_password", side_effect=lambda v, h: v == h), \
         patch("app.api.v1.registration.get_password_hash", side_effect=lambda v: v), \
         patch("app.api.v1.routes_crew.sync_crew_manifest_helper", return_value=None), \
         patch("app.services.historical_linkage.link_historical_assignments", return_value=None), \
         ThreadPoolExecutor(1) as pool:
        try:
            result = pool.submit(second)
            time.sleep(0.7)
            assert not result.done(), f"second sign-up must wait, got {result.result()}"
            first.commit()
        finally:
            first.close()
        assert result.result(timeout=10) == 409
    with Session(engine) as s:
        assert s.query(CrewProfile).count() == 1
        # The refused sign-up keeps its code for a corrected retry.
        assert s.query(EmailVerification).filter_by(email=email).count() == 1
