"""Additive fleet schema guard. Never rewrites legacy claims or operational rows."""

import re

from sqlalchemy import text

CONSTRAINT = "uq_vessel_role_claims_accepted_no_overlap"


def ensure_fleet_schema(connection):
    connection.execute(
        text(
            "ALTER TABLE vessel_role_claims ADD COLUMN IF NOT EXISTS fleet_group VARCHAR(36)"
        )
    )

    from app.db.fleet_registry_schema import ensure_fleet_registry_schema

    ensure_fleet_registry_schema(connection)
    connection.execute(
        text(
            "ALTER TABLE vessel_role_claims ADD COLUMN IF NOT EXISTS declared_vessel_name VARCHAR(255)"
        )
    )
    connection.execute(
        text(
            "ALTER TABLE vessel_role_claims ADD COLUMN IF NOT EXISTS fleet_import_id INTEGER REFERENCES company_fleet_imports(id)"
        )
    )
    connection.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_vessel_role_claims_fleet_group ON vessel_role_claims(fleet_group)"
        )
    )
    connection.execute(text("CREATE EXTENSION IF NOT EXISTS btree_gist"))
    connection.execute(
        text(
            """DO $$ BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='uq_vessel_role_claims_accepted_no_overlap'
            AND conrelid='vessel_role_claims'::regclass) THEN
        ALTER TABLE vessel_role_claims ADD CONSTRAINT uq_vessel_role_claims_accepted_no_overlap
        EXCLUDE USING gist (vessel_id WITH =, role WITH =,
            tstzrange(effective_start,effective_end,'[)') WITH &&)
        WHERE (status IN ('APPROVED','AUTO_ACCEPTED') AND revoked_at IS NULL);
        END IF; END $$"""
        )
    )


# PostgreSQL deparses the expressions it actually enforces. Checking both full
# definitions also distinguishes a half-open timestamp range from a closed one.
def _shape(definition):
    """Constraint text with casts, brackets and spaces removed.

    PostgreSQL prints the same WHERE clause with casts in different places
    after a pg_dump restore, so the raw text cannot be compared exactly.
    """
    without_casts = re.sub(r"::(?:character varying|[a-z_]+)(?:\[\])?", "", definition or "")
    return re.sub(r"[()\s]", "", without_casts)


def fleet_guards_ready(db):
    from app.db.fleet_registry_schema import IDENTITY_CONSTRAINT

    rows = db.execute(text("""
        SELECT c.conname, pg_get_constraintdef(c.oid)
        FROM pg_constraint c JOIN pg_index i ON i.indexrelid = c.conindid
        WHERE c.conrelid = to_regclass('vessel_role_claims') AND c.contype = 'x'
          AND c.convalidated AND i.indisvalid AND i.indisready
          AND c.conname IN (:vessel, :identity)
    """), {"vessel": CONSTRAINT, "identity": IDENTITY_CONSTRAINT})
    definitions = dict(rows.all())
    for name, key in ((CONSTRAINT, "vessel_id"), (IDENTITY_CONSTRAINT, "fleet_identity_key")):
        expected = (
            f"EXCLUDE USING gist ({key} WITH =, role WITH =, "
            "tstzrange(effective_start, effective_end, '[)'::text) WITH &&) "
            "WHERE ((((status)::text = ANY ((ARRAY['APPROVED'::character varying, "
            "'AUTO_ACCEPTED'::character varying])::text[])) AND (revoked_at IS NULL)))"
        )
        if _shape(definitions.get(name)) != _shape(expected):
            return False
    return bool(db.execute(text("""
        SELECT 1 FROM pg_trigger t JOIN pg_class r ON r.oid = t.tgrelid
          JOIN pg_proc p ON p.oid = t.tgfoid
        WHERE t.tgrelid = to_regclass('vessel_role_claims')
          AND t.tgname = 'company_fleet_identity_guard'
          AND t.tgenabled IN ('O', 'A') AND NOT t.tgisinternal
          AND t.tgtype = 23 AND t.tgqual IS NULL AND t.tgnargs = 0
          AND t.tgattr = ''::int2vector
          AND p.pronamespace = r.relnamespace AND p.proname = 'guard_company_fleet_identity'
    """)).scalar())


def require_fleet_constraint(db):
    if not fleet_guards_ready(db):
        from fastapi import HTTPException

        raise HTTPException(
            503,
            "Fleet acceptance is unavailable until its database guard is installed.",
        )
