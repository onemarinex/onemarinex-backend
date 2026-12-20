"""Preserve the optional port-local HH:MM column installed by older releases."""
from sqlalchemy import String, inspect, text


def ensure_planned_return(connection):
    inspector = inspect(connection)
    if not inspector.has_table("cab_bookings"):
        return
    existing = next((column for column in inspector.get_columns("cab_bookings")
                     if column["name"] == "planned_return_time"), None)
    if existing is None:
        # Avoid a table lock on every startup when the column already exists.
        guard = "IF NOT EXISTS " if connection.dialect.name == "postgresql" else ""
        connection.execute(text(
            f"ALTER TABLE cab_bookings ADD COLUMN {guard}planned_return_time VARCHAR(5)"
        ))
        return
    kind = existing["type"]
    if not isinstance(kind, String) or (kind.length is not None and kind.length < 5) or not existing["nullable"]:
        raise RuntimeError("Unexpected cab_bookings.planned_return_time schema")
