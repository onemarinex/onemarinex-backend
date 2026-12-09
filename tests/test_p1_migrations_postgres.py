"""Composite identity and Other-passenger upgrades retain safe rollback boundaries."""
import os
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from test_welfare_onboarding_migration import revision


def test_p1_migrations_upgrade_and_preserve_distinct_history_on_rollback():
    url = os.environ.get("WELFARE_INVITATION_POSTGRES_URL")
    if not url:
        pytest.skip("Disposable PostgreSQL fixture unavailable")
    parsed = make_url(url)
    assert (parsed.host, parsed.port, parsed.database) == ("127.0.0.1", 55957, "company_ops_fixture")
    schema = "p1_migrations_" + uuid4().hex
    control = create_engine(url)
    with control.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE agency_transfers (id integer PRIMARY KEY)"))
            conn.execute(text("""CREATE TABLE crew_assignments (
                id integer PRIMARY KEY, vessel_call_id integer, ended_at timestamp,
                crew_profile_id integer, passport_number text, nationality text)"""))
            conn.execute(text("""CREATE UNIQUE INDEX uq_crew_assignments_active_pending_passport
                ON crew_assignments (vessel_call_id, upper(replace(trim(passport_number), ' ', '')))
                WHERE ended_at IS NULL AND crew_profile_id IS NULL
                  AND passport_number IS NOT NULL AND trim(passport_number) <> ''"""))
            conn.execute(text("INSERT INTO crew_assignments VALUES (1, 9, NULL, NULL, 'P7654321', 'IN')"))
            directory = Path(__file__).parents[1] / "alembic/versions"
            transfer = revision(next(directory.glob("f3a5c7e9b1d2*")).name, conn)
            identity = revision(next(directory.glob("f9d1b3c5e7a9*")).name, conn)
            assert identity.down_revision == transfer.revision
            transfer.upgrade()
            identity.upgrade()
            conn.execute(text("INSERT INTO agency_transfers VALUES (1, 3)"))
            conn.execute(text("INSERT INTO crew_assignments VALUES (2, 9, NULL, NULL, 'P7654321', 'PH')"))
            with pytest.raises(RuntimeError, match="Distinct nationality"):
                identity.downgrade()
            with pytest.raises(RuntimeError, match="Retained Other"):
                transfer.downgrade()
            assert conn.execute(text("SELECT count(*) FROM crew_assignments")).scalar() == 2
            conn.execute(text("DELETE FROM crew_assignments WHERE id=2"))
            conn.execute(text("DELETE FROM agency_transfers"))
            identity.downgrade()
            transfer.downgrade()
            assert "passenger_count" not in {column["name"] for column in inspect(conn).get_columns("agency_transfers")}
    finally:
        engine.dispose()
        with control.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        control.dispose()
