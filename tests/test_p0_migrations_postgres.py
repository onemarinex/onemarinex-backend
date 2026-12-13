"""Exercise the two new migrations in an isolated schema of the local fixture."""
import importlib.util
import os
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from alembic.migration import MigrationContext
from alembic.operations import Operations


def test_p0_migrations_upgrade_and_safe_downgrade():
    url = os.environ.get("WELFARE_INVITATION_POSTGRES_URL")
    if not url:
        pytest.skip("Disposable PostgreSQL fixture unavailable")
    parsed = make_url(url)
    assert (parsed.host, parsed.port, parsed.database) == ("127.0.0.1", 55957, "company_ops_fixture")
    schema = "p0_migrations_" + uuid4().hex
    control = create_engine(url)
    with control.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE password_resets (id integer, expires_at timestamp)"))
            conn.execute(text("INSERT INTO password_resets VALUES (1, CURRENT_TIMESTAMP + INTERVAL '1 day')"))
            conn.execute(text("CREATE TYPE bookingstatus AS ENUM ('completed')"))
            conn.execute(text("CREATE TABLE cab_bookings (status bookingstatus)"))
        migrations = []
        for prefix in ("d7b9f1a3c5e7", "e8c0a2b4d6f8"):
            path = next((Path(__file__).parents[1] / "alembic/versions").glob(prefix + "*.py"))
            spec = importlib.util.spec_from_file_location(prefix, path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            migrations.append(module)
        with engine.connect() as conn:
            context = MigrationContext.configure(conn)
            with Operations.context(context):
                for migration in migrations:
                    with context.begin_transaction():
                        migration.upgrade()
                row = conn.execute(text("SELECT failed_attempts, max_attempts, expires_at <= CURRENT_TIMESTAMP FROM password_resets")).one()
                assert tuple(row) == (0, 5, True)
                conn.execute(text("INSERT INTO cab_bookings VALUES ('service_unavailable')"))
                conn.commit()
                with pytest.raises(RuntimeError, match="Retained"):
                    migrations[1].downgrade()
                conn.rollback()
                conn.execute(text("DELETE FROM cab_bookings"))
                migrations[1].downgrade()
                migrations[0].downgrade()
                conn.commit()
                assert conn.execute(text("SELECT count(*) FROM information_schema.columns WHERE table_schema=:schema AND table_name='password_resets' AND column_name IN ('failed_attempts','max_attempts')"), {"schema": schema}).scalar() == 0
    finally:
        engine.dispose()
        with control.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        control.dispose()
