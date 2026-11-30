"""Keep confirmed port call events separate from estimates and historical inference."""
from alembic import op
import sqlalchemy as sa

revision = "b4d5e6f7a8b9"
down_revision = "a3c4d5e6f7a8"
branch_labels = None
depends_on = None


def upgrade():
    if not sa.inspect(op.get_bind()).has_table("vessel_call_actuals"):
        op.create_table(
            "vessel_call_actuals",
            sa.Column("call_id", sa.Integer(), sa.ForeignKey("vessel_calls.id", ondelete="RESTRICT"), primary_key=True),
            sa.Column("event", sa.String(3), primary_key=True),
            sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("actor_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
            sa.Column("port_timezone", sa.String(128), nullable=True),
            sa.Column("evidence_reference", sa.String(255), nullable=False),
        )


def downgrade():
    # Preserve recorded actual events through application rollback.
    pass
