"""Port crew publication flag and per-call timezone snapshot (PM-04/PM-06, TZ-07).

Both columns are nullable with no default, so existing rows are not rewritten:
NULL crew_visible means publication is undecided, NULL port_timezone means the
call predates the snapshot.
"""
from alembic import op
import sqlalchemy as sa

revision = "e7a8b9c0d1f2"
down_revision = "d6f7a8b9c0d1"
branch_labels = None
depends_on = None


def upgrade():
    # Idempotent: the startup guard may already have added these columns.
    inspector = sa.inspect(op.get_bind())
    if "crew_visible" not in {c["name"] for c in inspector.get_columns("ports")}:
        op.add_column("ports", sa.Column("crew_visible", sa.Boolean(), nullable=True))
    if "port_timezone" not in {c["name"] for c in inspector.get_columns("vessel_calls")}:
        op.add_column("vessel_calls", sa.Column("port_timezone", sa.String(64), nullable=True))


def downgrade():
    op.drop_column("vessel_calls", "port_timezone")
    op.drop_column("ports", "crew_visible")
