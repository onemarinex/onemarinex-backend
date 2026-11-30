"""CHECK the shore-pass reminder status vocabulary (F11-05). NOT VALID: no existing row is scanned or changed."""
from alembic import op
import sqlalchemy as sa

revision = "bc718dabd963"
down_revision = "d6f7a8b9c0d1"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    # Idempotent: the startup guard may already have added the constraint.
    if op.get_bind().execute(sa.text(
        "SELECT 1 FROM pg_constraint WHERE conname = 'ck_shore_pass_reminder_status'"
    )).first():
        return
    op.execute(
        "ALTER TABLE shore_pass_reminders ADD CONSTRAINT ck_shore_pass_reminder_status "
        "CHECK (status IN ('PENDING','SENDING','ACCEPTED','NOT_SENT','UNKNOWN')) NOT VALID"
    )


def downgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.execute("ALTER TABLE shore_pass_reminders DROP CONSTRAINT IF EXISTS ck_shore_pass_reminder_status")
