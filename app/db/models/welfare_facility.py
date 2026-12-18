"""Institutional welfare facilities, independent of commercial vendors."""
from sqlalchemy import Boolean, CheckConstraint, Column, DateTime, Float, ForeignKey, Integer, JSON, String, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB

from app.db.base import Base


class WelfareFacilityOperator(Base):
    __tablename__ = "welfare_facility_operators"
    id = Column(Integer, primary_key=True)
    name = Column(String(255), nullable=False)
    contact_details = Column(JSON, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class WelfareFacility(Base):
    __tablename__ = "welfare_facilities"
    id = Column(Integer, primary_key=True)
    canonical_name = Column(String(255), nullable=False)
    aliases = Column(JSON, nullable=True)
    public_image_urls = Column(JSON().with_variant(JSONB(), "postgresql"), nullable=False,
                               default=list, server_default="[]")
    facility_type = Column(String(120), nullable=False)
    description = Column(Text, nullable=True)
    address = Column(Text, nullable=True)
    latitude = Column(Float, nullable=True)
    longitude = Column(Float, nullable=True)
    owner_id = Column(Integer, ForeignKey("welfare_facility_operators.id"), nullable=True)
    operator_id = Column(Integer, ForeignKey("welfare_facility_operators.id"), nullable=True)
    operational_state = Column(String(32), nullable=False, server_default="UNKNOWN")
    publication_state = Column(String(32), nullable=False, server_default="DRAFT")
    verification_state = Column(String(32), nullable=False, server_default="UNVERIFIED")
    verified_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    verified_at = Column(DateTime(timezone=True), nullable=True)
    source_reference = Column(Text, nullable=True)
    last_information_reviewed_at = Column(DateTime(timezone=True), nullable=True)
    created_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    updated_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
    archived_at = Column(DateTime(timezone=True), nullable=True)
    __table_args__ = (
        CheckConstraint("jsonb_typeof(public_image_urls) = 'array'",
                        name="ck_welfare_facilities_public_image_urls_array").ddl_if(dialect="postgresql"),
        CheckConstraint("length(trim(canonical_name)) > 0", name="ck_welfare_facility_name"),
        CheckConstraint("latitude IS NULL OR latitude BETWEEN -90 AND 90", name="ck_welfare_facility_latitude"),
        CheckConstraint("longitude IS NULL OR longitude BETWEEN -180 AND 180", name="ck_welfare_facility_longitude"),
        CheckConstraint("(latitude IS NULL AND longitude IS NULL) OR (latitude IS NOT NULL AND longitude IS NOT NULL)", name="ck_welfare_facility_coordinate_pair"),
        CheckConstraint("operational_state IN ('UNKNOWN', 'OPERATIONAL', 'TEMPORARILY_CLOSED', 'UNDER_DEVELOPMENT')", name="ck_welfare_facility_operation"),
        CheckConstraint("publication_state IN ('DRAFT', 'PUBLISHED', 'SUSPENDED', 'ARCHIVED')", name="ck_welfare_facility_publication"),
        CheckConstraint("verification_state IN ('UNVERIFIED', 'HEYPORTS_VERIFIED', 'SWFS_VERIFIED')", name="ck_welfare_facility_verification"),
        CheckConstraint("verification_state = 'UNVERIFIED' OR (verified_by_user_id IS NOT NULL AND verified_at IS NOT NULL AND source_reference IS NOT NULL AND length(trim(source_reference)) > 0)", name="ck_welfare_facility_verified_evidence"),
    )


class WelfareFacilityPortLink(Base):
    __tablename__ = "welfare_facility_port_links"
    id = Column(Integer, primary_key=True)
    facility_id = Column(Integer, ForeignKey("welfare_facilities.id"), nullable=False, index=True)
    port_id = Column(Integer, ForeignKey("ports.id"), nullable=False, index=True)
    terminal = Column(String(255), nullable=False, server_default="")
    access_notes = Column(Text, nullable=True)
    entrance_location = Column(Text, nullable=True)
    __table_args__ = (UniqueConstraint("facility_id", "port_id", "terminal", name="uq_welfare_facility_port_terminal"),)


class WelfareFacilityService(Base):
    __tablename__ = "welfare_facility_services"
    id = Column(Integer, primary_key=True)
    facility_id = Column(Integer, ForeignKey("welfare_facilities.id"), nullable=False, index=True)
    service_type = Column(String(120), nullable=False)
    display_name = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    operator_id = Column(Integer, ForeignKey("welfare_facility_operators.id"), nullable=True)
    hours = Column(JSON, nullable=True)
    exceptions = Column(JSON, nullable=True)
    pricing_model = Column(String(16), nullable=False, server_default="UNKNOWN")
    tariff = Column(Text, nullable=True)
    capacity = Column(Integer, nullable=True)
    capacity_unit = Column(String(80), nullable=True)
    booking_required = Column(Boolean, nullable=True)
    eligibility = Column(Text, nullable=True)
    accessibility = Column(Text, nullable=True)
    operational_state = Column(String(32), nullable=False, server_default="UNKNOWN")
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
    __table_args__ = (
        CheckConstraint("pricing_model IN ('UNKNOWN', 'FREE', 'PAID')", name="ck_welfare_service_pricing"),
        CheckConstraint("capacity IS NULL OR capacity >= 0", name="ck_welfare_service_capacity"),
        CheckConstraint("(capacity IS NULL AND capacity_unit IS NULL) OR (capacity IS NOT NULL AND capacity_unit IS NOT NULL AND length(trim(capacity_unit)) > 0)", name="ck_welfare_service_capacity_unit"),
        CheckConstraint("operational_state IN ('UNKNOWN', 'OPERATIONAL', 'TEMPORARILY_CLOSED', 'UNDER_DEVELOPMENT')", name="ck_welfare_service_operation"),
    )


class WelfareFacilityEvidence(Base):
    __tablename__ = "welfare_facility_evidence"
    id = Column(Integer, primary_key=True)
    facility_id = Column(Integer, ForeignKey("welfare_facilities.id"), nullable=False, index=True)
    kind = Column(String(32), nullable=False)
    storage_reference = Column(Text, nullable=False)
    source_reference = Column(Text, nullable=True)
    visibility = Column(String(16), nullable=False, server_default="PRIVATE")
    review_status = Column(String(16), nullable=False, server_default="UNREVIEWED")
    uploaded_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    __table_args__ = (
        CheckConstraint("kind IN ('DOCUMENT', 'MEDIA')", name="ck_welfare_evidence_kind"),
        CheckConstraint("visibility IN ('PRIVATE', 'ORGANIZATION', 'PUBLIC')", name="ck_welfare_evidence_visibility"),
        CheckConstraint("review_status IN ('UNREVIEWED', 'ACCEPTED', 'REJECTED')", name="ck_welfare_evidence_review"),
    )


class WelfareFacilityAudit(Base):
    __tablename__ = "welfare_facility_audit"
    id = Column(Integer, primary_key=True)
    facility_id = Column(Integer, ForeignKey("welfare_facilities.id"), nullable=True, index=True)
    operator_id = Column(Integer, ForeignKey("welfare_facility_operators.id"), nullable=True, index=True)
    actor_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    action = Column(String(80), nullable=False)
    previous_state = Column(JSON, nullable=True)
    new_state = Column(JSON, nullable=True)
    evidence_reference = Column(Text, nullable=True)
    reason = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    __table_args__ = (CheckConstraint("(facility_id IS NOT NULL AND operator_id IS NULL) OR (facility_id IS NULL AND operator_id IS NOT NULL)", name="ck_welfare_audit_subject"),)
