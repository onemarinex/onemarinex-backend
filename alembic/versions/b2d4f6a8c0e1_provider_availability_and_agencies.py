"""Independent provider availability flags and authorised agency mapping (PD-08/PD-09, M08-15).

The mapping starts EMPTY on purpose. Authorisation for new agency transfers is
granted only by an explicit Central Super Admin selection; past transfers
(including cancelled or cross-port ones) never imply it. Existing transfers
are untouched and stay readable/actionable by the agency that owns them.
Both availability flags default to on, so crew ride requests keep working.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import text

revision = "b2d4f6a8c0e1"
down_revision = "a1c3e5f7b9d2"
branch_labels = None
depends_on = None


def upgrade():
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("aggregator_profiles")}
    if "crew_requests_enabled" not in columns:
        op.add_column("aggregator_profiles", sa.Column("crew_requests_enabled", sa.Boolean(), nullable=False, server_default=sa.true()))
    if "agency_transfers_enabled" not in columns:
        op.add_column("aggregator_profiles", sa.Column("agency_transfers_enabled", sa.Boolean(), nullable=False, server_default=sa.true()))
    if sa.inspect(op.get_bind()).has_table("aggregator_authorized_agencies"):
        return
    op.create_table(
        "aggregator_authorized_agencies",
        sa.Column("aggregator_profile_id", sa.Integer(), sa.ForeignKey("aggregator_profiles.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("agent_profile_id", sa.Integer(), sa.ForeignKey("agent_profiles.id", ondelete="CASCADE"), primary_key=True),
    )


def downgrade():
    # Dropping these would silently lift every availability and agency restriction.
    if op.get_bind().execute(text("SELECT 1 FROM aggregator_profiles LIMIT 1")).first():
        raise RuntimeError(
            "Provider availability/agency restrictions exist for aggregator_profiles rows; "
            "refusing to remove them on rollback"
        )
    op.drop_table("aggregator_authorized_agencies")
    op.drop_column("aggregator_profiles", "agency_transfers_enabled")
    op.drop_column("aggregator_profiles", "crew_requests_enabled")
