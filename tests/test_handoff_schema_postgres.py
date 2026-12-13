"""Regression: ensure_handoff_schema repairs an old handoff database in place and is safe to replay."""
import os
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

from app.db.handoff_schema import ensure_handoff_schema

INDEX = "uq_crew_assignments_active_pending_passport"
WHERE = "ended_at IS NULL AND crew_profile_id IS NULL AND passport_number IS NOT NULL AND trim(passport_number) <> ''"


@pytest.fixture
def scoped():
    url = os.environ.get("WELFARE_INVITATION_POSTGRES_URL")
    if not url:
        pytest.skip("Disposable PostgreSQL fixture unavailable")
    parsed = make_url(url)
    assert (parsed.get_backend_name(), parsed.host, parsed.port, parsed.database, parsed.username) == (
        "postgresql", "127.0.0.1", 55957, "company_ops_fixture", "fixture")
    assert "options" not in parsed.query
    schema = "handoff_" + uuid4().hex
    control = create_engine(url)
    with control.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    try:
        with engine.begin() as conn:
            for ddl in (
                "CREATE TYPE bookingstatus AS ENUM ('pending', 'confirmed', 'cancelled')",
                "CREATE TABLE password_resets (id integer PRIMARY KEY, user_id integer, token text, expires_at timestamp, created_at timestamp)",
                "CREATE TABLE aggregator_profiles (id integer PRIMARY KEY, name text)",
                "CREATE TABLE agency_transfers (id integer PRIMARY KEY, agency_id integer, provider_id integer REFERENCES aggregator_profiles (id))",
                "CREATE TABLE vessel_crew (id integer PRIMARY KEY, vessel_id integer NOT NULL, name text)",
                """CREATE TABLE crew_assignments (id serial PRIMARY KEY, vessel_call_id integer, crew_profile_id integer,
                    passport_number text, nationality text, ended_at timestamp)""",
                f"""CREATE UNIQUE INDEX {INDEX} ON crew_assignments
                    (vessel_call_id, upper(replace(trim(passport_number), ' ', ''))) WHERE {WHERE}""",
                "INSERT INTO password_resets VALUES (1, 1, 'old-token', now() + interval '1 hour', now())",
                "INSERT INTO aggregator_profiles VALUES (1, 'provider-a'), (2, 'provider-b')",
            ):
                conn.execute(text(ddl))
        yield engine
    finally:
        engine.dispose()
        with control.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        control.dispose()


def ensure(engine):
    with engine.begin() as conn:
        ensure_handoff_schema(conn)


def columns(conn, table):
    return {c["name"]: c for c in inspect(conn).get_columns(table)}


def test_guard_replays_twice_without_changing_repaired_schema(scoped):
    ensure(scoped)
    with scoped.connect() as conn:
        first = {t: set(columns(conn, t)) for t in ("password_resets", "aggregator_profiles", "agency_transfers", "vessel_crew")}
        first_index = conn.execute(text("SELECT indexdef FROM pg_indexes WHERE schemaname=current_schema() AND indexname = :n"), {"n": INDEX}).scalar_one()
    ensure(scoped)
    with scoped.connect() as conn:
        assert {t: set(columns(conn, t)) for t in first} == first
        assert conn.execute(text("SELECT indexdef FROM pg_indexes WHERE schemaname=current_schema() AND indexname = :n"), {"n": INDEX}).scalar_one() == first_index
        assert {"failed_attempts", "max_attempts"} <= first["password_resets"]
        assert {"crew_requests_enabled", "agency_transfers_enabled"} <= first["aggregator_profiles"]
        assert "passenger_count" in first["agency_transfers"]
        assert columns(conn, "vessel_crew")["vessel_id"]["nullable"]
        labels = conn.execute(text("SELECT unnest(enum_range(NULL::bookingstatus))::text")).scalars().all()
        assert labels.count("service_unavailable") == 1


def test_old_challenges_expire_and_new_challenge_survives_replay(scoped):
    ensure(scoped)
    with scoped.begin() as conn:
        assert conn.execute(text("SELECT expires_at <= CURRENT_TIMESTAMP FROM password_resets WHERE id = 1")).scalar_one()
        conn.execute(text("INSERT INTO password_resets (id, user_id, token, expires_at, created_at) "
                          "VALUES (2, 1, 'new-token', now() + interval '1 hour', now())"))
        conn.execute(text("UPDATE password_resets SET failed_attempts=2 WHERE id=2"))
        issued = conn.execute(text("SELECT expires_at, failed_attempts, max_attempts FROM password_resets WHERE id = 2")).one()
    ensure(scoped)
    with scoped.connect() as conn:
        assert conn.execute(text("SELECT expires_at, failed_attempts, max_attempts FROM password_resets WHERE id = 2")).one() == issued
        assert conn.execute(text("SELECT expires_at > CURRENT_TIMESTAMP FROM password_resets WHERE id = 2")).scalar_one()


def test_provider_flags_default_on_and_replay_preserves_disablement(scoped):
    ensure(scoped)
    with scoped.begin() as conn:
        assert conn.execute(text("SELECT bool_and(crew_requests_enabled AND agency_transfers_enabled) FROM aggregator_profiles")).scalar_one()
        conn.execute(text("UPDATE aggregator_profiles SET crew_requests_enabled = false WHERE id = 1"))
        conn.execute(text("UPDATE aggregator_profiles SET agency_transfers_enabled = false WHERE id = 2"))
    ensure(scoped)
    with scoped.connect() as conn:
        rows = conn.execute(text("SELECT id, crew_requests_enabled, agency_transfers_enabled FROM aggregator_profiles ORDER BY id")).all()
        assert [tuple(r) for r in rows] == [(1, False, True), (2, True, False)]


def test_same_passport_with_differing_nationality_is_distinct_pending_identity(scoped):
    with scoped.begin() as conn:
        conn.execute(text("INSERT INTO crew_assignments (vessel_call_id, passport_number, nationality) VALUES (7, 'AB 123', 'India')"))
        with pytest.raises(IntegrityError):
            with conn.begin_nested():
                conn.execute(text("INSERT INTO crew_assignments (vessel_call_id, passport_number, nationality) VALUES (7, 'ab123', 'Philippines')"))
    ensure(scoped)
    ensure(scoped)
    with scoped.begin() as conn:
        conn.execute(text("INSERT INTO crew_assignments (vessel_call_id, passport_number, nationality) VALUES (7, 'ab123', 'Philippines')"))
        with pytest.raises(IntegrityError):
            with conn.begin_nested():
                conn.execute(text("INSERT INTO crew_assignments (vessel_call_id, passport_number, nationality) VALUES (7, 'AB123', ' india ')"))
        assert conn.execute(text("SELECT count(*) FROM crew_assignments WHERE vessel_call_id = 7")).scalar_one() == 2
