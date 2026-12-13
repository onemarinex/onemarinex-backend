"""Count-only Other passengers on agency transport (Stage 2 A2, Crew Transfer tab).

Additive and nullable: existing crew transfers keep passenger_count NULL and are
counted from assignment_ids as before.

Revision ID: f3a5c7e9b1d2
Revises: e8c0a2b4d6f8
"""
from alembic import op
import sqlalchemy as sa

revision = "f3a5c7e9b1d2"
down_revision = "e8c0a2b4d6f8"
branch_labels = None
depends_on = None


def upgrade():
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("agency_transfers")}
    if "passenger_count" not in columns:
        op.add_column("agency_transfers", sa.Column("passenger_count", sa.Integer(), nullable=True))


def downgrade():
    # An older binary would serve count-only transfers as zero-passenger crew transport.
    count = op.get_bind().execute(sa.text(
        "SELECT count(*) FROM agency_transfers WHERE passenger_count IS NOT NULL"
    )).scalar()
    if count:
        raise RuntimeError("Retained Other-passenger transfers require the current application. Restore the pre-upgrade backup to roll back.")
    op.drop_column("agency_transfers", "passenger_count")
