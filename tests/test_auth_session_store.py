from datetime import datetime, timedelta, timezone
import importlib.util
import os
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

import app.db.base  # noqa: F401
from app.db.models.auth_session import AuthSession
from app.db.models.driver import Driver
from app.db.models.password_reset import PasswordReset
from app.db.models.user import User
from app.services.auth_sessions import create_session, resolve_session, revoke_all_sessions, revoke_session, rotate_session


def test_session_rotation_and_revocation_for_one_synthetic_user():
    engine = create_engine("sqlite:///:memory:")
    User.__table__.create(engine)
    Driver.__table__.create(engine)
    AuthSession.__table__.create(engine)
    with Session(engine) as db:
        user = User(email="session-fixture@example.test", hashed_password="fixture", role="crew")
        db.add(user)
        db.flush()
        access, refresh = create_session(db, user, "user")
        db.commit()
        assert resolve_session(db, access, "user")[0].id == user.id
        principal, (next_access, next_refresh) = rotate_session(db, refresh, "user")
        assert principal.id == user.id
        db.commit()
        assert resolve_session(db, refresh, "user", "refresh") is None
        assert resolve_session(db, next_refresh, "user", "refresh") is not None
        session = resolve_session(db, next_access, "user")[1]
        revoke_session(session)
        db.commit()
        assert resolve_session(db, access, "user") is None
        assert resolve_session(db, next_access, "user") is None
        assert resolve_session(db, next_refresh, "user", "refresh") is None
    engine.dispose()


def test_expired_session_is_not_resolved():
    engine = create_engine("sqlite:///:memory:")
    User.__table__.create(engine)
    Driver.__table__.create(engine)
    AuthSession.__table__.create(engine)
    with Session(engine) as db:
        user = User(email="expired-fixture@example.test", hashed_password="fixture", role="crew")
        db.add(user)
        db.flush()
        access, _ = create_session(db, user, "user")
        session = db.query(AuthSession).one()
        session.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()
        assert resolve_session(db, access, "user") is None
    engine.dispose()


def test_revoke_all_invalidates_each_session_for_one_user():
    engine = create_engine("sqlite:///:memory:")
    User.__table__.create(engine)
    Driver.__table__.create(engine)
    AuthSession.__table__.create(engine)
    with Session(engine) as db:
        user = User(email="reset-fixture@example.test", hashed_password="fixture", role="crew")
        db.add(user)
        db.flush()
        first, _ = create_session(db, user, "user")
        second, _ = create_session(db, user, "user")
        db.commit()
        assert revoke_all_sessions(db, user.id, "user") == 2
        db.commit()
        assert resolve_session(db, first, "user") is None
        assert resolve_session(db, second, "user") is None
    engine.dispose()


def test_account_change_is_seen_by_a_long_lived_database_session():
    engine = create_engine("sqlite:///:memory:")
    User.__table__.create(engine)
    Driver.__table__.create(engine)
    AuthSession.__table__.create(engine)
    with Session(engine) as first:
        user = User(email="change-fixture@example.test", hashed_password="fixture", role="crew")
        first.add(user)
        first.flush()
        access, _ = create_session(first, user, "user")
        first.commit()
        assert resolve_session(first, access, "user") is not None
        with Session(engine) as second:
            second.get(User, user.id).email = "changed-fixture@example.test"
            second.commit()
        assert resolve_session(first, access, "user") is None
    engine.dispose()


def test_postgres_migration_preserves_existing_user_and_deletes_its_sessions(monkeypatch):
    url = os.environ.get("WELFARE_INVITATION_POSTGRES_URL")
    if not url:
        pytest.skip("Designated disposable PostgreSQL fixture is not configured")
    parsed = make_url(url)
    if (parsed.get_backend_name(), parsed.host, parsed.port, parsed.database, parsed.username) != (
        "postgresql", "127.0.0.1", 55957, "company_ops_fixture", "fixture"
    ):
        pytest.fail("Refusing to run outside the designated disposable local fixture")
    schema = f"test_auth_session_{uuid4().hex}"
    control = create_engine(url)
    with control.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema} -clock_timeout=5000"})
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT NOT NULL)"))
            connection.execute(text("CREATE TABLE drivers (id INTEGER PRIMARY KEY)"))
            connection.execute(text("INSERT INTO users VALUES (1, 'old-fixture@example.test')"))
            path = Path(__file__).parents[1] / "alembic/versions/w9e0f1a2b3c4_auth_sessions.py"
            spec = importlib.util.spec_from_file_location("auth_session_migration", path)
            migration = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(migration)
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
            migration.upgrade()
            migration.upgrade()
            assert connection.execute(text("SELECT email FROM users WHERE id=1")).scalar() == "old-fixture@example.test"
            connection.execute(text("INSERT INTO auth_sessions (id, user_id, refresh_hash, created_at, expires_at) VALUES ('session', 1, 'hash', now(), now())"))
            migration.downgrade()
            assert connection.execute(text("SELECT count(*) FROM auth_sessions")).scalar() == 1
            connection.execute(text("DELETE FROM users WHERE id=1"))
            assert connection.execute(text("SELECT count(*) FROM auth_sessions")).scalar() == 0
    finally:
        engine.dispose()
        with control.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        control.dispose()


