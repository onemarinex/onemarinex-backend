"""Add isolated welfare QR, visit and review records; no release gate change."""
from alembic import op
import sqlalchemy as sa

revision = "o1d2e3f4a5b6"
down_revision = "n0c1d2e3f4a5"
branch_labels = None
depends_on = None


def upgrade():
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    if "welfare_facility_qr" not in existing:
        op.create_table("welfare_facility_qr",
            sa.Column("id", sa.Integer, primary_key=True), sa.Column("facility_id", sa.Integer, sa.ForeignKey("welfare_facilities.id"), nullable=False),
            sa.Column("token_hash", sa.String(64), nullable=False, unique=True), sa.Column("created_by_user_id", sa.Integer, sa.ForeignKey("users.id"), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()), sa.Column("revoked_at", sa.DateTime(timezone=True)))
        op.create_index("ix_welfare_facility_qr_facility_id", "welfare_facility_qr", ["facility_id"])
        op.create_index("uq_welfare_qr_active_facility", "welfare_facility_qr", ["facility_id"], unique=True,
                        postgresql_where=sa.text("revoked_at IS NULL"), sqlite_where=sa.text("revoked_at IS NULL"))
    if "welfare_facility_visits" not in existing:
        op.create_table("welfare_facility_visits",
            sa.Column("id", sa.Integer, primary_key=True), sa.Column("facility_id", sa.Integer, sa.ForeignKey("welfare_facilities.id"), nullable=False),
            sa.Column("crew_profile_id", sa.Integer, sa.ForeignKey("crew_profiles.id"), nullable=False),
            sa.Column("vessel_call_id", sa.Integer, sa.ForeignKey("vessel_calls.id")), sa.Column("assignment_id", sa.Integer, sa.ForeignKey("crew_assignments.id")),
            sa.Column("checkin_request_key", sa.String(36), nullable=False),
            sa.Column("checkin_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()), sa.Column("checkout_at", sa.DateTime(timezone=True)),
            sa.Column("status", sa.String(16), nullable=False, server_default="OPEN"),
            sa.UniqueConstraint("crew_profile_id", "checkin_request_key", name="uq_welfare_visit_checkin_request"),
            sa.CheckConstraint("status IN ('OPEN', 'COMPLETED')", name="ck_welfare_visit_status"),
            sa.CheckConstraint("(status = 'OPEN' AND checkout_at IS NULL) OR (status = 'COMPLETED' AND checkout_at IS NOT NULL AND checkout_at >= checkin_at)", name="ck_welfare_visit_interval"))
        for column in ("facility_id", "crew_profile_id", "vessel_call_id"):
            op.create_index(f"ix_welfare_facility_visits_{column}", "welfare_facility_visits", [column])
        op.create_index("uq_welfare_visit_open_crew", "welfare_facility_visits", ["crew_profile_id"], unique=True,
                        postgresql_where=sa.text("status = 'OPEN'"), sqlite_where=sa.text("status = 'OPEN'"))
    if "welfare_facility_visit_reviews" not in existing:
        op.create_table("welfare_facility_visit_reviews", sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("visit_id", sa.Integer, sa.ForeignKey("welfare_facility_visits.id"), nullable=False, unique=True),
            sa.Column("rating", sa.Integer, nullable=False), sa.Column("comment", sa.Text),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.CheckConstraint("rating BETWEEN 1 AND 5", name="ck_welfare_visit_review_rating"))
    if "welfare_facility_visit_throttle" not in existing:
        op.create_table("welfare_facility_visit_throttle", sa.Column("crew_profile_id", sa.Integer, sa.ForeignKey("crew_profiles.id"), primary_key=True),
            sa.Column("window_start", sa.DateTime(timezone=True), nullable=False), sa.Column("attempts", sa.Integer, nullable=False, server_default="0"))


def downgrade():
    # Preserve visit and review records for a forward fix.
    pass
