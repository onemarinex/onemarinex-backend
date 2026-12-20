"""Building an empty database: the supported paths give the same schema.

The Alembic history is not replayable from base (root revision 0befe5cfff10
ALTERs tables no revision creates), so the supported ways to build an empty
database are the ones production uses:

  A. start the app (`on_startup`: create_all, ensure_* guards, stamp head);
  B. `python -m app.db.migrate` (create_all + stamp head), then start the app.

This builds both on throwaway databases (each in its own process, because the
app binds its engine to DATABASE_URL at import) and compares tables, columns,
indexes, constraints, triggers and functions. It also pins the drift of B
before the app first starts, and that a raw `alembic upgrade heads` on an
empty database still fails, so a change to either shows up here.

Opt-in: EMPTY_DB_BUILD_ADMIN_URL=postgresql://user:pass@127.0.0.1:port/postgres
"""
import os
import pathlib
import subprocess
import sys
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

BACKEND = pathlib.Path(__file__).resolve().parent.parent
ADMIN_URL = os.environ.get("EMPTY_DB_BUILD_ADMIN_URL")
STARTUP = (
    "import app.main as m; m.scheduler.start=lambda *a,**k:None; "
    "m.scheduler.add_job=lambda *a,**k:None; m.on_startup()"
)
# Guard-only objects that `app.db.migrate` (create_all + stamp) does not build;
# the app's first startup adds them.
GUARD_ONLY = {
    ("extension", "extension", "btree_gist"),
    ("constraint", "chat_messages", "fk_chat_messages_reply_to_id"),
    ("constraint", "crew_profiles", "fk_crew_profiles_selected_vessel_id"),
    ("constraint", "incidents", "fk_incidents_vessel_id"),
    ("index", "crew_assignments", "uq_crew_assignments_public_ref"),
    *((kind, "vessel_role_claims", name) for kind in ("constraint", "index") for name in (
        "uq_fleet_identity_role_period", "uq_vessel_role_claims_accepted_no_overlap")),
    ("index", "vessel_role_claims", "uq_vessel_role_claims_no_overlap"),
    ("constraint", "vessel_role_claims", "uq_vessel_role_claims_no_overlap"),
    ("trigger", "vessel_role_claims", "company_fleet_identity_guard"),
    *(("function", "function", name) for name in (
        "canonical_fleet_imo", "guard_company_fleet_identity",
        "reject_welfare_profile_audit_mutation", "reject_welfare_publication_mutation")),
    ("trigger", "welfare_profile_audit", "immutable_welfare_profile_audit"),
    *(("trigger", table, "immutable_welfare_publication") for table in (
        "welfare_publication_policy", "welfare_publication_months", "welfare_publication_cohorts",
        "welfare_published_responses", "welfare_publication_embargoes")),
}


@pytest.fixture
def databases():
    if not ADMIN_URL:
        pytest.skip("Set EMPTY_DB_BUILD_ADMIN_URL to a disposable local PostgreSQL server")
    admin = make_url(ADMIN_URL)
    if admin.host != "127.0.0.1":
        pytest.fail("Refusing to create databases on a non-local server")
    control = create_engine(ADMIN_URL, isolation_level="AUTOCOMMIT")
    names = []

    def new():
        name = "emptybuild_" + uuid4().hex[:12]
        with control.connect() as connection:
            connection.execute(text(f'CREATE DATABASE "{name}"'))
        names.append(name)
        return admin.set(database=name).render_as_string(hide_password=False)

    try:
        yield new
    finally:
        with control.connect() as connection:
            for name in names:
                connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        control.dispose()


def run(url, *args):
    env = {**os.environ, "DATABASE_URL": url}
    return subprocess.run(args, cwd=BACKEND, env=env, capture_output=True, text=True, timeout=300)


def python(url, *args):
    result = run(url, sys.executable, *args)
    assert result.returncode == 0, result.stderr[-3000:]
    return result


