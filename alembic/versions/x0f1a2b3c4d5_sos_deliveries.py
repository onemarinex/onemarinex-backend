"""Add durable per-recipient SOS delivery records."""
from alembic import op
import sqlalchemy as sa

revision = "x0f1a2b3c4d5"
down_revision = "w9e0f1a2b3c4"
branch_labels = None
depends_on = None


def upgrade():
    if not sa.inspect(op.get_bind()).has_table("sos_deliveries"):
        op.create_table(
            "sos_deliveries",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("sos_id", sa.Integer(), sa.ForeignKey("crew_sos_requests.id", ondelete="CASCADE"), nullable=False),
            sa.Column("channel", sa.String(16), nullable=False),
            sa.Column("recipient_key", sa.String(100), nullable=False),
            sa.Column("destination", sa.String(255), nullable=False),
            sa.Column("message_kind", sa.String(32), nullable=False),
            sa.Column("status", sa.String(16), nullable=False, server_default="PENDING"),
            sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("attempt_id", sa.String(36)),
            sa.Column("provider_reference", sa.String(255)),
            sa.Column("outcome_code", sa.String(64)),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("claimed_at", sa.DateTime(timezone=True)),
            sa.Column("finished_at", sa.DateTime(timezone=True)),
            sa.UniqueConstraint("sos_id", "channel", "recipient_key", name="uq_sos_delivery_recipient"),
            sa.CheckConstraint("channel IN ('EMAIL', 'WHATSAPP')", name="ck_sos_delivery_channel"),
            sa.CheckConstraint("status IN ('PENDING', 'SENDING', 'ACCEPTED', 'NOT_SENT', 'UNKNOWN')", name="ck_sos_delivery_status"),
            sa.CheckConstraint("attempt_count >= 0", name="ck_sos_delivery_attempt_count"),
        )
    indexes = {index["name"] for index in sa.inspect(op.get_bind()).get_indexes("sos_deliveries")}
    if "ix_sos_deliveries_status_id" not in indexes:
        op.create_index("ix_sos_deliveries_status_id", "sos_deliveries", ["status", "id"])


def downgrade():
    # Keep delivery evidence when application code is rolled back.
    pass
