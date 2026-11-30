"""D05 call agency correction audit table and PD-05 pricing_rules.price_per_extra_hour

New table plus one nullable column with no default; no existing row is touched.

Revision ID: b3e5d7f9a1c2
Revises: a9d4c7e2b1f6
Create Date: 2026-11-30
"""
import sqlalchemy as sa
from alembic import op

revision = "b3e5d7f9a1c2"
down_revision = "a9d4c7e2b1f6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "price_per_extra_hour" not in {c["name"] for c in inspector.get_columns("pricing_rules")}:
        op.add_column("pricing_rules", sa.Column("price_per_extra_hour", sa.Float(), nullable=True))
    if inspector.has_table("vessel_call_agency_corrections"):
        return  # built at startup by create_all
    op.create_table(
        "vessel_call_agency_corrections",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("vessel_call_id", sa.Integer(), sa.ForeignKey("vessel_calls.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("from_agency_id", sa.Integer(), nullable=True),
        sa.Column("to_agency_id", sa.Integer(), nullable=False),
        sa.Column("from_port_id", sa.Integer(), nullable=True),
        sa.Column("to_port_id", sa.Integer(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("actor_user_id", sa.Integer(), nullable=False),
        sa.Column("previous", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_vessel_call_agency_corrections_id", "vessel_call_agency_corrections", ["id"])
    op.create_index("ix_vessel_call_agency_corrections_vessel_call_id", "vessel_call_agency_corrections", ["vessel_call_id"])


def downgrade() -> None:
    op.drop_table("vessel_call_agency_corrections")
    op.drop_column("pricing_rules", "price_per_extra_hour")
