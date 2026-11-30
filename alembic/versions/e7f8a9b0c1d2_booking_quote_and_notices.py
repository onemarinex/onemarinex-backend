"""Frozen booking quote, final fare and durable booking notices (F07-01, F10-04, F07-07).

Additive only: two nullable columns and one new table. No existing row is read or rewritten;
bookings created before this have no snapshot and get no computed final fare.
"""
from alembic import op
import sqlalchemy as sa

revision = "e7f8a9b0c1d2"
down_revision = "d6f7a8b9c0d1"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = {c["name"] for c in inspector.get_columns("cab_bookings")}
    if "quote_snapshot" not in existing:
        op.add_column("cab_bookings", sa.Column("quote_snapshot", sa.JSON(), nullable=True))
    if "final_fare" not in existing:
        op.add_column("cab_bookings", sa.Column("final_fare", sa.Numeric(10, 2), nullable=True))
    if "booking_notices" not in inspector.get_table_names():
        op.create_table(
            "booking_notices",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("booking_id", sa.Integer(), sa.ForeignKey("cab_bookings.id", ondelete="CASCADE"), nullable=False),
            sa.Column("event", sa.String(64), nullable=False),
            sa.Column("recipient_kind", sa.String(16), nullable=False),
            sa.Column("recipient_id", sa.Integer(), nullable=False),
            sa.Column("template", sa.String(64), nullable=False),
            sa.Column("params", sa.JSON(), nullable=False),
            sa.Column("status", sa.String(16), nullable=False),
            sa.Column("attempts", sa.Integer(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
            sa.UniqueConstraint("booking_id", "event", "recipient_kind", "recipient_id", name="uq_booking_notice_recipient"),
        )
        op.create_index("ix_booking_notices_id", "booking_notices", ["id"])
        op.create_index("ix_booking_notices_booking_id", "booking_notices", ["booking_id"])
        op.create_index("ix_booking_notices_status", "booking_notices", ["status"])


def downgrade():
    # Keep quotes, final fares and delivery evidence when rolling back code.
    pass
