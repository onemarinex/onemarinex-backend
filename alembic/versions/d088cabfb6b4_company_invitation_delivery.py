"""Post-commit delivery record on company invitations (F13-02).

Nullable columns with no default: existing invitations are not written; their
delivery status stays unknown (NULL).
"""
from alembic import op
import sqlalchemy as sa

revision = "d088cabfb6b4"
down_revision = "f0a1b2c3d4e5"
branch_labels = None
depends_on = None


def upgrade():
    # Idempotent: the startup guard may already have added these columns.
    existing = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("company_invitations")}
    if "delivery_status" not in existing:
        op.add_column("company_invitations", sa.Column("delivery_status", sa.String(16), nullable=True))
    if "delivery_attempts" not in existing:
        op.add_column("company_invitations", sa.Column("delivery_attempts", sa.Integer(), nullable=True))


def downgrade():
    op.drop_column("company_invitations", "delivery_attempts")
    op.drop_column("company_invitations", "delivery_status")
