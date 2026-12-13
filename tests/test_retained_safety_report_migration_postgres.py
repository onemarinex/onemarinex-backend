"""Stored export byte/hash immutability and safe schema rollback on PostgreSQL."""
import os
import subprocess
import sys
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from test_welfare_onboarding_migration import revision


@pytest.fixture
def isolated_schema():
    url = os.environ.get("WELFARE_INVITATION_POSTGRES_URL")
    if not url:
        pytest.skip("Disposable PostgreSQL fixture unavailable")
    parsed = make_url(url)
    assert (parsed.get_backend_name(), parsed.host, parsed.port, parsed.database, parsed.username) == (
        "postgresql", "127.0.0.1", 55957, "company_ops_fixture", "fixture")
    assert "options" not in parsed.query
    schema = "report_pdf_" + uuid4().hex
    control = create_engine(url)
    with control.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    scoped = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    try:
        yield scoped, schema
    finally:
        scoped.dispose()
        with control.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        control.dispose()


@pytest.fixture
def connection(isolated_schema):
    scoped, _ = isolated_schema
    with scoped.begin() as conn:
        conn.execute(text("""CREATE TABLE report_snapshots (id integer PRIMARY KEY,
            report_kind text, source_id integer, source_reference text, payload json,
            payload_sha256 text, created_at timestamptz, agency_id integer)"""))
        conn.execute(text("""INSERT INTO report_snapshots VALUES
            (1,'sos',1,'SOS-1','{"note":"original"}','original-hash',now(),1)"""))
        yield conn


def test_upgrade_retains_legacy_payload_and_freezes_published_bytes(connection):
    migration = revision("c3e5a7b9d1f2_retained_safety_report_pdf.py", connection)
    original = connection.execute(text("SELECT payload::text, payload_sha256 FROM report_snapshots WHERE id=1")).one()
    migration.upgrade()
    assert connection.execute(text("SELECT payload::text, payload_sha256 FROM report_snapshots WHERE id=1")).one() == original
    assert connection.execute(text("SELECT pdf_bytes FROM report_snapshots WHERE id=1")).scalar() is None
    connection.execute(text("""UPDATE report_snapshots SET pdf_bytes=:pdf,pdf_sha256='byte-hash',
        pdf_render_options='{"notes": true}',pdf_retained_at=now() WHERE id=1"""), {"pdf": b"%PDF-1.3\noriginal\n%%EOF"})
    for statement in (
        "UPDATE report_snapshots SET pdf_bytes='replacement' WHERE id=1",
        "UPDATE report_snapshots SET pdf_sha256='replacement' WHERE id=1",
        "UPDATE report_snapshots SET payload='{}' WHERE id=1",
        "UPDATE report_snapshots SET payload_sha256='replacement' WHERE id=1",
        "UPDATE report_snapshots SET pdf_render_options='{}' WHERE id=1",
        "DELETE FROM report_snapshots WHERE id=1",
    ):
        with pytest.raises(DBAPIError, match="immutable"):
            with connection.begin_nested():
                connection.execute(text(statement))
    # Agency correction has its own retained audit; it changes scope, never artifact bytes.
    connection.execute(text("UPDATE report_snapshots SET agency_id=2 WHERE id=1"))
    assert bytes(connection.execute(text("SELECT pdf_bytes FROM report_snapshots WHERE id=1")).scalar()) == b"%PDF-1.3\noriginal\n%%EOF"
    with pytest.raises(RuntimeError, match="Retained report PDFs"):
        migration.downgrade()


def test_clean_rollback_keeps_older_payloads(connection):
    migration = revision("c3e5a7b9d1f2_retained_safety_report_pdf.py", connection)
    migration.upgrade()
    migration.downgrade()
    assert "pdf_bytes" not in {column["name"] for column in inspect(connection).get_columns("report_snapshots")}
    assert connection.execute(text("SELECT payload_sha256 FROM report_snapshots WHERE id=1")).scalar() == "original-hash"


def test_clean_baseline_and_startup_repair_enforce_immutability(isolated_schema):
    scoped, schema = isolated_schema
    # A separate interpreter binds every startup module and Alembic to the same
    # disposable schema, without changing the parent process's database.
    env = dict(os.environ, DATABASE_URL=os.environ["WELFARE_INVITATION_POSTGRES_URL"],
               PGOPTIONS=f"-csearch_path={schema} -clock_timeout=5000")
    subprocess.run([sys.executable, "-m", "app.db.migrate"], check=True, env=env, timeout=60)
    with scoped.begin() as conn:
        assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        conn.execute(text("""INSERT INTO report_snapshots
            (report_kind, source_id, source_reference, payload, payload_sha256, pdf_bytes)
            VALUES ('sos',1,'SOS-1','{}','original','original')"""))
        with pytest.raises(DBAPIError, match="immutable"):
            with conn.begin_nested():
                conn.execute(text("DELETE FROM report_snapshots"))
        conn.execute(text("ALTER TABLE report_snapshots DISABLE TRIGGER immutable_operational_report_artifact"))
    subprocess.run([sys.executable, "-c", """
from unittest.mock import patch
import app.main as application
with patch.object(application.scheduler, "start"), patch.object(application.scheduler, "add_job"):
    application.on_startup()
"""], check=True, env=env, timeout=60)
    with scoped.begin() as conn:
        with pytest.raises(DBAPIError, match="immutable"):
            with conn.begin_nested():
                conn.execute(text("UPDATE report_snapshots SET pdf_bytes = 'new'"))
        assert bytes(conn.execute(text("SELECT pdf_bytes FROM report_snapshots")).scalar_one()) == b"original"
