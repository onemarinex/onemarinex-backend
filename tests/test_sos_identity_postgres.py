"""SOS uniqueness race against the designated disposable local PostgreSQL fixture."""
import importlib.util
import os
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from pathlib import Path
from threading import Event
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError


def test_database_serializes_competing_open_cases(monkeypatch):
    url = os.environ.get("WELFARE_INVITATION_POSTGRES_URL")
    if not url:
        pytest.skip("Designated disposable PostgreSQL fixture is not configured")
    parsed = make_url(url)
    if (parsed.get_backend_name(), parsed.host, parsed.port, parsed.database, parsed.username) != (
        "postgresql", "127.0.0.1", 55957, "company_ops_fixture", "fixture"
    ):
        pytest.fail("Refusing to run outside the designated disposable local fixture")
    schema = f"test_sos_identity_{uuid4().hex}"
    control = create_engine(url)
    with control.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema} -clock_timeout=5000 -cstatement_timeout=10000"})
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE crew_sos_requests (id INTEGER PRIMARY KEY, user_id INTEGER, status TEXT NOT NULL)"))
            path = Path(__file__).parents[1] / "alembic/versions/u7c8d9e0f1a2_sos_request_identity.py"
            spec = importlib.util.spec_from_file_location("sos_identity_migration_pg", path)
            migration = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(migration)
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
            migration.upgrade()
        inserted, release, started = Event(), Event(), Event()

        def first_case():
            with engine.begin() as connection:
                connection.execute(text("INSERT INTO crew_sos_requests VALUES (1, 1, 'ACTIVE', 'request-1')"))
                inserted.set()
                assert release.wait(5)

        def second_case():
            try:
                with engine.begin() as connection:
                    started.set()
                    connection.execute(text("INSERT INTO crew_sos_requests VALUES (2, 1, 'ACTIVE', 'request-2')"))
            except IntegrityError:
                return "conflict"
            return "inserted"

        with ThreadPoolExecutor(max_workers=2) as workers:
            first = workers.submit(first_case)
            assert inserted.wait(5)
            second = workers.submit(second_case)
            assert started.wait(5)
            try:
                with pytest.raises(TimeoutError):
                    second.result(timeout=0.2)
            finally:
                release.set()
            first.result(timeout=5)
            assert second.result(timeout=5) == "conflict"
        with engine.connect() as connection:
            assert connection.execute(text("SELECT count(*) FROM crew_sos_requests")).scalar_one() == 1
    finally:
        engine.dispose()
        with control.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        control.dispose()
