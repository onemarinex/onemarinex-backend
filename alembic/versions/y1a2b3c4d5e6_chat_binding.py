"""Record the start of the current assignment identity binding."""
from alembic import op
import sqlalchemy as sa

revision = "y1a2b3c4d5e6"
down_revision = "x0f1a2b3c4d5"
branch_labels = None
depends_on = None


def upgrade():
    columns = sa.inspect(op.get_bind()).get_columns("crew_assignments")
    if not any(column["name"] == "chat_binding_at" for column in columns):
        op.add_column("crew_assignments", sa.Column(
            "chat_binding_at", sa.DateTime(timezone=True), nullable=True,
        ))  # Option B: no default, existing rows are not stamped


def downgrade():
    # Preserve access evidence when rolling back application code.
    pass
