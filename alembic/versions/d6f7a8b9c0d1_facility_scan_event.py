"""Identify retries of the same facility scan. Existing visits retain a null key."""
from alembic import op
import sqlalchemy as sa

revision = "d6f7a8b9c0d1"
down_revision = "c5e6f7a8b9c0"
branch_labels = None
depends_on = None


def upgrade():
    # Startup may have added either object while the Alembic stamp was older.
    inspector = sa.inspect(op.get_bind())
    if not any(c["name"] == "event_key" for c in inspector.get_columns("facility_scans")):
        op.add_column("facility_scans", sa.Column("event_key", sa.String(64), nullable=True))
    name = "uq_facility_scan_event"
    keys = ["user_id", "event_key"]
    index = next((i for i in inspector.get_indexes("facility_scans") if i["name"] == name), None)
    if index is None:
        op.create_index(name, "facility_scans", keys, unique=True)
    elif (not index["unique"] or index["column_names"] != keys
          or index.get("dialect_options", {}).get("postgresql_where")):
        raise RuntimeError("Expected a unique facility scan index on (user_id, event_key)")


def downgrade():
    op.drop_index("uq_facility_scan_event", table_name="facility_scans")
    op.drop_column("facility_scans", "event_key")
