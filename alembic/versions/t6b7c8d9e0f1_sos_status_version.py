"""Add an optimistic version to SOS status transitions."""
from alembic import op
import sqlalchemy as sa

revision = "t6b7c8d9e0f1"
down_revision = "s5a6b7c8d9e0"
branch_labels = None
depends_on = None


def upgrade():
    columns = {column["name"] for column in sa.inspect(op.get_bind()).get_columns("crew_sos_requests")}
    if "status_version" not in columns:
        op.add_column("crew_sos_requests", sa.Column(
            "status_version", sa.Integer(), nullable=True  # no row written; NULL reads as version 1
        ))


def downgrade():
    # Retain status history and versions during application rollback.
    pass
