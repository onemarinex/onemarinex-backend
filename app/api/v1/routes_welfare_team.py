"""Organization-owned team administration, serialized on the organization row."""
from datetime import datetime, timedelta, timezone
import hashlib
import secrets
from urllib.parse import quote
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, EmailStr
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.api.v1.routes_auth import get_current_user
from app.api.v1.routes_welfare_onboarding import _aware
from app.core.config import settings
from app.services import email as mail
from app.db.models.user import User
from app.db.models.welfare_organization import WelfareInvitation, WelfareMembership, WelfareOnboardingAudit, WelfareOnboardingDraft, WelfareOrganization, WelfareOrganizationAudit, WelfareScope
from app.db.session import get_db

router = APIRouter()


class MemberChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["ADMIN", "ANALYST", "VIEWER"]
    enabled: bool


def current_admin(db: Session, organization_id: int, user_id: int):
    # All team and onboarding mutations lock the organization first; this serializes the last-admin check.
    organization = db.query(WelfareOrganization).filter_by(id=organization_id).populate_existing().with_for_update().first()
    if not organization or organization.status != "ACTIVE":
        raise HTTPException(404, "Welfare organization is unavailable.")
    now = datetime.now(timezone.utc)
    scope = (db.query(WelfareScope).filter(WelfareScope.organization_id == organization_id,
        WelfareScope.effective_from <= now,
        (WelfareScope.effective_until.is_(None) | (WelfareScope.effective_until > now))).populate_existing().first())
    member = db.query(WelfareMembership).filter_by(organization_id=organization_id, user_id=user_id).populate_existing().first()
    if not scope or not member or not member.enabled or member.role != "ADMIN":
        raise HTTPException(404, "Welfare organization is unavailable.")
    return organization


@router.get("/members")
def list_members(organization_id: int, response: Response, offset: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=100),
                 db: Session = Depends(get_db), actor: User = Depends(get_current_user)):
    current_admin(db, organization_id, actor.id)
    query = (db.query(WelfareMembership, User).join(User, User.id == WelfareMembership.user_id)
        .filter(WelfareMembership.organization_id == organization_id))
    total = query.count()
    rows = query.order_by(WelfareMembership.id).offset(offset).limit(limit).all()
    response.headers["Cache-Control"] = "private, no-store"
    return {"items": [{"id": member.id, "name": user.name, "email": user.email,
                       "role": member.role, "enabled": member.enabled} for member, user in rows],
            "total": total, "offset": offset, "limit": limit}


@router.put("/members/{membership_id}")
def update_member(organization_id: int, membership_id: int, body: MemberChange, response: Response,
                  db: Session = Depends(get_db), actor: User = Depends(get_current_user)):
    current_admin(db, organization_id, actor.id)
    target = (db.query(WelfareMembership).filter_by(id=membership_id, organization_id=organization_id)
              .populate_existing().with_for_update().first())
    if not target:
        raise HTTPException(404, "Member not found.")
    previous = {"role": target.role, "enabled": target.enabled}
    current = {"role": body.role, "enabled": body.enabled}
    if target.enabled and target.role == "ADMIN" and (not body.enabled or body.role != "ADMIN"):
        count = db.query(WelfareMembership.id).filter_by(organization_id=organization_id, role="ADMIN", enabled=True).count()
        if count <= 1:
            raise HTTPException(409, "The last active administrator cannot be disabled or demoted.")
    if previous != current:
        target.role, target.enabled = body.role, body.enabled
        db.add(WelfareOrganizationAudit(organization_id=organization_id, actor_id=actor.id,
            target_membership_id=target.id, action="MEMBERSHIP_UPDATED", previous=previous, current=current))
        db.commit()
    response.headers["Cache-Control"] = "private, no-store"
    return {"id": target.id, "role": target.role, "enabled": target.enabled}


@router.get("/activity")
def list_activity(organization_id: int, response: Response, offset: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=100),
                  db: Session = Depends(get_db), actor: User = Depends(get_current_user)):
    current_admin(db, organization_id, actor.id)
    query = db.query(WelfareOrganizationAudit).filter_by(organization_id=organization_id)
    total = query.count()
    events = query.order_by(WelfareOrganizationAudit.id.desc()).offset(offset).limit(limit).all()
    response.headers["Cache-Control"] = "private, no-store"
    return {"items": [{"id": event.id, "actor_id": event.actor_id, "target_membership_id": event.target_membership_id,
                       "action": event.action, "previous": event.previous, "current": event.current,
                       "created_at": event.created_at} for event in events], "total": total, "offset": offset, "limit": limit}


class InvitationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: EmailStr
    role: Literal["ADMIN", "ANALYST", "VIEWER"]


def invitation_status(invitation):
    if invitation.accepted_at:
        return "ACCEPTED"
    if invitation.revoked_at:
        return "REVOKED"
    return "EXPIRED" if _aware(invitation.expires_at) <= datetime.now(timezone.utc) else "PENDING"


def invitation_output(invitation):
    return {"id": invitation.id, "email": invitation.email, "role": invitation.role,
            "status": invitation_status(invitation), "expires_at": invitation.expires_at, "created_at": invitation.created_at}


def audit_invitation(db, organization_id, actor_id, action, invitation):
    draft = db.query(WelfareOnboardingDraft).filter_by(organization_id=organization_id).one_or_none()
    if not draft:
        raise HTTPException(409, "Organization onboarding record is unavailable.")
    db.add(WelfareOnboardingAudit(draft_id=draft.id, actor_id=actor_id, action=action,
        details=f"Invitation {invitation.id}: {invitation.email}, {invitation.role}"))


