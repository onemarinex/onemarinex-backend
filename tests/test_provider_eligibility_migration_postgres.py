"""b2d4f6a8c0e1 provider eligibility migration, only in a guarded disposable fixture schema."""
import os
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from test_welfare_onboarding_migration import revision

MIGRATION = "b2d4f6a8c0e1_provider_availability_and_agencies.py"


@pytest.fixture
def connection():
    url = os.environ.get("WELFARE_INVITATION_POSTGRES_URL")
    if not url:
        pytest.skip("Disposable PostgreSQL fixture unavailable")
    parsed = make_url(url)
    assert (parsed.host, parsed.port, parsed.database) == ("127.0.0.1", 55957, "company_ops_fixture")
    schema = "p2_provider_migration_" + uuid4().hex
    control = create_engine(url)
    with control.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    scratch = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    try:
        with scratch.begin() as conn:
            conn.execute(text("CREATE TABLE agent_profiles (id integer PRIMARY KEY)"))
            conn.execute(text("CREATE TABLE aggregator_profiles (id integer PRIMARY KEY)"))
            conn.execute(text(
                "CREATE TABLE agency_transfers (id integer PRIMARY KEY, agency_id integer, provider_id integer, status text)"))
            yield conn
    finally:
        scratch.dispose()
        with control.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        control.dispose()


def _columns(conn):
    return {c["name"] for c in inspect(conn).get_columns("aggregator_profiles")}


def test_history_grants_no_new_authorisation_and_rollback_is_guarded(connection):
    connection.execute(text("INSERT INTO agent_profiles VALUES (1), (2)"))
    connection.execute(text("INSERT INTO aggregator_profiles VALUES (7), (8)"))
    # Completed, cancelled and cross-port history alike.
    connection.execute(text(
        "INSERT INTO agency_transfers VALUES (1, 1, 7, 'COMPLETED'), (2, 2, 7, 'CANCELLED'), (3, 2, 8, 'OFFERED')"))
    history = connection.execute(text("SELECT * FROM agency_transfers ORDER BY id")).all()
    migration = revision(MIGRATION, connection)

    migration.upgrade()

    assert connection.execute(text("SELECT count(*) FROM aggregator_authorized_agencies")).scalar() == 0
    assert connection.execute(text(
        "SELECT bool_and(crew_requests_enabled) AND bool_and(agency_transfers_enabled) FROM aggregator_profiles"
    )).scalar() is True
    assert connection.execute(text("SELECT * FROM agency_transfers ORDER BY id")).all() == history

    connection.execute(text("INSERT INTO aggregator_authorized_agencies VALUES (7, 2)"))
    with pytest.raises(RuntimeError, match="refusing to remove"):
        migration.downgrade()
    assert {"crew_requests_enabled", "agency_transfers_enabled"} <= _columns(connection)
    assert connection.execute(text("SELECT count(*) FROM aggregator_authorized_agencies")).scalar() == 1


def test_rollback_is_clean_when_no_provider_exists(connection):
    migration = revision(MIGRATION, connection)
    migration.upgrade()

    migration.downgrade()

    assert "aggregator_authorized_agencies" not in inspect(connection).get_table_names()
    assert not {"crew_requests_enabled", "agency_transfers_enabled"} & _columns(connection)
