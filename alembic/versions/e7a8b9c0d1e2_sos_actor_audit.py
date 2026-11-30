"""Stable actor identity on SOS timeline events and incident notes (SOS-27, F12-05).

Nullable columns with no default: existing rows are not written and keep
unknown provenance.
"""
from alembic import op
import sqlalchemy as sa

revision = "e7a8b9c0d1e2"
down_revision = "d6f7a8b9c0d1"
branch_labels = None
depends_on = None


def upgrade():
    # Idempotent: the startup guard may already have added these columns.
    inspector = sa.inspect(op.get_bind())
    events = {c["name"] for c in inspector.get_columns("crew_sos_timeline_events")}
    notes = {c["name"] for c in inspector.get_columns("incident_notes")}
    if "actor_user_id" not in events:
        op.add_column("crew_sos_timeline_events", sa.Column("actor_user_id", sa.Integer(), nullable=True))
    if "actor_role" not in events:
        op.add_column("crew_sos_timeline_events", sa.Column("actor_role", sa.String(32), nullable=True))
    if "status_version" not in events:
        op.add_column("crew_sos_timeline_events", sa.Column("status_version", sa.Integer(), nullable=True))
    if "author_user_id" not in notes:
        op.add_column("incident_notes", sa.Column("author_user_id", sa.Integer(), nullable=True))


def downgrade():
    op.drop_column("incident_notes", "author_user_id")
    op.drop_column("crew_sos_timeline_events", "status_version")
    op.drop_column("crew_sos_timeline_events", "actor_role")
    op.drop_column("crew_sos_timeline_events", "actor_user_id")
