"""Add welfare onboarding to existing organization foundations."""
from alembic import op
import sqlalchemy as sa

revision = "q3f4a5b6c7d8"
down_revision = "p2e3f4a5b6c7"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing = set(inspector.get_table_names())
    columns = {column["name"]: column for column in inspector.get_columns("welfare_organizations")}
    if "normalized_name" not in columns or columns["normalized_name"]["nullable"]:
        rows = bind.execute(sa.text("SELECT id, legal_name FROM welfare_organizations")).all()
        names = set()
        normalized = []
        for organization_id, legal_name in rows:
            name = " ".join(legal_name.split()).upper()
            if name in names:
                raise RuntimeError("Duplicate welfare organization names must be resolved before upgrading.")
            names.add(name)
            normalized.append((organization_id, name))
        if "normalized_name" not in columns:
            op.add_column("welfare_organizations", sa.Column("normalized_name", sa.String(255)))
        for organization_id, name in normalized:
            bind.execute(sa.text("UPDATE welfare_organizations SET normalized_name = :name WHERE id = :id"),
                         {"name": name, "id": organization_id})
        with op.batch_alter_table("welfare_organizations") as batch:
            batch.alter_column("normalized_name", existing_type=sa.String(255), nullable=False)
            batch.create_unique_constraint("uq_welfare_organizations_normalized_name", ["normalized_name"])

    if "welfare_onboarding_drafts" not in existing:
        op.create_table("welfare_onboarding_drafts",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("payload", sa.JSON(), nullable=False),
            sa.Column("status", sa.String(32), nullable=False, server_default="DRAFT"),
            sa.Column("rejection_reason", sa.String(1000)),
            sa.Column("organization_id", sa.Integer(), sa.ForeignKey("welfare_organizations.id"), unique=True),
            sa.Column("created_by_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.CheckConstraint("status IN ('DRAFT', 'REJECTED', 'COMPLETED')", name="ck_welfare_draft_status"))
    if "welfare_onboarding_audit" not in existing:
        op.create_table("welfare_onboarding_audit",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("draft_id", sa.Integer(), sa.ForeignKey("welfare_onboarding_drafts.id"), nullable=False),
            sa.Column("actor_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("action", sa.String(32), nullable=False),
            sa.Column("details", sa.String(1000)),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()))
        op.create_index("ix_welfare_onboarding_audit_draft_id", "welfare_onboarding_audit", ["draft_id"])


    if "welfare_invitations" not in existing:
        op.create_table("welfare_invitations",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("organization_id", sa.Integer(), sa.ForeignKey("welfare_organizations.id"), nullable=False),
            sa.Column("email", sa.String(255), nullable=False),
            sa.Column("role", sa.String(32), nullable=False, server_default="ADMIN"),
            sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
            sa.Column("invited_by_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("accepted_at", sa.DateTime(timezone=True)),
            sa.Column("revoked_at", sa.DateTime(timezone=True)),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.CheckConstraint("role IN ('ADMIN', 'ANALYST', 'VIEWER')", name="ck_welfare_invitation_role"))
        op.create_index("ix_welfare_invitations_organization_id", "welfare_invitations", ["organization_id"])



def downgrade():
    # Preserve organization and invitation history.
    pass
