"""Create the organization-owned team activity audit."""
from alembic import op
import sqlalchemy as sa

revision = "p2e3f4a5b6c7"
down_revision = "o1d2e3f4a5b6"
branch_labels = None
depends_on = None


def upgrade():
    if "welfare_organization_audit" not in sa.inspect(op.get_bind()).get_table_names():
        op.create_table("welfare_organization_audit",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("organization_id", sa.Integer, sa.ForeignKey("welfare_organizations.id"), nullable=False),
            sa.Column("actor_id", sa.Integer, sa.ForeignKey("users.id"), nullable=False),
            sa.Column("target_membership_id", sa.Integer, sa.ForeignKey("welfare_memberships.id"), nullable=False),
            sa.Column("action", sa.String(32), nullable=False),
            sa.Column("previous", sa.JSON, nullable=False),
            sa.Column("current", sa.JSON, nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()))
        op.create_index("ix_welfare_organization_audit_organization_id", "welfare_organization_audit", ["organization_id"])


def downgrade():
    # Preserve organization activity history during application rollback.
    pass
