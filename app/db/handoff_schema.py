"""PostgreSQL startup compatibility for deployments without a migration job.

Mirror the changes after c6a8e0b2d4f6 on existing tables. create_all handles
new tables. Never advance the Alembic ledger or replay unrelated revisions.
"""
from sqlalchemy import inspect, text


def ensure_pending_identity_index(connection):
    name = "uq_crew_assignments_active_pending_passport"
    index = connection.execute(text("""
        SELECT i.indisunique AND i.indisvalid AND i.indisready AS valid,
               i.indnkeyatts AS keys, pg_get_indexdef(i.indexrelid) AS definition
        FROM pg_index i
        WHERE i.indrelid='crew_assignments'::regclass
          AND i.indexrelid=to_regclass(:name)
    """), {"name": name}).first()
    if index:
        if index.valid and index.keys == 3 and "nationality" in index.definition:
            return
        # The previous two-key rule incorrectly rejects different nationalities.
        # DDL is transactional, so a failed rebuild preserves the old index.
        connection.execute(text(f"DROP INDEX {name}"))
    connection.execute(text(f"""
        CREATE UNIQUE INDEX {name} ON crew_assignments (
            vessel_call_id, upper(replace(trim(passport_number), ' ', '')),
            upper(trim(coalesce(nationality, '')))
        ) WHERE ended_at IS NULL AND crew_profile_id IS NULL
          AND passport_number IS NOT NULL AND trim(passport_number) <> ''
    """))


def ensure_handoff_schema(connection):
    if connection.dialect.name != "postgresql":
        return
    # Serialize the inspection and one-time reset expiry across starting workers.
    connection.execute(text("SELECT pg_advisory_xact_lock(hashtext('heyports.handoff_schema'))"))
    inspector = inspect(connection)
    for table, definitions in (
        ("agency_transfers", {"passenger_count": "INTEGER", "trip_direction": "VARCHAR(8)"}),
        ("aggregator_profiles", {
            "crew_requests_enabled": "BOOLEAN NOT NULL DEFAULT TRUE",
            "agency_transfers_enabled": "BOOLEAN NOT NULL DEFAULT TRUE",
        }),
        ("password_resets", {
            "failed_attempts": "INTEGER NOT NULL DEFAULT 0",
            "max_attempts": "INTEGER NOT NULL DEFAULT 5",
        }),
    ):
        present = {col["name"] for col in inspector.get_columns(table)}
        missing = definitions.keys() - present
        if not missing:
            continue
        alterations = ", ".join(
            f"ADD COLUMN IF NOT EXISTS {name} {definitions[name]}" for name in sorted(missing)
        )
        connection.execute(text(f"ALTER TABLE {table} {alterations}"))
        if table == "password_resets":
            # Pre-budget challenges have no reliable remaining attempt count.
            connection.execute(text("""
                UPDATE password_resets SET expires_at = timezone('UTC', now())
                WHERE expires_at > timezone('UTC', now())
            """))

    if not connection.execute(text("""
        SELECT EXISTS (SELECT 1 FROM pg_enum WHERE enumtypid='bookingstatus'::regtype
                       AND enumlabel='service_unavailable')
    """)).scalar_one():
        connection.execute(text("ALTER TYPE bookingstatus ADD VALUE IF NOT EXISTS 'service_unavailable'"))
    if not next(col["nullable"] for col in inspector.get_columns("vessel_crew")
                if col["name"] == "vessel_id"):
        connection.execute(text("ALTER TABLE vessel_crew ALTER COLUMN vessel_id DROP NOT NULL"))
    ensure_pending_identity_index(connection)
