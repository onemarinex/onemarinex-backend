"""Add organization profile, sanitized branding and retained audit history."""
from alembic import op
import sqlalchemy as sa

revision = "s5a6b7c8d9e0"
down_revision = "r4f5a6b7c8d9"
branch_labels = None
depends_on = None


def upgrade():
    tables = set(sa.inspect(op.get_bind()).get_table_names())
    if "welfare_profiles" not in tables:
        op.create_table("welfare_profiles",
            sa.Column("organization_id", sa.Integer(), sa.ForeignKey("welfare_organizations.id"), primary_key=True),
            sa.Column("display_name", sa.String(255)), sa.Column("address", sa.String(2000)),
            sa.Column("website", sa.String(2000)), sa.Column("contact_name", sa.String(255)),
            sa.Column("contact_email", sa.String(255)), sa.Column("contact_phone", sa.String(80)),
            sa.Column("logo_png", sa.LargeBinary()),
            sa.Column("updated_by_user_id", sa.Integer(), sa.ForeignKey("users.id")),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()))
    if "welfare_profile_audit" not in tables:
        op.create_table("welfare_profile_audit",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("organization_id", sa.Integer(), sa.ForeignKey("welfare_organizations.id"), nullable=False),
            sa.Column("actor_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("action", sa.String(32), nullable=False),
            sa.Column("previous", sa.JSON(), nullable=False), sa.Column("current", sa.JSON(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()))
    if "ix_welfare_profile_audit_organization_id" not in {index["name"] for index in sa.inspect(op.get_bind()).get_indexes("welfare_profile_audit")}:
        op.create_index("ix_welfare_profile_audit_organization_id", "welfare_profile_audit", ["organization_id"])
    if op.get_bind().dialect.name == "postgresql":
        op.execute("""CREATE OR REPLACE FUNCTION reject_welfare_profile_audit_mutation()
            RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
            RAISE EXCEPTION 'Welfare profile audit history cannot be changed'; END $$""")
        op.execute("DROP TRIGGER IF EXISTS immutable_welfare_profile_audit ON welfare_profile_audit")
        op.execute("CREATE TRIGGER immutable_welfare_profile_audit BEFORE UPDATE OR DELETE ON welfare_profile_audit FOR EACH ROW EXECUTE FUNCTION reject_welfare_profile_audit_mutation()")


def downgrade():
    # Application rollback retains organization assets and audit records.
    pass
