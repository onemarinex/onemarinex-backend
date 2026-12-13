"""P2 migration checks only in a guarded, disposable fixture schema."""
import os
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from test_welfare_onboarding_migration import revision


def test_historical_manifest_migration_keeps_links_and_guards_rollback():
    url = os.environ.get("WELFARE_INVITATION_POSTGRES_URL")
    if not url:
        pytest.skip("Disposable PostgreSQL fixture unavailable")
    parsed = make_url(url)
    assert (parsed.host, parsed.port, parsed.database) == ("127.0.0.1", 55957, "company_ops_fixture")
    schema = "p2_migrations_" + uuid4().hex
    control = create_engine(url)
    with control.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE vessel_crew (id integer PRIMARY KEY, vessel_id integer NOT NULL)"))
            connection.execute(text("CREATE TABLE crew_assignments (id integer PRIMARY KEY, vessel_crew_id integer REFERENCES vessel_crew(id) ON DELETE SET NULL)"))
            connection.execute(text("INSERT INTO vessel_crew VALUES (11, 1)"))
            connection.execute(text("INSERT INTO crew_assignments VALUES (22, 11)"))
            migration = revision("a1c3e5f7b9d2_retain_historical_manifest_rows.py", connection)
            migration.upgrade()
            connection.execute(text("UPDATE vessel_crew SET vessel_id=NULL WHERE id=11"))
            assert connection.execute(text("SELECT vessel_crew_id FROM crew_assignments WHERE id=22")).scalar() == 11
            with pytest.raises(RuntimeError, match="Detached historical manifests"):
                migration.downgrade()
            assert connection.execute(text("SELECT count(*) FROM vessel_crew WHERE id=11")).scalar() == 1
            connection.execute(text("UPDATE vessel_crew SET vessel_id=1 WHERE id=11"))
            migration.downgrade()
            assert not next(column for column in inspect(connection).get_columns("vessel_crew") if column["name"] == "vessel_id")["nullable"]
    finally:
        engine.dispose()
        with control.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        control.dispose()
