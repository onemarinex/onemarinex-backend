"""Record shore-pass reminder delivery outcome separately from dedup (F11-05).

Same DDL as ensure_shore_pass_reminder_outcome() in app/main.py. Additive:
existing rows take status 'UNKNOWN' from the column default (they recorded an
attempt, never an outcome) and are never resent. No UPDATE is issued.
"""
from alembic import op
import sqlalchemy as sa

revision = "z2b3c4d5e6f7"
down_revision = "y1a2b3c4d5e6"
branch_labels = None
depends_on = None


def upgrade():
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("shore_pass_reminders")}
    statements = {
        "status": "ALTER TABLE shore_pass_reminders ADD COLUMN status VARCHAR(16) NOT NULL DEFAULT 'UNKNOWN'",
        "attempt_count": "ALTER TABLE shore_pass_reminders ADD COLUMN attempt_count INTEGER NOT NULL DEFAULT 0",
        "attempt_id": "ALTER TABLE shore_pass_reminders ADD COLUMN attempt_id VARCHAR(36)",
        "outcome_code": "ALTER TABLE shore_pass_reminders ADD COLUMN outcome_code VARCHAR(64)",
        "provider_reference": "ALTER TABLE shore_pass_reminders ADD COLUMN provider_reference VARCHAR(255)",
        "claimed_at": "ALTER TABLE shore_pass_reminders ADD COLUMN claimed_at TIMESTAMPTZ",
        "finished_at": "ALTER TABLE shore_pass_reminders ADD COLUMN finished_at TIMESTAMPTZ",
    }
    for name, sql in statements.items():
        if name not in columns:
            op.execute(sql)


def downgrade():
    # Keep delivery evidence when application code is rolled back.
    pass
