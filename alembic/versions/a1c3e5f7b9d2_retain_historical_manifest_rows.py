"""Retain detached manifest rows so historical assignment links survive returns."""
from alembic import op
from sqlalchemy import text
revision = "a1c3e5f7b9d2"
down_revision = "f9d1b3c5e7a9"
branch_labels = None
depends_on = None


def upgrade():
    op.alter_column("vessel_crew", "vessel_id", nullable=True)


def downgrade():
    if op.get_bind().execute(text("SELECT 1 FROM vessel_crew WHERE vessel_id IS NULL LIMIT 1")).first():
        raise RuntimeError("Detached historical manifests exist; preserve them before rollback")
    op.alter_column("vessel_crew", "vessel_id", nullable=False)
