"""Create the institutional welfare facility registry without touching vendors."""
from alembic import op
import sqlalchemy as sa

revision = "n0c1d2e3f4a5"
down_revision = "m9b0c1d2e3f4"
branch_labels = None
depends_on = None


def upgrade():
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    if "welfare_facility_operators" not in existing:
        op.create_table("welfare_facility_operators",
            sa.Column("id", sa.Integer, primary_key=True), sa.Column("name", sa.String(255), nullable=False),
            sa.Column("contact_details", sa.JSON), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()))
    if "welfare_facilities" not in existing:
        op.create_table("welfare_facilities",
            sa.Column("id", sa.Integer, primary_key=True), sa.Column("canonical_name", sa.String(255), nullable=False),
            sa.Column("aliases", sa.JSON), sa.Column("facility_type", sa.String(120), nullable=False),
            sa.Column("description", sa.Text), sa.Column("address", sa.Text), sa.Column("latitude", sa.Float), sa.Column("longitude", sa.Float),
            sa.Column("owner_id", sa.Integer, sa.ForeignKey("welfare_facility_operators.id")),
            sa.Column("operator_id", sa.Integer, sa.ForeignKey("welfare_facility_operators.id")),
            sa.Column("operational_state", sa.String(32), nullable=False, server_default="UNKNOWN"),
            sa.Column("publication_state", sa.String(32), nullable=False, server_default="DRAFT"),
            sa.Column("verification_state", sa.String(32), nullable=False, server_default="UNVERIFIED"),
            sa.Column("verified_by_user_id", sa.Integer, sa.ForeignKey("users.id")), sa.Column("verified_at", sa.DateTime(timezone=True)),
            sa.Column("source_reference", sa.Text), sa.Column("last_information_reviewed_at", sa.DateTime(timezone=True)),
            sa.Column("created_by_user_id", sa.Integer, sa.ForeignKey("users.id"), nullable=False),
            sa.Column("updated_by_user_id", sa.Integer, sa.ForeignKey("users.id"), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()), sa.Column("archived_at", sa.DateTime(timezone=True)),
            sa.CheckConstraint("length(trim(canonical_name)) > 0", name="ck_welfare_facility_name"),
            sa.CheckConstraint("latitude IS NULL OR latitude BETWEEN -90 AND 90", name="ck_welfare_facility_latitude"),
            sa.CheckConstraint("longitude IS NULL OR longitude BETWEEN -180 AND 180", name="ck_welfare_facility_longitude"),
            sa.CheckConstraint("(latitude IS NULL AND longitude IS NULL) OR (latitude IS NOT NULL AND longitude IS NOT NULL)", name="ck_welfare_facility_coordinate_pair"),
            sa.CheckConstraint("operational_state IN ('UNKNOWN', 'OPERATIONAL', 'TEMPORARILY_CLOSED', 'UNDER_DEVELOPMENT')", name="ck_welfare_facility_operation"),
            sa.CheckConstraint("publication_state IN ('DRAFT', 'PUBLISHED', 'SUSPENDED', 'ARCHIVED')", name="ck_welfare_facility_publication"),
            sa.CheckConstraint("verification_state IN ('UNVERIFIED', 'HEYPORTS_VERIFIED', 'SWFS_VERIFIED')", name="ck_welfare_facility_verification"),
            sa.CheckConstraint("verification_state = 'UNVERIFIED' OR (verified_by_user_id IS NOT NULL AND verified_at IS NOT NULL AND source_reference IS NOT NULL AND length(trim(source_reference)) > 0)", name="ck_welfare_facility_verified_evidence"))
    if "welfare_facility_port_links" not in existing:
        op.create_table("welfare_facility_port_links",
            sa.Column("id", sa.Integer, primary_key=True), sa.Column("facility_id", sa.Integer, sa.ForeignKey("welfare_facilities.id"), nullable=False),
            sa.Column("port_id", sa.Integer, sa.ForeignKey("ports.id"), nullable=False), sa.Column("terminal", sa.String(255), nullable=False, server_default=""),
            sa.Column("access_notes", sa.Text), sa.Column("entrance_location", sa.Text),
            sa.UniqueConstraint("facility_id", "port_id", "terminal", name="uq_welfare_facility_port_terminal"))
        op.create_index("ix_welfare_facility_port_links_facility_id", "welfare_facility_port_links", ["facility_id"])
        op.create_index("ix_welfare_facility_port_links_port_id", "welfare_facility_port_links", ["port_id"])
    if "welfare_facility_services" not in existing:
        op.create_table("welfare_facility_services",
            sa.Column("id", sa.Integer, primary_key=True), sa.Column("facility_id", sa.Integer, sa.ForeignKey("welfare_facilities.id"), nullable=False),
            sa.Column("service_type", sa.String(120), nullable=False), sa.Column("display_name", sa.String(255), nullable=False), sa.Column("description", sa.Text),
            sa.Column("operator_id", sa.Integer, sa.ForeignKey("welfare_facility_operators.id")), sa.Column("hours", sa.JSON), sa.Column("exceptions", sa.JSON),
            sa.Column("pricing_model", sa.String(16), nullable=False, server_default="UNKNOWN"), sa.Column("tariff", sa.Text),
            sa.Column("capacity", sa.Integer), sa.Column("capacity_unit", sa.String(80)), sa.Column("booking_required", sa.Boolean),
            sa.Column("eligibility", sa.Text), sa.Column("accessibility", sa.Text),
            sa.Column("operational_state", sa.String(32), nullable=False, server_default="UNKNOWN"),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.CheckConstraint("pricing_model IN ('UNKNOWN', 'FREE', 'PAID')", name="ck_welfare_service_pricing"),
            sa.CheckConstraint("capacity IS NULL OR capacity >= 0", name="ck_welfare_service_capacity"),
            sa.CheckConstraint("(capacity IS NULL AND capacity_unit IS NULL) OR (capacity IS NOT NULL AND capacity_unit IS NOT NULL AND length(trim(capacity_unit)) > 0)", name="ck_welfare_service_capacity_unit"),
            sa.CheckConstraint("operational_state IN ('UNKNOWN', 'OPERATIONAL', 'TEMPORARILY_CLOSED', 'UNDER_DEVELOPMENT')", name="ck_welfare_service_operation"))
        op.create_index("ix_welfare_facility_services_facility_id", "welfare_facility_services", ["facility_id"])
    if "welfare_facility_evidence" not in existing:
        op.create_table("welfare_facility_evidence",
            sa.Column("id", sa.Integer, primary_key=True), sa.Column("facility_id", sa.Integer, sa.ForeignKey("welfare_facilities.id"), nullable=False),
            sa.Column("kind", sa.String(32), nullable=False), sa.Column("storage_reference", sa.Text, nullable=False), sa.Column("source_reference", sa.Text),
            sa.Column("visibility", sa.String(16), nullable=False, server_default="PRIVATE"), sa.Column("review_status", sa.String(16), nullable=False, server_default="UNREVIEWED"),
            sa.Column("uploaded_by_user_id", sa.Integer, sa.ForeignKey("users.id"), nullable=False), sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.CheckConstraint("kind IN ('DOCUMENT', 'MEDIA')", name="ck_welfare_evidence_kind"),
            sa.CheckConstraint("visibility IN ('PRIVATE', 'ORGANIZATION', 'PUBLIC')", name="ck_welfare_evidence_visibility"),
            sa.CheckConstraint("review_status IN ('UNREVIEWED', 'ACCEPTED', 'REJECTED')", name="ck_welfare_evidence_review"))
        op.create_index("ix_welfare_facility_evidence_facility_id", "welfare_facility_evidence", ["facility_id"])
    if "welfare_facility_audit" not in existing:
        op.create_table("welfare_facility_audit",
            sa.Column("id", sa.Integer, primary_key=True), sa.Column("facility_id", sa.Integer, sa.ForeignKey("welfare_facilities.id")),
            sa.Column("operator_id", sa.Integer, sa.ForeignKey("welfare_facility_operators.id")),
            sa.Column("actor_id", sa.Integer, sa.ForeignKey("users.id"), nullable=False), sa.Column("action", sa.String(80), nullable=False),
            sa.Column("previous_state", sa.JSON), sa.Column("new_state", sa.JSON), sa.Column("evidence_reference", sa.Text), sa.Column("reason", sa.Text),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.CheckConstraint("(facility_id IS NOT NULL AND operator_id IS NULL) OR (facility_id IS NULL AND operator_id IS NOT NULL)", name="ck_welfare_audit_subject"))
        op.create_index("ix_welfare_facility_audit_facility_id", "welfare_facility_audit", ["facility_id"])
        op.create_index("ix_welfare_facility_audit_operator_id", "welfare_facility_audit", ["operator_id"])


def downgrade():
    # Preserve institutional records for a forward-fix rollback.
    pass
