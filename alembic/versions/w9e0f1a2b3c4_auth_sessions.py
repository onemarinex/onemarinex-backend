"""Persist revocable user and driver sessions."""
from alembic import op
import sqlalchemy as sa

revision = "w9e0f1a2b3c4"
down_revision = "v8d9e0f1a2b3"
branch_labels = None
depends_on = None


def upgrade():
    if not sa.inspect(op.get_bind()).has_table("auth_sessions"):
        op.create_table(
            "auth_sessions",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE")),
            sa.Column("driver_id", sa.Integer(), sa.ForeignKey("drivers.id", ondelete="CASCADE")),
            sa.Column("refresh_hash", sa.String(64), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("revoked_at", sa.DateTime(timezone=True)),
            sa.CheckConstraint("(user_id IS NOT NULL AND driver_id IS NULL) OR (user_id IS NULL AND driver_id IS NOT NULL)", name="ck_auth_session_one_principal"),
        )
    indexes = {index["name"] for index in sa.inspect(op.get_bind()).get_indexes("auth_sessions")}
    for column in ("user_id", "driver_id"):
        name = f"ix_auth_sessions_{column}"
        if name not in indexes:
            op.create_index(name, "auth_sessions", [column])


def downgrade():
    # Keep revoked sessions when application code is rolled back.
    pass
