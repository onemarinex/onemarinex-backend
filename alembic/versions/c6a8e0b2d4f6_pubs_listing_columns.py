"""pubs.pub_type, category and best_for (nullable; the model already declared them)

Revision ID: c6a8e0b2d4f6
Revises: b3e5d7f9a1c2
Create Date: 2026-11-30
"""
import sqlalchemy as sa
from alembic import op

revision = "c6a8e0b2d4f6"
down_revision = "b3e5d7f9a1c2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    present = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("pubs")}
    if "pub_type" not in present:
        op.add_column("pubs", sa.Column("pub_type", sa.String(), nullable=True))
    if "category" not in present:
        op.add_column("pubs", sa.Column("category", sa.String(), nullable=True))
    if "best_for" not in present:
        op.add_column("pubs", sa.Column("best_for", sa.String(), nullable=True))


def downgrade() -> None:
    pass  # keep listing data on rollback
