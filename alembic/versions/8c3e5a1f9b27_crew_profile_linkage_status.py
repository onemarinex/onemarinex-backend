"""Recoverable post-signup linkage state on crew profiles (F05-09, M05-10).

Nullable with no default: existing profiles are not written and read as NULL
(no tracked linkage state).
"""
from alembic import op
import sqlalchemy as sa

revision = "8c3e5a1f9b27"
down_revision = "f0a1b2c3d4e5"
branch_labels = None
depends_on = None


def upgrade():
    # Idempotent: the startup guard may already have added the column.
    if "linkage_status" not in {c["name"] for c in sa.inspect(op.get_bind()).get_columns("crew_profiles")}:
        op.add_column("crew_profiles", sa.Column("linkage_status", sa.String(16), nullable=True))


def downgrade():
    op.drop_column("crew_profiles", "linkage_status")
