"""Port Supplies catalog, settings, order audit and public welfare images."""
from alembic import op
from sqlalchemy import inspect, text

from app.db.supplies_schema import ensure_supplies_schema

revision = "d4f6b8c0e2a4"
down_revision = "c3e5a7b9d1f2"
branch_labels = None
depends_on = None

# Dependents first. A prior local installation may already have real records.
_TABLES = {
    "supplies_order_events": "id actor_id order_id request_id event created_at",
    "supplies_orders": (
        "id port_id user_id request_id snapshot pricing created_at paid delivered otp_nonce "
        "otp_verifier otp_failed_attempts otp_last_attempt_at otp_locked_until"
    ),
    "supplies_requests": "id port_id user_id details created_at",
    "supplies_products": "port_id sku category name pack_size base_price_inr image_url in_stock visibility",
    "supplies_settings": "port_id config",
}


def upgrade():
    conn = op.get_bind()
    if conn.dialect.name != "postgresql":
        raise RuntimeError("Supplies requires PostgreSQL")
    ensure_supplies_schema(conn)
    # Do not silently adopt an incompatible table left over from an earlier
    # experiment or mistake a same-named index for the open-code guard.
    schema = inspect(conn)
    expected = {"supplies_products": ["port_id", "sku"], "supplies_settings": ["port_id"]}
    for table, columns in _TABLES.items():
        missing = set(columns.split()) - {col["name"] for col in schema.get_columns(table)}
        if missing:
            raise RuntimeError(f"Missing columns on {table}: {sorted(missing)}")
        if schema.get_pk_constraint(table)["constrained_columns"] != expected.get(table, ["id"]):
            raise RuntimeError(f"Unexpected primary key on {table}")
    if not any(i["column_names"] == ["request_id"] for i in schema.get_unique_constraints("supplies_orders")):
        raise RuntimeError("Expected one order per accepted request")
    if not conn.scalar(text("""
        SELECT indisvalid AND indisready AND indisunique AND indnkeyatts=1
            AND pg_get_indexdef(indexrelid, 1, TRUE)='otp_verifier'
            AND pg_get_expr(indpred, indrelid)='(NOT delivered)'
        FROM pg_index WHERE indrelid='supplies_orders'::regclass
            AND indexrelid='supplies_open_delivery_code'::regclass
    """)):
        raise RuntimeError("Expected unique open delivery codes")


def downgrade():
    conn = op.get_bind()
    # Block new writes between the emptiness check and DROP. Never use CASCADE.
    conn.execute(text("LOCK TABLE welfare_facilities, " + ", ".join(_TABLES) + " IN ACCESS EXCLUSIVE MODE"))
    for table in _TABLES:
        if conn.scalar(text(f"SELECT EXISTS (SELECT 1 FROM {table})")):
            raise RuntimeError(f"Retained data in {table}. Roll back the app and keep this schema.")
    if conn.scalar(text("""SELECT EXISTS (SELECT 1 FROM welfare_facilities
                           WHERE public_image_urls IS DISTINCT FROM '[]'::jsonb)""")):
        raise RuntimeError("Retained public images. Roll back the app and keep this schema.")
    for table in _TABLES:
        op.drop_table(table)
    op.drop_column("welfare_facilities", "public_image_urls")
