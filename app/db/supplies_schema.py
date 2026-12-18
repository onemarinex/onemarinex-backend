"""Frozen PostgreSQL DDL for d4f6b8c0e2a4, shared by the initial baseline and startup.

Keep later schema changes in new revisions. Never import current route handlers,
Excel parsers, or live order business logic into this historical definition.
"""
from sqlalchemy import inspect, text
from sqlalchemy.dialects.postgresql import JSONB

_IMAGE_CHECK = "ck_welfare_facilities_public_image_urls_array"

_DDL = {
    "supplies_products": """CREATE TABLE IF NOT EXISTS supplies_products (
        port_id integer NOT NULL REFERENCES ports(id), sku varchar(64) NOT NULL,
        category varchar(100) NOT NULL, name varchar(200) NOT NULL, pack_size varchar(80) NOT NULL,
        base_price_inr numeric(10,2) NOT NULL CHECK (base_price_inr > 0),
        image_url varchar(2048) NOT NULL, in_stock boolean NOT NULL,
        visibility varchar(16) NOT NULL CHECK (visibility IN ('Active','Hidden','Discontinued')),
        PRIMARY KEY(port_id, sku))""",
    "supplies_settings": """CREATE TABLE IF NOT EXISTS supplies_settings (
        port_id integer PRIMARY KEY REFERENCES ports(id), config jsonb NOT NULL)""",
    "supplies_requests": """CREATE TABLE IF NOT EXISTS supplies_requests (
            id text PRIMARY KEY, port_id integer NOT NULL REFERENCES ports(id),
            user_id integer NOT NULL REFERENCES users(id),
            details jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now()
        )""",
    "supplies_orders": """CREATE TABLE IF NOT EXISTS supplies_orders (
            id text PRIMARY KEY, port_id integer NOT NULL REFERENCES ports(id),
            user_id integer NOT NULL REFERENCES users(id),
            request_id text UNIQUE REFERENCES supplies_requests(id),
            snapshot jsonb NOT NULL, pricing jsonb NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            paid boolean NOT NULL DEFAULT false, delivered boolean NOT NULL DEFAULT false,
            otp_nonce text NOT NULL, otp_verifier text NOT NULL,
            otp_failed_attempts integer NOT NULL DEFAULT 0,
            otp_last_attempt_at timestamptz, otp_locked_until timestamptz
        )""",
    "supplies_open_delivery_code": """CREATE UNIQUE INDEX IF NOT EXISTS supplies_open_delivery_code
        ON supplies_orders(otp_verifier) WHERE NOT delivered""",
    "supplies_orders_by_port": """CREATE INDEX IF NOT EXISTS supplies_orders_by_port
        ON supplies_orders(port_id, user_id, created_at)""",
    "supplies_requests_by_port": """CREATE INDEX IF NOT EXISTS supplies_requests_by_port
        ON supplies_requests(port_id, user_id, created_at)""",
    "supplies_order_events": """CREATE TABLE IF NOT EXISTS supplies_order_events (
            id bigserial PRIMARY KEY, actor_id integer NOT NULL REFERENCES users(id),
            order_id text REFERENCES supplies_orders(id), request_id text REFERENCES supplies_requests(id),
            event text NOT NULL, created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            CHECK (order_id IS NOT NULL OR request_id IS NOT NULL)
        )""",
}


def ensure_public_images(connection):
    """No evidence URLs are ever copied into this public display field."""
    inspector = inspect(connection)
    column = next((c for c in inspector.get_columns("welfare_facilities")
                   if c["name"] == "public_image_urls"), None)
    if column is None:
        connection.execute(text("""ALTER TABLE welfare_facilities
            ADD COLUMN IF NOT EXISTS public_image_urls JSONB NOT NULL DEFAULT '[]'::jsonb"""))
    elif not isinstance(column["type"], JSONB) or column["nullable"]:
        raise RuntimeError("Unexpected welfare_facilities.public_image_urls type or nullability")
    elif column["default"] != "'[]'::jsonb":
        raise RuntimeError("Unexpected public_image_urls default")
    check = connection.scalar(text("""
        SELECT pg_get_expr(conbin, conrelid) FROM pg_constraint
         WHERE conrelid='welfare_facilities'::regclass AND conname=:name AND convalidated
    """), {"name": _IMAGE_CHECK})
    if check is None:
        connection.execute(text(f"""ALTER TABLE welfare_facilities ADD CONSTRAINT {_IMAGE_CHECK}
            CHECK (jsonb_typeof(public_image_urls) = 'array')"""))
    elif check != "(jsonb_typeof(public_image_urls) = 'array'::text)":
        raise RuntimeError("Unexpected public image array check")


def ensure_supplies_schema(connection):
    """Install additive objects without changing any settings or revision stamp."""
    if connection.dialect.name != "postgresql":
        return
    connection.execute(text("SELECT pg_advisory_xact_lock(hashtext('heyports.supplies_schema'))"))
    # Skip CREATE INDEX entirely when present to avoid write-blocking locks on every boot.
    existing = set(connection.scalars(text("""
        SELECT relname FROM pg_class WHERE relnamespace=current_schema()::regnamespace
            AND relname=ANY(:names)
    """), {"names": list(_DDL)}))
    for name, statement in _DDL.items():
        if name not in existing:
            connection.execute(text(statement))
    ensure_public_images(connection)
