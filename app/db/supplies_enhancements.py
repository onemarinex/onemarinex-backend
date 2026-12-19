"""Additive storage for gallery images, minimum quantities and durable submission receipts."""
from sqlalchemy import inspect, text


def ensure_supplies_enhancements(connection):
    if connection.dialect.name != "postgresql":
        return
    existing = {col["name"]: col for col in inspect(connection).get_columns("supplies_products")}
    gallery = existing.get("secondary_images")
    if gallery is None:
        connection.execute(text("""
            ALTER TABLE supplies_products ADD COLUMN IF NOT EXISTS
                secondary_images jsonb NOT NULL DEFAULT '[]'::jsonb
                CHECK (jsonb_typeof(secondary_images) = 'array')
        """))
    elif (str(gallery["type"]) != "JSONB" or gallery["nullable"]
          or gallery["default"] != "'[]'::jsonb"):
        raise RuntimeError("Unexpected supplies_products.secondary_images schema")
    minimum = existing.get("min_qty")
    if minimum is None:
        connection.execute(text("""
            ALTER TABLE supplies_products ADD COLUMN IF NOT EXISTS
                min_qty integer NOT NULL DEFAULT 1 CHECK (min_qty > 0)
        """))
    elif str(minimum["type"]) != "INTEGER" or minimum["nullable"] or minimum["default"] != "1":
        raise RuntimeError("Unexpected supplies_products.min_qty schema")
    connection.execute(text("""
        CREATE TABLE IF NOT EXISTS supplies_media (
            id text PRIMARY KEY, private boolean NOT NULL,
            content bytea NOT NULL, thumbnail bytea NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now()
        )
    """))
    connection.execute(text("""
        CREATE TABLE IF NOT EXISTS supplies_receipts (
            user_id integer NOT NULL REFERENCES users(id), operation text NOT NULL,
            fingerprint text NOT NULL, result jsonb NOT NULL,
            PRIMARY KEY (user_id, operation)
        )
    """))

    inspector = inspect(connection)
    for name, expected, primary in (
        ("supplies_media", dict(id="text", private="boolean", content="bytea", thumbnail="bytea",
                                created_at="timestamp with time zone"), ["id"]),
        ("supplies_receipts", dict(user_id="integer", operation="text", fingerprint="text",
                                   result="jsonb"), ["user_id", "operation"]),
    ):
        columns = {c["name"]: c["type"].compile(dialect=connection.dialect).lower()
                   for c in inspector.get_columns(name) if not c["nullable"]}
        if (columns != expected or inspector.get_pk_constraint(name)["constrained_columns"] != primary):
            raise RuntimeError(f"Unexpected {name} schema")


def downgrade_supplies_enhancements(connection):
    connection.execute(text("LOCK TABLE supplies_products, supplies_media, supplies_receipts IN ACCESS EXCLUSIVE MODE"))
    if connection.scalar(text("""
        SELECT EXISTS (SELECT FROM supplies_products WHERE secondary_images <> '[]'::jsonb OR min_qty <> 1)
            OR EXISTS (SELECT FROM supplies_media) OR EXISTS (SELECT FROM supplies_receipts)
    """)):
        raise RuntimeError("Retain the schema while gallery, minimum quantity or receipt data exists.")
    connection.execute(text("ALTER TABLE supplies_products DROP COLUMN secondary_images, DROP COLUMN min_qty"))
    connection.execute(text("DROP TABLE supplies_media, supplies_receipts"))
