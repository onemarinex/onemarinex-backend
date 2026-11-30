import importlib.util
import os
from pathlib import Path
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url


def test_version_migration_preserves_existing_rows_and_can_be_reapplied(monkeypatch):
    path = Path(__file__).parents[1] / "alembic/versions/t6b7c8d9e0f1_sos_status_version.py"
    spec = importlib.util.spec_from_file_location("sos_status_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE crew_sos_requests (id INTEGER PRIMARY KEY, status TEXT NOT NULL)"))
        connection.execute(text("INSERT INTO crew_sos_requests (id, status) VALUES (7, 'CLOSED')"))
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        migration.upgrade()
        migration.downgrade()
        migration.upgrade()
        # The existing row is not written; the model reads NULL as version 1.
        assert connection.execute(text("SELECT id, status, status_version FROM crew_sos_requests")).one() == (7, "CLOSED", None)
    engine.dispose()


def test_version_migration_preserves_history_on_disposable_postgres(monkeypatch):
    url = os.environ.get("WELFARE_INVITATION_POSTGRES_URL")
    if not url:
        pytest.skip("Designated disposable PostgreSQL fixture is not configured")
    parsed = make_url(url)
    if (parsed.get_backend_name(), parsed.host, parsed.port, parsed.database, parsed.username) != (
        "postgresql", "127.0.0.1", 55957, "company_ops_fixture", "fixture"
    ):
        pytest.fail("Refusing to run outside the designated disposable local fixture")
    schema = f"test_sos_version_{uuid4().hex}"
    control = create_engine(url)
    with control.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema} -clock_timeout=5000"})
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE crew_sos_requests (id INTEGER PRIMARY KEY, status TEXT NOT NULL)"))
            connection.execute(text("INSERT INTO crew_sos_requests VALUES (7, 'CLOSED')"))
            path = Path(__file__).parents[1] / "alembic/versions/t6b7c8d9e0f1_sos_status_version.py"
            spec = importlib.util.spec_from_file_location("sos_version_migration_pg", path)
            migration = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(migration)
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
            migration.upgrade()
            migration.downgrade()
            migration.upgrade()
            assert tuple(connection.execute(text("SELECT id, status, status_version FROM crew_sos_requests")).one()) == (7, "CLOSED", None)
    finally:
        engine.dispose()
        with control.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        control.dispose()