def alembic(url, *args):
    return run(url, sys.executable, "-m", "alembic", *args)


def snapshot(url):
    queries = {
        "column": """SELECT table_name, column_name || ' ' || udt_name || ' ' ||
                COALESCE(character_maximum_length::text, '') || ' ' || is_nullable || ' ' ||
                COALESCE(column_default, '')
            FROM information_schema.columns WHERE table_schema = 'public'""",
        "index": "SELECT tablename, indexname || ' ' || indexdef FROM pg_indexes WHERE schemaname = 'public'",
        "constraint": """SELECT conrelid::regclass::text, conname || ' ' || pg_get_constraintdef(oid)
            FROM pg_constraint WHERE connamespace = 'public'::regnamespace""",
        "trigger": """SELECT tgrelid::regclass::text, tgname || ' ' || pg_get_triggerdef(oid)
            FROM pg_trigger WHERE NOT tgisinternal""",
        "function": """SELECT 'function', proname || ' ' || md5(pg_get_functiondef(oid))
            FROM pg_proc p WHERE pronamespace = 'public'::regnamespace AND prokind = 'f'
                AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = p.oid AND d.deptype = 'e')""",
        "extension": "SELECT 'extension', extname FROM pg_extension",
        "table": """SELECT 'table', table_name FROM information_schema.tables
            WHERE table_schema = 'public'""",
    }
    engine = create_engine(url)
    try:
        with engine.connect() as connection:
            return {(kind, *row) for kind, sql in queries.items() for row in connection.execute(text(sql))}
    finally:
        engine.dispose()


def names(rows):
    """(kind, table, object name) -- for readable drift messages."""
    return {(kind, table, detail.split(" ")[0]) for kind, table, detail in rows}


def heads():
    out = run(ADMIN_URL, sys.executable, "-m", "alembic", "heads").stdout
    return {line.split()[0] for line in out.splitlines() if line.strip()}


def current(url):
    out = alembic(url, "current").stdout
    return {line.split()[0] for line in out.splitlines() if line.strip()}


def test_supported_empty_database_builds_match(databases):
    startup_url, migrate_url = databases(), databases()

    python(startup_url, "-c", STARTUP)
    startup = snapshot(startup_url)
    assert current(startup_url) == heads()
    # The stamp is honest: replaying head against it changes nothing.
    assert alembic(startup_url, "upgrade", "heads").returncode == 0
    assert snapshot(startup_url) == startup

    python(migrate_url, "-m", "app.db.migrate")
    assert current(migrate_url) == heads()
    before_boot = snapshot(migrate_url)
    drift = names(startup ^ before_boot)
    assert drift == GUARD_ONLY, f"unexpected drift: {sorted(drift ^ GUARD_ONLY)}"

    python(migrate_url, "-c", STARTUP)
    after_boot = snapshot(migrate_url)
    assert after_boot == startup, f"drift: {sorted(names(after_boot ^ startup))}"


def test_raw_alembic_replay_from_empty_is_unsupported(databases):
    url = databases()
    result = alembic(url, "upgrade", "heads")
    assert result.returncode != 0
    assert 'relation "rfq_quotes" does not exist' in result.stderr
    assert current(url) == set()


def test_assignment_preflight_checks_booking_uniqueness_on_clean_boot(databases):
    from scripts.preflight_assignment_scoped_operations import _has_unique_booking_link

    url = databases()
    python(url, "-c", STARTUP)
    python(url, "-m", "scripts.preflight_assignment_scoped_operations", "--strict-historical")
    engine = create_engine(url)
    try:
        with engine.connect() as connection:
            connection.execute(text("DROP INDEX ix_driver_magic_links_booking_id"))
            assert not _has_unique_booking_link(connection)
            for kind, keys, expected in (
                ("INDEX", "(booking_id)", False),
                ("UNIQUE INDEX", "(booking_id, token)", False),
                ("UNIQUE INDEX", "(booking_id) WHERE revoked_at IS NULL", False),
                ("UNIQUE INDEX", "(booking_id)", True),
            ):
                connection.execute(text(
                    f"CREATE {kind} uq_driver_magic_links_booking_id ON driver_magic_links {keys}"
                ))
                assert _has_unique_booking_link(connection) is expected
                connection.execute(text("DROP INDEX uq_driver_magic_links_booking_id"))
    finally:
        engine.dispose()


