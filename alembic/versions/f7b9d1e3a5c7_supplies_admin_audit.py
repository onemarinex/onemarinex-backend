"""Durable audit of Supplies administration (S12). Additive DDL only."""
from alembic import op

from app.services.supplies_audit import downgrade_supplies_audit, ensure_supplies_audit

revision = "f7b9d1e3a5c7"
down_revision = "e5a7c9d1f3b5"
branch_labels = depends_on = None


def upgrade():
    ensure_supplies_audit(op.get_bind())


def downgrade():
    # Refuses while any audit record exists.
    downgrade_supplies_audit(op.get_bind())
