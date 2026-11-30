"""Preserve reported SOS location capture metadata."""
from alembic import op
import sqlalchemy as sa

revision = "v8d9e0f1a2b3"
down_revision = "u7c8d9e0f1a2"
branch_labels = None
depends_on = None


def upgrade():
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("crew_sos_requests")}
    if "location_captured_at" not in columns:
        op.add_column("crew_sos_requests", sa.Column("location_captured_at", sa.DateTime(timezone=True), nullable=True))
    if "location_accuracy_m" not in columns:
        op.add_column("crew_sos_requests", sa.Column("location_accuracy_m", sa.Float(), nullable=True))


def downgrade():
    # Preserve captured safety data when rolling back application code.
    pass
