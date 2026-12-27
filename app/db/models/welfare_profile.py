"""Organization-owned profile and immutable branding activity."""
from sqlalchemy import Column, DateTime, ForeignKey, Integer, JSON, LargeBinary, String, func
from app.db.base import Base


class WelfareProfile(Base):
    __tablename__ = "welfare_profiles"
    organization_id = Column(Integer, ForeignKey("welfare_organizations.id"), primary_key=True)
    display_name = Column(String(255), nullable=True)
    address = Column(String(2000), nullable=True)
    website = Column(String(2000), nullable=True)
    contact_name = Column(String(255), nullable=True)
    contact_email = Column(String(255), nullable=True)
    contact_phone = Column(String(80), nullable=True)
    logo_png = Column(LargeBinary, nullable=True)
    updated_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


# Written by HeyPorts with its internal reason, so not part of the organization's own activity.
SUPERADMIN_CHANGES = ("ACCESS_CHANGED", "ORGANIZATION_UPDATED")


# One row per report built from the live workspace; also its report history.
REPORT_GENERATED = "REPORT_GENERATED"


class WelfareProfileAudit(Base):
    __tablename__ = "welfare_profile_audit"
    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, ForeignKey("welfare_organizations.id"), nullable=False, index=True)
    actor_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    action = Column(String(32), nullable=False)
    previous = Column(JSON, nullable=False)
    current = Column(JSON, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
