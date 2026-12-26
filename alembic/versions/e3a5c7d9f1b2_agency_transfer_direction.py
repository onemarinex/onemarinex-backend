"""Trip direction of an agency crew transfer, for its immigration checkpoints.

Additive and nullable: existing transfers keep NULL, which screens show for correction.

Revision ID: e3a5c7d9f1b2
Revises: d2f4b6c8e0a1
"""
from alembic import op
import sqlalchemy as sa

revision = "e3a5c7d9f1b2"
down_revision = "d2f4b6c8e0a1"
branch_labels = None
depends_on = None


def upgrade():
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("agency_transfers")}
    if "trip_direction" not in columns:
        op.add_column("agency_transfers", sa.Column("trip_direction", sa.String(8), nullable=True))


def downgrade():
    op.drop_column("agency_transfers", "trip_direction")
