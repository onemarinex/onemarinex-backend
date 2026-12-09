"""Track the guess budget on each issued reset challenge.

Revision ID: d7b9f1a3c5e7
Revises: c6a8e0b2d4f6
"""
from alembic import op
import sqlalchemy as sa

revision = "d7b9f1a3c5e7"
down_revision = "c6a8e0b2d4f6"
branch_labels = None
depends_on = None


def upgrade():
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("password_resets")}
    # Pre-budget challenges have no trustworthy remaining count. Require reissue.
    if not {"failed_attempts", "max_attempts"} <= columns:
        op.execute("UPDATE password_resets SET expires_at = CURRENT_TIMESTAMP")
    if "failed_attempts" not in columns:
        op.add_column("password_resets", sa.Column("failed_attempts", sa.Integer(), nullable=False, server_default="0"))
    if "max_attempts" not in columns:
        op.add_column("password_resets", sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="5"))


def downgrade():
    op.drop_column("password_resets", "max_attempts")
    op.drop_column("password_resets", "failed_attempts")
