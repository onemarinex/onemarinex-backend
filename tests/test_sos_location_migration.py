import importlib.util
import os
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url


def _migration():
    path = Path(__file__).resolve().parents[1] / "alembic/versions/v8d9e0f1a2b3_sos_location_metadata.py"
    spec = importlib.util.spec_from_file_location("sos_location_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    return migration


def test_location_migration_preserves_historical_cases():
    engine = create_engine("sqlite:///:memory:")
    migration = _migration()
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE crew_sos_requests (id INTEGER PRIMARY KEY, status VARCHAR(32))"))
        connection.execute(text("INSERT INTO crew_sos_requests (id, status) VALUES (1, 'CLOSED')"))
        with patch.object(migration, "op", Operations(MigrationContext.configure(connection))):
            migration.upgrade()
            migration.downgrade()
            migration.upgrade()
        row = connection.execute(text("SELECT status, location_captured_at, location_accuracy_m FROM crew_sos_requests WHERE id = 1")).one()
        assert tuple(row) == ("CLOSED", None, None)
    engine.dispose()


def test_location_migration_on_disposable_postgres():
    url = os.environ.get("WELFARE_INVITATION_POSTGRES_URL")
    if not url:
        pytest.skip("Designated disposable PostgreSQL fixture is not configured")
    parsed = make_url(url)
    if (parsed.get_backend_name(), parsed.host, parsed.port, parsed.database, parsed.username) != (
        "postgresql", "127.0.0.1", 55957, "company_ops_fixture", "fixture"
    ):
        pytest.fail("Refusing to run outside the designated disposable local fixture")
    schema = f"test_sos_location_{uuid4().hex}"
    control = create_engine(url)
    with control.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema} -clock_timeout=5000"})
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE crew_sos_requests (id INTEGER PRIMARY KEY, status VARCHAR(32))"))
            connection.execute(text("INSERT INTO crew_sos_requests VALUES (1, 'CLOSED')"))
            migration = _migration()
            with patch.object(migration, "op", Operations(MigrationContext.configure(connection))):
                migration.upgrade()
                migration.downgrade()
                migration.upgrade()
            assert tuple(connection.execute(text("SELECT status, location_captured_at, location_accuracy_m FROM crew_sos_requests WHERE id=1")).one()) == ("CLOSED", None, None)
            captured = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
            connection.execute(text("UPDATE crew_sos_requests SET location_captured_at=:captured, location_accuracy_m=12 WHERE id=1"), {"captured": captured})
            row = connection.execute(text("SELECT location_captured_at, location_accuracy_m FROM crew_sos_requests WHERE id=1")).one()
            assert row[0] == captured and row[1] == 12
    finally:
        engine.dispose()
        with control.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        control.dispose()
