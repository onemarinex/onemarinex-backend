"""Let password_resets hold driver setup/reset codes (F09-04)."""
from alembic import op
import sqlalchemy as sa

revision = "c5e6f7a8b9c0"
down_revision = "b4d5e6f7a8b9"
branch_labels = None
depends_on = None


def upgrade():
    # Additive nullable column only; existing rows are not touched.
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("password_resets")}
    if "driver_id" not in columns:
        op.add_column(
            "password_resets",
            sa.Column("driver_id", sa.Integer(), sa.ForeignKey("drivers.id", ondelete="CASCADE"), nullable=True),
        )
        op.create_index("ix_password_resets_driver_id", "password_resets", ["driver_id"])


def downgrade():
    op.drop_index("ix_password_resets_driver_id", table_name="password_resets")
    op.drop_column("password_resets", "driver_id")
