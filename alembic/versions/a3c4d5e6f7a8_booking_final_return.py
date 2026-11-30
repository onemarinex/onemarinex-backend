"""Driver-confirmed final port return on cab bookings (F09-03).

Schema only: adds three nullable columns, reads and writes no existing row.
"""
from alembic import op
import sqlalchemy as sa

revision = "a3c4d5e6f7a8"
down_revision = "z2b3c4d5e6f7"
branch_labels = None
depends_on = None

def upgrade():
    # Spelled out per column so tests/test_guard_migration_parity.py can see them.
    existing = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("cab_bookings")}
    if "final_return_latitude" not in existing:
        op.add_column("cab_bookings", sa.Column("final_return_latitude", sa.Float(), nullable=True))
    if "final_return_longitude" not in existing:
        op.add_column("cab_bookings", sa.Column("final_return_longitude", sa.Float(), nullable=True))
    if "final_return_at" not in existing:
        op.add_column("cab_bookings", sa.Column("final_return_at", sa.DateTime(timezone=True), nullable=True))


def downgrade():
    # Preserve recorded return evidence when rolling back application code.
    pass