def test_postgres_concurrent_refresh_uses_each_refresh_token_once():
    url = os.environ.get("WELFARE_INVITATION_POSTGRES_URL")
    if not url:
        pytest.skip("Designated disposable PostgreSQL fixture is not configured")
    parsed = make_url(url)
    if (parsed.get_backend_name(), parsed.host, parsed.port, parsed.database, parsed.username) != (
        "postgresql", "127.0.0.1", 55957, "company_ops_fixture", "fixture"
    ):
        pytest.fail("Refusing to run outside the designated disposable local fixture")
    schema = f"test_auth_rotation_{uuid4().hex}"
    control = create_engine(url)
    with control.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema} -clock_timeout=5000"})
    locked, release, started = Event(), Event(), Event()
    try:
        with engine.begin() as connection:
            User.__table__.create(connection)
            connection.execute(text("CREATE TABLE drivers (id INTEGER PRIMARY KEY)"))
            AuthSession.__table__.create(connection)
        with Session(engine) as db:
            user = User(email="rotation-fixture@example.test", hashed_password="fixture", role="crew")
            db.add(user)
            db.flush()
            _, refresh = create_session(db, user, "user")
            db.commit()

        def rotate_first():
            with Session(engine) as db:
                result = rotate_session(db, refresh, "user")
                locked.set()
                if not release.wait(4):
                    raise AssertionError("Timed out waiting to release the first transaction")
                db.commit()
                return result is not None

        def rotate_second():
            with Session(engine) as db:
                started.set()
                result = rotate_session(db, refresh, "user")
                db.commit()
                return result is not None

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(rotate_first)
            assert locked.wait(4)
            second = pool.submit(rotate_second)
            assert started.wait(4)
            try:
                assert not second.done()
            finally:
                release.set()
            assert first.result(timeout=5) is True
            assert second.result(timeout=5) is False
    finally:
        release.set()
        engine.dispose()
        with control.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        control.dispose()


def test_postgres_password_reset_revokes_a_concurrent_login(monkeypatch):
    from app.api.v1 import routes_auth

    url = os.environ.get("WELFARE_INVITATION_POSTGRES_URL")
    if not url:
        pytest.skip("Designated disposable PostgreSQL fixture is not configured")
    parsed = make_url(url)
    if (parsed.get_backend_name(), parsed.host, parsed.port, parsed.database, parsed.username) != (
        "postgresql", "127.0.0.1", 55957, "company_ops_fixture", "fixture"
    ):
        pytest.fail("Refusing to run outside the designated disposable local fixture")
    schema = f"test_auth_reset_race_{uuid4().hex}"
    control = create_engine(url)
    with control.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema} -clock_timeout=5000"})
    locked, release, reset_started = Event(), Event(), Event()
    try:
        with engine.begin() as connection:
            User.__table__.create(connection)
            connection.execute(text("CREATE TABLE drivers (id INTEGER PRIMARY KEY)"))
            AuthSession.__table__.create(connection)
            PasswordReset.__table__.create(connection)
        with Session(engine) as db:
            user = User(email="race-fixture@example.com", hashed_password="old-hash", role="crew")
            db.add(user)
            db.flush()
            db.add(PasswordReset(user_id=user.id, token="123456", expires_at=datetime.utcnow() + timedelta(minutes=5)))
            db.commit()

        def verify(password, stored):
            if password == "old-password":
                locked.set()
                if not release.wait(4):
                    raise AssertionError("Timed out waiting to release login")
                return stored == "old-hash"
            return password == stored

        monkeypatch.setattr(routes_auth, "verify_password", verify)
        monkeypatch.setattr(routes_auth, "get_password_hash", lambda _: "new-hash")
        monkeypatch.setattr(routes_auth, "record_login", lambda *args, **kwargs: None)
        # F05-04: reset codes share the login attempt policy; its 1 s cooldown is not under test here.
        monkeypatch.setattr("app.services.attempt_limits.ATTEMPT_COOLDOWN", timedelta(0))

        def login():
            with Session(engine) as db:
                return routes_auth.login(routes_auth.LoginIn(email="race-fixture@example.com", password="old-password"), db=db)

        def reset():
            with Session(engine) as db:
                reset_started.set()
                return routes_auth.reset_password(routes_auth.ResetPasswordIn(email="race-fixture@example.com", code="123456", new_password="new-password"), db=db)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(login)
            assert locked.wait(4)
            second = pool.submit(reset)
            assert reset_started.wait(4)
            try:
                assert not second.done()
            finally:
                release.set()
            token = first.result(timeout=5).access_token
            second.result(timeout=5)
        with Session(engine) as db:
            assert resolve_session(db, token, "user") is None
    finally:
        release.set()
        engine.dispose()
        with control.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        control.dispose()
