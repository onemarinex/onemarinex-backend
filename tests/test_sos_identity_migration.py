import importlib.util
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text


def load_migration(connection, monkeypatch):
    path = Path(__file__).parents[1] / "alembic/versions/u7c8d9e0f1a2_sos_request_identity.py"
    spec = importlib.util.spec_from_file_location("sos_identity_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
    return migration


def test_migration_preserves_history_and_can_be_reapplied(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE crew_sos_requests (id INTEGER PRIMARY KEY, user_id INTEGER, status TEXT NOT NULL)"))
        connection.execute(text("INSERT INTO crew_sos_requests VALUES (1, 1, 'CLOSED'), (2, 1, 'ACTIVE')"))
        migration = load_migration(connection, monkeypatch)
        migration.upgrade()
        migration.downgrade()
        migration.upgrade()
        assert connection.execute(text("SELECT id, status FROM crew_sos_requests ORDER BY id")).all() == [(1, "CLOSED"), (2, "ACTIVE")]
        assert {"uq_crew_sos_active_owner", "uq_crew_sos_owner_request"} <= {i["name"] for i in inspect(connection).get_indexes("crew_sos_requests")}
    engine.dispose()


def test_migration_refuses_duplicate_open_cases_without_changing_history(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE crew_sos_requests (id INTEGER PRIMARY KEY, user_id INTEGER, status TEXT NOT NULL)"))
        connection.execute(text("INSERT INTO crew_sos_requests VALUES (1, 1, 'ACTIVE'), (2, 1, 'ACKNOWLEDGED')"))
        with pytest.raises(RuntimeError, match="reconciliation"):
            load_migration(connection, monkeypatch).upgrade()
        assert connection.execute(text("SELECT count(*) FROM crew_sos_requests")).scalar_one() == 2
        assert "client_request_id" not in {c["name"] for c in inspect(connection).get_columns("crew_sos_requests")}
    engine.dispose()
