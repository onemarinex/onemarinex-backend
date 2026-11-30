"""Concurrent reset regression against the designated local disposable database."""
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

import app.db.base  # noqa: F401
from app.api.v1 import routes_auth
from app.db.models.password_reset import PasswordReset
from app.db.models.auth_session import AuthSession
from app.db.models.user import User


def test_concurrent_reset_consumes_challenge_once(monkeypatch):
    url = os.environ.get("WELFARE_INVITATION_POSTGRES_URL")
    if not url:
        pytest.skip("Designated disposable PostgreSQL fixture is not configured")
    parsed = make_url(url)
    if (parsed.get_backend_name(), parsed.host, parsed.port, parsed.database, parsed.username) != (
        "postgresql", "127.0.0.1", 55957, "company_ops_fixture", "fixture"
    ):
        pytest.fail("Refusing to run outside the designated disposable local fixture")
    schema = f"test_password_reset_{uuid4().hex}"
    control = create_engine(url)
    with control.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url, connect_args={
        "options": f"-csearch_path={schema} -clock_timeout=5000 -cstatement_timeout=10000"
    })
    try:
        User.__table__.create(engine)
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE drivers (id INTEGER PRIMARY KEY)"))
            AuthSession.__table__.create(connection)
        PasswordReset.__table__.create(engine)
        with Session(engine) as db:
            db.add(User(id=1, email="crew@example.com", hashed_password="old", role="crew"))
            db.flush()
            db.add(PasswordReset(user_id=1, token="123456", expires_at=datetime.utcnow() + timedelta(minutes=15)))
            db.commit()

        first_verified, finish_first, second_started = Event(), Event(), Event()

        def verify(value, stored):
            first_verified.set()
            assert finish_first.wait(5)
            return value == stored

        monkeypatch.setattr(routes_auth, "verify_password", verify)
        monkeypatch.setattr(routes_auth, "get_password_hash", lambda value: value)

        def reset(password, started=None):
            with Session(engine) as db:
                if started:
                    started.set()
                try:
                    routes_auth.reset_password(routes_auth.ResetPasswordIn(
                        email="crew@example.com", code="123456", new_password=password), db=db)
                    return 200
                except HTTPException as error:
                    db.rollback()
                    return error.status_code

        with ThreadPoolExecutor(max_workers=2) as workers:
            first = workers.submit(reset, "password-one")
            assert first_verified.wait(5)
            second = workers.submit(reset, "password-two", second_started)
            assert second_started.wait(5)
            try:
                with pytest.raises(TimeoutError):
                    second.result(timeout=0.2)
            finally:
                finish_first.set()
            assert first.result(timeout=5) == 200
            assert second.result(timeout=5) == 400
        with Session(engine) as db:
            assert db.get(User, 1).hashed_password == "password-one"
            assert db.query(PasswordReset).count() == 0
    finally:
        engine.dispose()
        with control.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        control.dispose()