def send_invitation(db, organization, actor, email, role):
    if not mail.is_configured():
        raise HTTPException(503, "Email delivery is unavailable.")
    existing = (db.query(WelfareMembership.id).join(User, User.id == WelfareMembership.user_id)
                .filter(WelfareMembership.organization_id == organization.id, func.lower(User.email) == email).first())
    if existing:
        raise HTTPException(409, "This person already has a membership. Manage their access in Team members.")
    now = datetime.now(timezone.utc)
    for old in db.query(WelfareInvitation).filter_by(organization_id=organization.id, email=email, accepted_at=None, revoked_at=None):
        old.revoked_at = now
    token = secrets.token_urlsafe(32)
    invitation = WelfareInvitation(organization_id=organization.id, email=email, role=role,
        token_hash=hashlib.sha256(token.encode()).hexdigest(), invited_by_user_id=actor.id,
        expires_at=now + timedelta(hours=48))
    db.add(invitation)
    db.flush()
    audit_invitation(db, organization.id, actor.id, "TEAM_INVITATION_SENT", invitation)
    db.commit()
    link = settings.APP_PUBLIC_BASE_URL.rstrip("/") + "/welfare-invitation#" + quote(token)
    try:
        sent = mail.send_email(email, "Your HeyPorts welfare organization invitation",
            f"You have been invited to {organization.legal_name} as {role.lower()}. Open {link} within 48 hours. If unexpected, ignore this invitation.")
    except Exception:
        sent = False
    if not sent:
        db.query(WelfareOrganization).filter_by(id=organization.id).with_for_update().one()
        db.refresh(invitation)
        if not invitation.accepted_at and not invitation.revoked_at:
            invitation.revoked_at = datetime.now(timezone.utc)
        audit_invitation(db, organization.id, actor.id, "TEAM_INVITATION_FAILED", invitation)
        db.commit()
        raise HTTPException(503, "Invitation delivery failed. Please retry.")
    return invitation


@router.get("/invitations")
def list_invitations(organization_id: int, response: Response, offset: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=100),
                     db: Session = Depends(get_db), actor: User = Depends(get_current_user)):
    current_admin(db, organization_id, actor.id)
    query = db.query(WelfareInvitation).filter_by(organization_id=organization_id)
    response.headers["Cache-Control"] = "private, no-store"
    return {"items": [invitation_output(i) for i in query.order_by(WelfareInvitation.id.desc()).offset(offset).limit(limit)],
            "total": query.count(), "offset": offset, "limit": limit}


@router.post("/invitations", status_code=201)
def create_invitation(organization_id: int, body: InvitationCreate, response: Response,
                      db: Session = Depends(get_db), actor: User = Depends(get_current_user)):
    organization = current_admin(db, organization_id, actor.id)
    invitation = send_invitation(db, organization, actor, str(body.email).strip().lower(), body.role)
    response.headers["Cache-Control"] = "private, no-store"
    return invitation_output(invitation)


@router.post("/invitations/{invitation_id}/revoke")
def revoke_team_invitation(organization_id: int, invitation_id: int, response: Response,
                           db: Session = Depends(get_db), actor: User = Depends(get_current_user)):
    current_admin(db, organization_id, actor.id)
    invitation = db.query(WelfareInvitation).filter_by(id=invitation_id, organization_id=organization_id).first()
    if not invitation:
        raise HTTPException(404, "Invitation not found.")
    if invitation_status(invitation) != "PENDING":
        raise HTTPException(409, "Only pending invitations can be revoked.")
    invitation.revoked_at = datetime.now(timezone.utc)
    audit_invitation(db, organization_id, actor.id, "TEAM_INVITATION_REVOKED", invitation)
    db.commit()
    response.headers["Cache-Control"] = "private, no-store"
    return invitation_output(invitation)


@router.post("/invitations/{invitation_id}/resend", status_code=201)
def resend_team_invitation(organization_id: int, invitation_id: int, response: Response,
                           db: Session = Depends(get_db), actor: User = Depends(get_current_user)):
    organization = current_admin(db, organization_id, actor.id)
    invitation = db.query(WelfareInvitation).filter_by(id=invitation_id, organization_id=organization_id).first()
    if not invitation:
        raise HTTPException(404, "Invitation not found.")
    if invitation_status(invitation) == "ACCEPTED":
        raise HTTPException(409, "Accepted invitations cannot be resent.")
    result = send_invitation(db, organization, actor, invitation.email, invitation.role)
    response.headers["Cache-Control"] = "private, no-store"
    return invitation_output(result)


@router.get("/invitation-activity")
def invitation_activity(organization_id: int, response: Response, offset: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=100),
                        db: Session = Depends(get_db), actor: User = Depends(get_current_user)):
    current_admin(db, organization_id, actor.id)
    query = (db.query(WelfareOnboardingAudit).join(WelfareOnboardingDraft)
             .filter(WelfareOnboardingDraft.organization_id == organization_id,
                     WelfareOnboardingAudit.action.in_(["TEAM_INVITATION_SENT", "TEAM_INVITATION_REVOKED", "TEAM_INVITATION_FAILED", "INVITATION_ACCEPTED"])))
    response.headers["Cache-Control"] = "private, no-store"
    return {"items": [{"id": event.id, "actor_id": event.actor_id, "action": event.action,
                       "details": event.details, "created_at": event.created_at}
                      for event in query.order_by(WelfareOnboardingAudit.id.desc()).offset(offset).limit(limit)],
            "total": query.count(), "offset": offset, "limit": limit}
