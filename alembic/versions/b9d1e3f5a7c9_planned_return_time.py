"""Store a coordinated transfer's planned return in the port's local clock."""
from alembic import op
from app.db.planned_return_schema import ensure_planned_return

revision = "b9d1e3f5a7c9"
down_revision = "a8c0e2f4b6d9"
branch_labels = depends_on = None


def upgrade():
    ensure_planned_return(op.get_bind())


def downgrade():
    # This nullable column may predate Alembic. Older builds ignore it.
    # Keep both the column and any crew-entered values on application rollback.
    pass
