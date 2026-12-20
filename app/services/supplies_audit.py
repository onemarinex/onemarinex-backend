"""Durable audit of Supplies administration: pricing, switches, catalog, copy and import.

Rows hold actor, port, time, outcome and a bounded change summary. Never pass raw
workbooks, contact numbers, delivery codes or evidence into a summary.
"""
import json

from sqlalchemy import inspect, text

SUMMARY_LIMIT = 2000
COLUMNS = dict(id="bigint", actor_id="integer", port_id="integer", action="text", outcome="text",
               summary="jsonb", created_at="timestamp with time zone")


def ensure_supplies_audit(connection):
    """Additive DDL only, shared by Alembic, first install and the startup guard."""
    if connection.dialect.name != "postgresql":
        return
    connection.execute(text("SELECT pg_advisory_xact_lock(hashtext('heyports.supplies_audit'))"))
    connection.execute(text("""
        CREATE TABLE IF NOT EXISTS supplies_admin_events (
            id bigserial PRIMARY KEY, actor_id integer NOT NULL REFERENCES users(id),
            port_id integer NOT NULL REFERENCES ports(id), action text NOT NULL, outcome text NOT NULL,
            summary jsonb NOT NULL DEFAULT '{}'::jsonb,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """))
    connection.execute(text("""CREATE INDEX IF NOT EXISTS supplies_admin_events_by_port
                               ON supplies_admin_events(port_id, created_at)"""))
    found = {c["name"]: c["type"].compile(dialect=connection.dialect).lower()
             for c in inspect(connection).get_columns("supplies_admin_events") if not c["nullable"]}
    if found != COLUMNS:
        raise RuntimeError("Unexpected supplies_admin_events schema")
    # S02: a Super Admin outcome for an order whose handover cannot use the code.
    # Nullable and new-table-only (Supplies ships in this release), so no existing rows change.
    connection.execute(text("ALTER TABLE supplies_orders ADD COLUMN IF NOT EXISTS resolution jsonb"))


def downgrade_supplies_audit(connection):
    connection.execute(text("LOCK TABLE supplies_orders, supplies_admin_events IN ACCESS EXCLUSIVE MODE"))
    if connection.scalar(text("SELECT EXISTS (SELECT FROM supplies_orders WHERE resolution IS NOT NULL)")):
        raise RuntimeError("Retain the schema while resolved Supplies orders exist.")
    connection.execute(text("ALTER TABLE supplies_orders DROP COLUMN IF EXISTS resolution"))
    if connection.scalar(text("SELECT EXISTS (SELECT FROM supplies_admin_events)")):
        raise RuntimeError("Retain the schema while Supplies audit records exist.")
    connection.execute(text("DROP TABLE supplies_admin_events"))


def clip(value, limit=80):
    return value[:limit] if isinstance(value, str) else value


def record(db, actor, port, action, outcome, summary):
    data = json.dumps(summary, default=str)
    if len(data) > SUMMARY_LIMIT:
        data = json.dumps({"truncated": True, "fields": sorted(summary)[:20]})
    db.execute(text("""INSERT INTO supplies_admin_events(actor_id,port_id,action,outcome,summary)
                       VALUES (:actor,:port,:action,:outcome,CAST(:summary AS jsonb))"""),
               dict(actor=actor, port=port, action=action, outcome=outcome, summary=data))
