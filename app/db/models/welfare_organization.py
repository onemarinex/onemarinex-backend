"""Welfare organization identity and explicitly approved aggregate scope."""
from sqlalchemy import Boolean, CheckConstraint, Column, DateTime, ForeignKey, Integer, JSON, String, UniqueConstraint, func

from app.db.base import Base


class WelfareOrganization(Base):
    __tablename__ = "welfare_organizations"
    id = Column(Integer, primary_key=True)
    legal_name = Column(String(255), nullable=False)
    normalized_name = Column(String(255), nullable=False, unique=True)
    status = Column(String(32), nullable=False, default="DRAFT", server_default="DRAFT")
    verified_at = Column(DateTime(timezone=True), nullable=True)
    verified_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    __table_args__ = (
        CheckConstraint("status IN ('DRAFT', 'ACTIVE', 'SUSPENDED', 'REJECTED')", name="ck_welfare_organization_status"),
        CheckConstraint("status != 'ACTIVE' OR (verified_at IS NOT NULL AND verified_by_user_id IS NOT NULL)", name="ck_welfare_active_verified"),
    )


class WelfareMembership(Base):
    __tablename__ = "welfare_memberships"
    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, ForeignKey("welfare_organizations.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    role = Column(String(32), nullable=False, default="VIEWER", server_default="VIEWER")
    enabled = Column(Boolean, nullable=False, default=False, server_default="false")
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    __table_args__ = (
        UniqueConstraint("organization_id", "user_id", name="uq_welfare_membership_user"),
        CheckConstraint("role IN ('ADMIN', 'ANALYST', 'VIEWER')", name="ck_welfare_membership_role"),
    )


class WelfareScope(Base):
    __tablename__ = "welfare_scopes"
    organization_id = Column(Integer, ForeignKey("welfare_organizations.id"), primary_key=True)
    countries = Column(JSON, nullable=False, default=list)
    modules = Column(JSON, nullable=False, default=list)
    data_categories = Column(JSON, nullable=False, default=list)
    aggregate_levels = Column(JSON, nullable=False, default=list)
    export_allowed = Column(Boolean, nullable=False, default=False, server_default="false")
    effective_from = Column(DateTime(timezone=True), nullable=False)
    effective_until = Column(DateTime(timezone=True), nullable=True)
    __table_args__ = (CheckConstraint("effective_until IS NULL OR effective_until > effective_from", name="ck_welfare_scope_interval"),)


class WelfareScopePort(Base):
    __tablename__ = "welfare_scope_ports"
    organization_id = Column(Integer, ForeignKey("welfare_scopes.organization_id"), primary_key=True)
    port_id = Column(Integer, ForeignKey("ports.id"), primary_key=True)


class WelfareOnboardingDraft(Base):
    __tablename__ = "welfare_onboarding_drafts"
    id = Column(Integer, primary_key=True)
    payload = Column(JSON, nullable=False)
    status = Column(String(32), nullable=False, default="DRAFT", server_default="DRAFT")
    rejection_reason = Column(String(1000), nullable=True)
    organization_id = Column(Integer, ForeignKey("welfare_organizations.id"), nullable=True, unique=True)
    created_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
    __table_args__ = (CheckConstraint("status IN ('DRAFT', 'REJECTED', 'COMPLETED')", name="ck_welfare_draft_status"),)


class WelfareOnboardingAudit(Base):
    __tablename__ = "welfare_onboarding_audit"
    id = Column(Integer, primary_key=True)
    draft_id = Column(Integer, ForeignKey("welfare_onboarding_drafts.id"), nullable=False, index=True)
    actor_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    action = Column(String(32), nullable=False)
    details = Column(String(1000), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class WelfareInvitation(Base):
    __tablename__ = "welfare_invitations"
    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, ForeignKey("welfare_organizations.id"), nullable=False, index=True)
    email = Column(String(255), nullable=False)
    role = Column(String(32), nullable=False, server_default="ADMIN")
    token_hash = Column(String(64), nullable=False, unique=True)
    invited_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    accepted_at = Column(DateTime(timezone=True), nullable=True)
    revoked_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    __table_args__ = (CheckConstraint("role IN ('ADMIN', 'ANALYST', 'VIEWER')", name="ck_welfare_invitation_role"),)


class WelfareOrganizationAudit(Base):
    __tablename__ = "welfare_organization_audit"
    id = Column(Integer, primary_key=True)
    organization_id = Column(Integer, ForeignKey("welfare_organizations.id"), nullable=False, index=True)
    actor_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    target_membership_id = Column(Integer, ForeignKey("welfare_memberships.id"), nullable=False)
    action = Column(String(32), nullable=False)
    previous = Column(JSON, nullable=False)
    current = Column(JSON, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
