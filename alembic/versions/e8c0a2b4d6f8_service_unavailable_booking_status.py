"""Retain a distinct terminal state for withdrawn original provider offers.

Revision ID: e8c0a2b4d6f8
Revises: d7b9f1a3c5e7
"""
from alembic import op
import sqlalchemy as sa

revision = "e8c0a2b4d6f8"
down_revision = "d7b9f1a3c5e7"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            op.execute("ALTER TYPE bookingstatus ADD VALUE IF NOT EXISTS 'service_unavailable'")


def downgrade():
    # Preserve terminal history. An older binary cannot read this new state.
    count = op.get_bind().execute(sa.text(
        "SELECT count(*) FROM cab_bookings WHERE CAST(status AS VARCHAR) = 'service_unavailable'"
    )).scalar()
    if count:
        raise RuntimeError("Retained service-unavailable bookings require the current application. Restore the pre-upgrade backup to roll back.")
    # PostgreSQL enum labels remain reserved when unused, avoiding a table rewrite.