# Head before the 29 November remediation round, i.e. what a deployed database
# booted by the previous release is stamped at.
PREVIOUS_RELEASE = "d6f7a8b9c0d1"


def test_guarded_database_at_previous_stamp_upgrades_cleanly(databases):
    """Production boots first (guards add the new columns), then runs migrations.

    So every migration a guard mirrors must tolerate its change already being
    there; a plain add_column fails with DuplicateColumn and blocks the deploy.
    """
    url = databases()
    python(url, "-c", STARTUP)
    assert alembic(url, "stamp", "--purge", PREVIOUS_RELEASE).returncode == 0
    result = alembic(url, "upgrade", "heads")
    assert result.returncode == 0, result.stderr[-1500:]
    assert current(url) == heads()


def test_guarded_database_at_december_stamp_preserves_existing_scan_keys(databases):
    """Replay the December stamp with the scan guard present and five fields absent."""
    from sqlalchemy.exc import IntegrityError

    url = databases()
    python(url, "-c", STARTUP)
    engine = create_engine(url)
    try:
        with engine.begin() as db:
            db.execute(text("ALTER TABLE password_resets DROP COLUMN failed_attempts, DROP COLUMN max_attempts"))
            db.execute(text("ALTER TABLE agency_transfers DROP COLUMN passenger_count"))
            db.execute(text("ALTER TABLE aggregator_profiles DROP COLUMN crew_requests_enabled, "
                            "DROP COLUMN agency_transfers_enabled"))
            user_id = db.scalar(text("INSERT INTO users (email, hashed_password) "
                                     "VALUES ('scan@example.invalid', 'x') RETURNING id"))
            insert = text("INSERT INTO facility_scans (user_id, event_key) VALUES (:id, 'scan-retry')")
            db.execute(insert, {"id": user_id})
        assert alembic(url, "stamp", "--purge", "s0t1u2v3w4x5").returncode == 0
        python(url, "-m", "app.db.migrate")
        assert current(url) == heads()
        # Confirm the migration itself repaired the schema before startup guards run.
        with engine.connect() as db:
            db.execute(text("SELECT failed_attempts, max_attempts FROM password_resets LIMIT 0"))
            db.execute(text("SELECT passenger_count FROM agency_transfers LIMIT 0"))
            db.execute(text("SELECT crew_requests_enabled, agency_transfers_enabled FROM aggregator_profiles LIMIT 0"))
            assert db.execute(text("SELECT user_id, event_key FROM facility_scans")).one() == (user_id, "scan-retry")
            with pytest.raises(IntegrityError, match="uq_facility_scan_event"):
                db.execute(insert, {"id": user_id})
        python(url, "-c", STARTUP)
    finally:
        engine.dispose()


