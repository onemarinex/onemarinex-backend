"""PostgreSQL revision c3e5a7b9d1f2, also required on create_all + stamp."""
from sqlalchemy import inspect, text


_COLUMNS = {
    "pdf_bytes": "BYTEA",
    "pdf_sha256": "VARCHAR(64)",
    "pdf_render_options": "JSON",
    "pdf_retained_at": "TIMESTAMPTZ",
}

_BODY = """BEGIN
  IF TG_OP = 'DELETE' THEN RAISE EXCEPTION 'Retained operational report artifacts are immutable'; END IF;
  IF NEW.payload::jsonb IS DISTINCT FROM OLD.payload::jsonb
     OR NEW.payload_sha256 IS DISTINCT FROM OLD.payload_sha256
     OR NEW.report_kind IS DISTINCT FROM OLD.report_kind
     OR NEW.source_id IS DISTINCT FROM OLD.source_id
     OR NEW.source_reference IS DISTINCT FROM OLD.source_reference
     OR NEW.created_at IS DISTINCT FROM OLD.created_at
     OR (OLD.pdf_bytes IS NOT NULL AND (NEW.pdf_bytes IS DISTINCT FROM OLD.pdf_bytes
         OR NEW.pdf_sha256 IS DISTINCT FROM OLD.pdf_sha256
         OR NEW.pdf_render_options::jsonb IS DISTINCT FROM OLD.pdf_render_options::jsonb
         OR NEW.pdf_retained_at IS DISTINCT FROM OLD.pdf_retained_at)) THEN
    RAISE EXCEPTION 'Retained operational report artifacts are immutable';
  END IF;
  RETURN NEW;
END """


def ensure_report_artifact_schema(connection):
    if connection.dialect.name != "postgresql":
        return
    present = {c["name"] for c in inspect(connection).get_columns("report_snapshots")}
    for name, definition in _COLUMNS.items():
        if name not in present:
            connection.execute(text(
                f"ALTER TABLE report_snapshots ADD COLUMN IF NOT EXISTS {name} {definition}"
            ))

    # Avoid taking a table lock on every boot. Check the actual function and
    # event mask (row + before + delete + update), including disabled triggers.
    ready = connection.execute(text("""
        SELECT EXISTS (
          SELECT 1 FROM pg_trigger t JOIN pg_proc p ON p.oid = t.tgfoid
          WHERE t.tgrelid = 'report_snapshots'::regclass
            AND t.tgname = 'immutable_operational_report_artifact'
            AND t.tgenabled IN ('O', 'A') AND t.tgtype = 27 AND t.tgqual IS NULL
            AND t.tgattr = ''::int2vector
            AND p.pronamespace = current_schema()::regnamespace
            AND p.proname = 'preserve_operational_report_artifact' AND p.prosrc = :body
        )
    """), {"body": _BODY}).scalar_one()
    if ready:
        return
    connection.execute(text(f"""
        CREATE OR REPLACE FUNCTION preserve_operational_report_artifact() RETURNS trigger
        LANGUAGE plpgsql AS $${_BODY}$$
    """))
    connection.execute(text("""
        DROP TRIGGER IF EXISTS immutable_operational_report_artifact ON report_snapshots
    """))
    connection.execute(text("""
        CREATE TRIGGER immutable_operational_report_artifact BEFORE UPDATE OR DELETE
        ON report_snapshots FOR EACH ROW EXECUTE FUNCTION preserve_operational_report_artifact()
    """))
