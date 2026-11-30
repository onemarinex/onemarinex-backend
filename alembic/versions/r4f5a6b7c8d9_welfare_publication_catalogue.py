"""Weighted survey catalogue and erasable provenance; no automatic activation."""
from alembic import op
import sqlalchemy as sa

revision = "r4f5a6b7c8d9"
down_revision = "q3f4a5b6c7d8"
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    tables = set(inspector.get_table_names())
    if "welfare_published_responses" in tables and "user_id" in {c["name"] for c in inspector.get_columns("welfare_published_responses")}:
        raise RuntimeError("Unreleased per-person publication fixture must be recreated; never retain it in production.")
    if "welfare_published_responses" in tables and "port_timezone" not in {c["name"] for c in inspector.get_columns("welfare_published_responses")}:
        raise RuntimeError("Unreleased universal-month fixture must be recreated; never relabel existing cohorts.")
    if "welfare_publication_opt_out" not in {c["name"] for c in inspector.get_columns("users")}:
        op.add_column("users", sa.Column("welfare_publication_opt_out", sa.Boolean(), nullable=True))  # no row written; NULL = not opted out
    if "welfare_publication_policy" not in tables:
        op.create_table("welfare_publication_policy",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("activated_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("first_month", sa.DateTime(timezone=True), nullable=False),
            sa.Column("policy_version", sa.Integer(), nullable=False),
            sa.Column("minimum_respondents", sa.Integer(), nullable=False),
            sa.CheckConstraint("id = 1", name="ck_welfare_publication_singleton"))
    if "welfare_publication_months" not in tables:
        op.create_table("welfare_publication_months",
            sa.Column("month", sa.DateTime(timezone=True), primary_key=True),
            sa.Column("published_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()))
    if "welfare_publication_cohorts" not in tables:
        op.create_table("welfare_publication_cohorts",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("weight", sa.Integer(), nullable=False),
            sa.CheckConstraint("weight > 0", name="ck_welfare_cohort_weight"))
    if "welfare_published_responses" not in tables:
        op.create_table("welfare_published_responses",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("cohort_id", sa.Integer(), sa.ForeignKey("welfare_publication_cohorts.id"), nullable=False),
            sa.Column("month", sa.DateTime(timezone=True), nullable=False),
            sa.Column("vessel_id", sa.Integer()), sa.Column("port_id", sa.Integer()),
            sa.Column("port_timezone", sa.String(64), nullable=False),
            sa.Column("period_start", sa.DateTime(timezone=True), nullable=False),
            sa.Column("period_end", sa.DateTime(timezone=True), nullable=False),
            sa.Column("sequence", sa.Integer(), nullable=False),
            sa.Column("answers", sa.JSON(), nullable=False),
            sa.Column("message", sa.String(255), nullable=False))
        for column in ("cohort_id", "month", "vessel_id", "port_id"):
            op.create_index("ix_welfare_published_responses_" + column, "welfare_published_responses", [column])
        op.create_index("ix_welfare_published_responses_cell", "welfare_published_responses", ["month", "port_id", "vessel_id"])
    if "welfare_publication_members" not in tables:
        op.create_table("welfare_publication_members",
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("cohort_id", sa.Integer(), sa.ForeignKey("welfare_publication_cohorts.id"), nullable=False))
        op.create_index("ix_welfare_publication_members_cohort_id", "welfare_publication_members", ["cohort_id"])
    if "welfare_publication_sources" not in tables:
        op.create_table("welfare_publication_sources",
            sa.Column("source_id", sa.Integer(), primary_key=True, autoincrement=False),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False))
        op.create_index("ix_welfare_publication_sources_user_id", "welfare_publication_sources", ["user_id"])
    if "welfare_publication_embargoes" not in tables:
        op.create_table("welfare_publication_embargoes",
            sa.Column("cohort_id", sa.Integer(), sa.ForeignKey("welfare_publication_cohorts.id"), primary_key=True))
    if op.get_bind().dialect.name == "postgresql":
        op.execute("""CREATE OR REPLACE FUNCTION reject_welfare_publication_mutation()
            RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
            RAISE EXCEPTION 'Frozen survey publications cannot be changed'; END $$""")
        for table in ("welfare_publication_policy", "welfare_publication_months", "welfare_publication_cohorts",
                      "welfare_published_responses", "welfare_publication_embargoes"):
            op.execute(f"DROP TRIGGER IF EXISTS immutable_welfare_publication ON {table}")
            op.execute(f"CREATE TRIGGER immutable_welfare_publication BEFORE UPDATE OR DELETE ON {table} FOR EACH ROW EXECUTE FUNCTION reject_welfare_publication_mutation()")


def downgrade():
    # Keep aggregate disclosure history and user opt-outs; never enable legacy survey sinks.
    pass