@pytest.mark.parametrize("stamp", ["empty", "head", "s0t1u2v3w4x5"])
def test_migrate_repairs_before_boot_and_preserves_port_codes(databases, stamp):
    """Reproduce the schema-copy drift with and without an Alembic ledger."""
    url = databases()
    python(url, "-c", STARTUP)
    engine = create_engine(url)
    ports = [(501, "Demo", "DEM", "demo"), (502, "Second", "SEC", "second")]
    try:
        with engine.begin() as db:
            db.execute(text("""
                INSERT INTO ports (id, name, code, canonical_key, is_active) VALUES
                    (501, 'Demo', 'DEM', 'demo', true), (502, 'Second', 'SEC', 'second', true);
                INSERT INTO port_rules (port_name, timezone) VALUES ('DEM', 'Asia/Dubai');
                INSERT INTO password_resets(token, expires_at) VALUES ('before', now() + interval '1 day');
                ALTER TABLE password_resets DROP COLUMN failed_attempts, DROP COLUMN max_attempts;
                ALTER TABLE agency_transfers DROP COLUMN passenger_count;
                ALTER TABLE aggregator_profiles DROP COLUMN crew_requests_enabled, DROP COLUMN agency_transfers_enabled;
                ALTER TABLE cab_bookings DROP COLUMN planned_return_time
            """))
            if stamp == "empty":
                db.execute(text("DELETE FROM alembic_version"))
        if stamp not in ("empty", "head"):
            assert alembic(url, "stamp", "--purge", stamp).returncode == 0
        python(url, "-m", "app.db.migrate")
        assert current(url) == heads()
        with engine.begin() as db:
            db.execute(text("SELECT passenger_count FROM agency_transfers LIMIT 0"))
            db.execute(text("SELECT planned_return_time FROM cab_bookings LIMIT 0"))
            db.execute(text("SELECT crew_requests_enabled, agency_transfers_enabled FROM aggregator_profiles LIMIT 0"))
            assert db.execute(text("""SELECT failed_attempts, max_attempts, expires_at <= timezone('UTC', now())
                                      FROM password_resets WHERE token='before'""")).one() == (0, 5, True)
            db.execute(text("INSERT INTO password_resets(token, expires_at) VALUES ('after', now() + interval '1 day')"))
        for args in [("-m", "app.db.migrate"), ("-c", STARTUP), ("-c", STARTUP)]:
            python(url, *args)
            with engine.connect() as db:
                assert db.execute(text("SELECT id, name, code, canonical_key FROM ports ORDER BY id")).all() == ports
                assert db.scalar(text("SELECT timezone FROM port_rules WHERE port_name='DEM'")) == "Asia/Dubai"
                assert db.scalar(text("SELECT expires_at > timezone('UTC', now()) FROM password_resets WHERE token='after'"))
    finally:
        engine.dispose()


def test_invalid_unstamped_schema_rolls_back_before_stamp(databases):
    url = databases()
    python(url, "-m", "app.db.migrate")
    engine = create_engine(url)
    try:
        with engine.begin() as db:
            db.execute(text("DELETE FROM alembic_version"))
            db.execute(text("ALTER TABLE agency_transfers DROP COLUMN passenger_count"))
            db.execute(text("ALTER TABLE ports DROP COLUMN name"))
        outcome = run(url, sys.executable, "-m", "app.db.migrate")
        assert outcome.returncode != 0
        assert "ports.name" in outcome.stderr
        assert current(url) == set()
        with engine.connect() as db:
            assert not db.scalar(text("""SELECT EXISTS (SELECT FROM information_schema.columns
                WHERE table_name='agency_transfers' AND column_name='passenger_count')"""))
    finally:
        engine.dispose()


def test_port_identity_guard_stops_on_ambiguous_keys_without_merging(monkeypatch):
    from app import main

    engine = create_engine("sqlite://")
    monkeypatch.setattr(main, "engine", engine)
    monkeypatch.setattr(main, "ddl_transaction", engine.begin)
    try:
        with engine.begin() as db:
            db.execute(text("CREATE TABLE ports (id INTEGER, name TEXT, code TEXT, canonical_key TEXT)"))
            db.execute(text("""INSERT INTO ports VALUES
                (1, 'North', 'EXT-01', 'north'), (2, 'South', 'EXT-02', 'north')"""))
        with pytest.raises(RuntimeError, match="Duplicate port identities"):
            main.ensure_port_identity_schema()
        with engine.begin() as db:
            assert db.execute(text("SELECT code, canonical_key FROM ports ORDER BY id")).all() == [
                ("EXT-01", "north"), ("EXT-02", "north")]
            db.execute(text("UPDATE ports SET canonical_key='south' WHERE id=2"))
        main.ensure_port_identity_schema()
    finally:
        engine.dispose()
