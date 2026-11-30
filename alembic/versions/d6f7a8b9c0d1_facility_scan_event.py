"""Identify retries of the same facility scan. Existing visits retain a null key."""
from alembic import op
import sqlalchemy as sa

revision = "d6f7a8b9c0d1"
down_revision = "c5e6f7a8b9c0"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("facility_scans", sa.Column("event_key", sa.String(64), nullable=True))
    op.create_index("uq_facility_scan_event", "facility_scans", ["user_id", "event_key"], unique=True)


def downgrade():
    op.drop_index("uq_facility_scan_event", table_name="facility_scans")
    op.drop_column("facility_scans", "event_key")
