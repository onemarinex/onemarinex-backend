"""Super Admin welfare organization onboarding drafts.

Drafts do not create organizations, memberships, invitations, or access.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import secrets
from urllib.parse import quote
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, EmailStr, Field, TypeAdapter
from jose import JWTError, jwt
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.v1.routes_auth import get_current_user, get_current_user_optional
from app.db.models.user import User
from app.db.models.welfare_organization import (
    WelfareInvitation, WelfareMembership, WelfareOnboardingAudit, WelfareOnboardingDraft,
    WelfareOrganization, WelfareScope, WelfareScopePort,
    WelfareOrganizationAudit,
)
from app.db.models.welfare_profile import SUPERADMIN_CHANGES, WelfareProfileAudit
from app.db.models.port import Port
from app.db.models.port_geography import PortGeography
from app.core.config import settings, database_is_local
from app.services import email as mail
from app.services.auth import NewPassword, get_password_hash
from app.db.session import get_db

router = APIRouter()
invitation_router = APIRouter()


def superadmin(actor: User = Depends(get_current_user)):
    if actor.role != "superadmin":
        raise HTTPException(403, "Super Admin access is required.")
    return actor


class ProposedScope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    countries: list[Annotated[str, Field(min_length=2, max_length=2)]] = Field(default_factory=list, max_length=250)
    port_ids: list[Annotated[int, Field(gt=0)]] = Field(default_factory=list, max_length=1000)
    modules: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(default_factory=list, max_length=100)
    data_categories: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(default_factory=list, max_length=100)
    aggregate_levels: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(default_factory=list, max_length=100)
    export_allowed: bool = False
    effective_from: Optional[datetime] = None
    effective_until: Optional[datetime] = None


class DraftIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    legal_name: str = Field(default="", max_length=255)
    organization_type: str = Field(default="", max_length=120)
    country: str = Field(default="", max_length=120)
    registration_number: str = Field(default="", max_length=120)
    contact_name: str = Field(default="", max_length=120)
    contact_email: str = Field(default="", max_length=255)
    evidence_reference: str = Field(default="", max_length=1000)
    proposed_scope: ProposedScope = Field(default_factory=ProposedScope)
    initial_admin_email: str = Field(default="", max_length=255)


class RejectionIn(BaseModel):
    reason: str = Field(min_length=1, max_length=1000)


# What each module reads: (data category, aggregate level). welfare_access checks all three together.
MODULE_NEEDS = {
    "overview": ("calls", "port"),
    "operations": ("calls", "call"),
    "facilities": ("facility_registry", "facility"),
    "utilization": ("facility_visits", "facility"),
    "participation": ("survey", "port"),
    "experience": ("survey", "port"),
}
REQUIRED_DETAILS = {
    "legal_name": "the legal name", "organization_type": "the organization type",
    "country": "the registration country", "registration_number": "the registration number",
    "contact_name": "the contact name", "contact_email": "the contact email",
    "evidence_reference": "the evidence reference", "initial_admin_email": "the initial administrator email",
}


def _valid_email(value):
    try:
        TypeAdapter(EmailStr).validate_python(value)
    except ValueError:
        return False
    return True


def detail_blockers(data):
    """Missing or invalid identity and contact details, for whichever of them ``data`` carries."""
    found = []
    for field, label in REQUIRED_DETAILS.items():
        value = getattr(data, field, None)
        if value is None:
            continue
        if not value.strip():
            found.append({"field": field, "message": f"Enter {label}."})
        elif field.endswith("email") and not _valid_email(value.strip()):
            found.append({"field": field, "message": "Enter a valid email address."})
    return found


def activation_blockers(db, data: DraftIn):
    """Everything still missing before activation, each tied to the field that fixes it."""
    return detail_blockers(data) + scope_blockers(db, data.proposed_scope)


def scope_blockers(db, scope: ProposedScope):
    found = []

    def block(field, message, **extra):
        found.append({"field": field, "message": message, **extra})

    countries = {country.upper() for country in scope.countries}
    if not countries:
        block("countries", "Choose at least one country.")
    if not scope.port_ids:
        block("port_ids", "Choose at least one port.")
    else:
        rows = (db.query(Port.id, Port.name, PortGeography.country_code)
                .outerjoin(PortGeography, PortGeography.port_id == Port.id)
                .filter(Port.id.in_(scope.port_ids)).order_by(Port.name).all())
        if len(rows) != len(scope.port_ids):
            block("port_ids", "A selected port no longer exists or is listed twice. Choose the ports again.")
        unmapped = [row for row in rows if not row.country_code]
        if unmapped:
            block("port_ids", "Set the country in Port Management for: " + ", ".join(row.name for row in unmapped) + ".",
                  ports=[{"id": row.id, "name": row.name} for row in unmapped])
        outside = [row.name for row in rows if row.country_code and row.country_code not in countries]
        if outside:
            block("port_ids", "These ports are not in a chosen country: " + ", ".join(outside) + ".")
    if not scope.modules:
        block("modules", "Choose at least one module.")
    unknown = [module for module in scope.modules if module not in MODULE_NEEDS]
    if unknown:
        block("modules", "Not a supported module: " + ", ".join(unknown) + ".")
    needs = [(module, *MODULE_NEEDS[module]) for module in scope.modules if module in MODULE_NEEDS]
    for field, index in (("data_categories", 1), ("aggregate_levels", 2)):
        chosen, what = getattr(scope, field), field.replace("_", " ")
        supported = {need[index - 1] for need in MODULE_NEEDS.values()}
        if not chosen:
            block(field, f"Choose the {what}.")
        elif set(chosen) - supported:
            block(field, f"Not supported in {what}: " + ", ".join(sorted(set(chosen) - supported)) + ".")
        for need in needs:
            if chosen and need[index] not in chosen:
                block(field, f"{need[0].capitalize()} also needs {need[index].replace('_', ' ')}.")
    if not scope.effective_from or scope.effective_from.tzinfo is None:
        block("effective_from", "Choose the start date and time.")
    if scope.effective_until and (scope.effective_until.tzinfo is None or not scope.effective_from
                                  or scope.effective_from.tzinfo is None or scope.effective_until <= scope.effective_from):
        block("effective_until", "The end must be after the start.")
    return found


def _aware(value):
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def current_access(db, organization_id):
    scope = db.get(WelfareScope, organization_id)
    ports = db.query(WelfareScopePort.port_id).filter_by(organization_id=organization_id).order_by(WelfareScopePort.port_id)
    return {"countries": scope.countries, "port_ids": [port_id for port_id, in ports], "modules": scope.modules,
            "data_categories": scope.data_categories, "aggregate_levels": scope.aggregate_levels,
            "export_allowed": scope.export_allowed, "effective_from": _aware(scope.effective_from).isoformat(),
            "effective_until": _aware(scope.effective_until).isoformat() if scope.effective_until else None}


DELIVERY_EVENTS = ("ACTIVATED_INVITATION_PREPARED", "INVITATION_RETRIED", "INVITATION_SENT",
                   "INVITATION_DELIVERY_FAILED", "INVITATION_REVOKED")


def invitation_state(db, row):
    """The initial administrator's latest invitation, reported apart from the organization."""
    address = str(row.payload.get("initial_admin_email", "")).strip().lower()
    invitation = (db.query(WelfareInvitation).filter_by(organization_id=row.organization_id, email=address, role="ADMIN")
                  .order_by(WelfareInvitation.id.desc()).first())
    if invitation is None:
        return {"email": address, "status": "NOT_SENT", "expires_at": None}
    last = (db.query(WelfareOnboardingAudit.action).filter(
        WelfareOnboardingAudit.draft_id == row.id, WelfareOnboardingAudit.action.in_(DELIVERY_EVENTS))
        .order_by(WelfareOnboardingAudit.id.desc()).limit(1).scalar())
    if invitation.accepted_at:
        status = "ACCEPTED"
    elif invitation.revoked_at:
        status = "FAILED" if last == "INVITATION_DELIVERY_FAILED" else "REVOKED"
    elif _aware(invitation.expires_at) <= datetime.now(timezone.utc):
        status = "EXPIRED"
    else:
        status = "SENT" if last == "INVITATION_SENT" else "PENDING"
    return {"email": address, "status": status, "expires_at": _aware(invitation.expires_at)}


def output(db, row):
    data = {"id": row.id, "details": row.payload, "status": row.status,
            "rejection_reason": row.rejection_reason, "organization_id": row.organization_id,
            "created_at": row.created_at, "updated_at": row.updated_at,
            "blockers": [], "organization_status": None, "invitation": None}
    if row.status == "DRAFT":
        data["blockers"] = activation_blockers(db, DraftIn.model_validate(row.payload))
    elif row.organization_id:
        data["organization_status"] = db.get(WelfareOrganization, row.organization_id).status
        # The draft keeps the scope first approved; show the one in force now.
        data["details"] = {**row.payload, "proposed_scope": current_access(db, row.organization_id)}
        data["invitation"] = invitation_state(db, row)
    return data


def load(db, draft_id, lock=False):
    query = db.query(WelfareOnboardingDraft).filter_by(id=draft_id)
    # Draft keys never change; NO KEY UPDATE lets organization-locked audit inserts check their draft FK.
    row = (query.with_for_update(key_share=True) if lock else query).first()
    if row is None:
        raise HTTPException(404, "Welfare onboarding draft not found.")
    return row


def record(db, row, actor, action):
    db.add(WelfareOnboardingAudit(draft_id=row.id, actor_id=actor.id, action=action))


@router.get("")
def list_drafts(offset: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=100),
                db: Session = Depends(get_db), actor: User = Depends(superadmin)):
    query = db.query(WelfareOnboardingDraft)
    return {"items": [output(db, row) for row in query.order_by(WelfareOnboardingDraft.id.desc()).offset(offset).limit(limit)],
            "total": query.count(), "offset": offset, "limit": limit}


@router.post("", status_code=201)
def create_draft(body: DraftIn, db: Session = Depends(get_db), actor: User = Depends(superadmin)):
    row = WelfareOnboardingDraft(payload=body.model_dump(mode="json"), created_by_user_id=actor.id)
    db.add(row)
    db.flush()
    record(db, row, actor, "CREATED")
    db.commit()
    return output(db, row)


@router.get("/{draft_id}")
def get_draft(draft_id: int, db: Session = Depends(get_db), actor: User = Depends(superadmin)):
    return output(db, load(db, draft_id))


@router.put("/{draft_id}")
def update_draft(draft_id: int, body: DraftIn, db: Session = Depends(get_db), actor: User = Depends(superadmin)):
    row = load(db, draft_id, lock=True)
    if row.status != "DRAFT":
        raise HTTPException(409, "Rejected drafts cannot be edited.")
    row.payload = body.model_dump(mode="json")
    record(db, row, actor, "UPDATED")
    db.commit()
    return output(db, row)


@router.post("/{draft_id}/reject")
def reject_draft(draft_id: int, body: RejectionIn, db: Session = Depends(get_db), actor: User = Depends(superadmin)):
    reason = body.reason.strip()
    if not reason:
        raise HTTPException(422, "A rejection reason is required.")
    row = load(db, draft_id, lock=True)
    if row.status != "DRAFT":
        raise HTTPException(409, "Draft is already rejected.")
    row.status = "REJECTED"
    row.rejection_reason = reason
    record(db, row, actor, "REJECTED")
    db.commit()
    return output(db, row)


@router.get("/{draft_id}/audit")
def draft_audit(draft_id: int, db: Session = Depends(get_db), actor: User = Depends(superadmin)):
    row = load(db, draft_id)
    events = [{"actor_id": event.actor_id, "action": event.action, "details": event.details, "created_at": event.created_at}
              for event in db.query(WelfareOnboardingAudit).filter_by(draft_id=draft_id).order_by(WelfareOnboardingAudit.id)]
    if row.organization_id:
        for event in db.query(WelfareProfileAudit).filter(WelfareProfileAudit.organization_id == row.organization_id,
                WelfareProfileAudit.action.in_(SUPERADMIN_CHANGES)).order_by(WelfareProfileAudit.id):
            current = dict(event.current)
            events.append({"actor_id": event.actor_id, "action": event.action, "details": current.pop("reason", None),
                           "previous": event.previous, "current": current, "created_at": event.created_at})
        events.sort(key=lambda event: _aware(event["created_at"]))
    names = dict(db.query(User.id, func.coalesce(User.name, User.email)).filter(User.id.in_({e["actor_id"] for e in events})))
    return [{**event, "actor": names.get(event["actor_id"])} for event in events]


class ChangeReason(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reason: str = Field(min_length=1, max_length=1000)


class AccessIn(ChangeReason, ProposedScope):
    pass


class OrganizationIn(ChangeReason):
    """Identity and contact only. The administrator changes through invitations and memberships."""
    legal_name: str = Field(max_length=255)
    organization_type: str = Field(max_length=120)
    country: str = Field(max_length=120)
    registration_number: str = Field(max_length=120)
    contact_name: str = Field(max_length=120)
    contact_email: str = Field(max_length=255)
    evidence_reference: str = Field(max_length=1000)


def _activated(db, draft_id):
    row = load(db, draft_id, lock=True)
    if row.status != "COMPLETED" or not row.organization_id:
        raise HTTPException(409, "Only an activated organization can be changed here. Edit the draft instead.")
    # Every access check locks the organization first, so a change waits for reads in progress.
    return row, db.query(WelfareOrganization).filter_by(id=row.organization_id).with_for_update().one()


def _refuse(blockers):
    if blockers:
        raise HTTPException(422, " ".join(item["message"] for item in blockers))


def _record_change(db, organization, actor, action, previous, current, reason):
    db.add(WelfareProfileAudit(organization_id=organization.id, actor_id=actor.id, action=action,
                               previous=previous, current={**current, "reason": reason}))


@router.put("/{draft_id}/access")
def update_access(draft_id: int, body: AccessIn, db: Session = Depends(get_db), actor: User = Depends(superadmin)):
    """Change what an existing organization may see; it applies from its next request."""
    row, organization = _activated(db, draft_id)
    _refuse(scope_blockers(db, body))
    previous = current_access(db, organization.id)
    scope = db.get(WelfareScope, organization.id)
    scope.countries = sorted({country.upper() for country in body.countries})
    for field in ("modules", "data_categories", "aggregate_levels", "export_allowed", "effective_from", "effective_until"):
        setattr(scope, field, getattr(body, field))
    before, after = set(previous["port_ids"]), set(body.port_ids)
    if before - after:
        db.query(WelfareScopePort).filter(WelfareScopePort.organization_id == organization.id,
                                          WelfareScopePort.port_id.in_(before - after)).delete(synchronize_session=False)
    db.add_all([WelfareScopePort(organization_id=organization.id, port_id=port_id) for port_id in sorted(after - before)])
    db.flush()
    current = current_access(db, organization.id)
    if current != previous:
        _record_change(db, organization, actor, "ACCESS_CHANGED", previous, current, body.reason)
    db.commit()
    return output(db, row)


@router.put("/{draft_id}/organization")
def update_organization(draft_id: int, body: OrganizationIn, db: Session = Depends(get_db), actor: User = Depends(superadmin)):
    row, organization = _activated(db, draft_id)
    _refuse(detail_blockers(body))
    current = body.model_dump(exclude={"reason"})
    current["legal_name"] = " ".join(current["legal_name"].split())
    previous = {key: row.payload.get(key, "") for key in current}
    if current != previous:
        organization.legal_name, organization.normalized_name = current["legal_name"], current["legal_name"].upper()
        row.payload = {**row.payload, **current}
        _record_change(db, organization, actor, "ORGANIZATION_UPDATED", previous, current, body.reason)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Another organization already uses this legal name.") from None
    return output(db, row)


class VerifyIn(BaseModel):
    confirm_evidence_reviewed: bool


def _prepare_invitation(db, organization, address, actor):
    existing = (db.query(WelfareMembership.id).join(User, User.id == WelfareMembership.user_id)
                .filter(WelfareMembership.organization_id == organization.id, func.lower(User.email) == address).first())
    if existing:
        raise HTTPException(409, "The initial administrator already has a membership. Manage their access instead.")
    if not mail.is_configured():
        db.rollback()
        raise HTTPException(503, "Email delivery must be configured before inviting an administrator.")
    for old in db.query(WelfareInvitation).filter_by(organization_id=organization.id, email=address, role="ADMIN", accepted_at=None, revoked_at=None):
        old.revoked_at = datetime.now(timezone.utc)
    token = secrets.token_urlsafe(32)
    invitation = WelfareInvitation(organization_id=organization.id, email=address, role="ADMIN",
        token_hash=hashlib.sha256(token.encode()).hexdigest(), invited_by_user_id=actor.id,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=48))
    db.add(invitation)
    db.flush()
    return invitation, token


def _deliver_invitation(db, invitation_id, token, actor_id, draft_id):
    # Delivery follows the committed invitation; a failed send revokes it and allows retry.
    invitation = db.get(WelfareInvitation, invitation_id)
    organization = db.get(WelfareOrganization, invitation.organization_id)
    link = settings.APP_PUBLIC_BASE_URL.rstrip("/") + "/welfare-invitation#" + quote(token)
    try:
        sent = mail.send_email(invitation.email, "Your HeyPorts welfare organization invitation",
            f"You have been invited to {organization.legal_name} as administrator. Open {link} within 48 hours. If unexpected, ignore this invitation.")
    except Exception:
        sent = False
    if not sent:
        db.query(WelfareOrganization).filter_by(id=organization.id).with_for_update().one()
        db.refresh(invitation)
        if not invitation.accepted_at and not invitation.revoked_at:
            invitation.revoked_at = datetime.now(timezone.utc)
        db.add(WelfareOnboardingAudit(draft_id=draft_id, actor_id=actor_id, action="INVITATION_DELIVERY_FAILED"))
        db.commit()
        raise HTTPException(503, f"Invitation delivery failed: the email to {invitation.email} was not accepted for sending. "
            "The organization is active, so do not create it again. Retry the invitation; if it fails again, "
            "the email login in the server settings needs correcting.")
    db.add(WelfareOnboardingAudit(draft_id=draft_id, actor_id=actor_id, action="INVITATION_SENT"))
    db.commit()


@router.post("/{draft_id}/complete")
def complete_draft(draft_id: int, body: VerifyIn, db: Session = Depends(get_db), actor: User = Depends(superadmin)):
    row = load(db, draft_id, lock=True)
    if row.status != "DRAFT":
        raise HTTPException(409, "Only a draft can be verified and activated.")
    if not body.confirm_evidence_reviewed:
        raise HTTPException(422, "Confirm that the organization's evidence was reviewed.")
    data = DraftIn.model_validate(row.payload)
    blockers = activation_blockers(db, data)
    if blockers:
        raise HTTPException(422, " ".join(item["message"] for item in blockers))
    address = str(TypeAdapter(EmailStr).validate_python(data.initial_admin_email.strip())).lower()
    scope = data.proposed_scope
    countries = {country.upper() for country in scope.countries}
    name = " ".join(data.legal_name.split())
    organization = WelfareOrganization(legal_name=name, normalized_name=name.upper(), status="ACTIVE",
        verified_at=datetime.now(timezone.utc), verified_by_user_id=actor.id)
    try:
        db.add(organization)
        db.flush()
        db.add(WelfareScope(organization_id=organization.id, countries=sorted(countries), modules=scope.modules,
            data_categories=scope.data_categories, aggregate_levels=scope.aggregate_levels,
            export_allowed=scope.export_allowed, effective_from=scope.effective_from, effective_until=scope.effective_until))
        db.flush()
        db.add_all([WelfareScopePort(organization_id=organization.id, port_id=port_id) for port_id in scope.port_ids])
        db.flush()
        invitation, token = _prepare_invitation(db, organization, address, actor)
        row.organization_id = organization.id
        row.status = "COMPLETED"
        record(db, row, actor, "ACTIVATED_INVITATION_PREPARED")
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Organization or invitation changed; review the draft and retry.") from None
    _deliver_invitation(db, invitation.id, token, actor.id, row.id)
    return output(db, row)


@router.post("/{draft_id}/invitation/retry")
def retry_invitation(draft_id: int, db: Session = Depends(get_db), actor: User = Depends(superadmin)):
    row = load(db, draft_id, lock=True)
    if row.status != "COMPLETED" or not row.organization_id:
        raise HTTPException(409, "Only an activated organization can receive an invitation.")
    organization = db.query(WelfareOrganization).filter_by(id=row.organization_id).with_for_update().one()
    if organization.status != "ACTIVE":
        raise HTTPException(409, "Organization is not active.")
    if db.query(WelfareMembership.id).filter_by(organization_id=organization.id, role="ADMIN", enabled=True).first():
        raise HTTPException(409, "The organization already has an active administrator.")
    address = str(TypeAdapter(EmailStr).validate_python(row.payload["initial_admin_email"])).strip().lower()
    invitation, token = _prepare_invitation(db, organization, address, actor)
    record(db, row, actor, "INVITATION_RETRIED")
    db.commit()
    _deliver_invitation(db, invitation.id, token, actor.id, row.id)
    return {"status": "sent"}


INVITATION_COOKIE = "welfare_invitation_context"
INVITATION_PATH = "/api/v1/welfare/invitations"


class InvitationTokenIn(BaseModel):
    token: str = Field(min_length=32, max_length=200)


class AcceptInvitationIn(BaseModel):
    token: Optional[str] = Field(default=None, min_length=32, max_length=200)
    # Only for an invited person who has no HeyPorts account yet.
    name: Optional[str] = Field(default=None, max_length=120)
    password: Optional[NewPassword] = None


def available_invitation(db, invitation):
    organization = db.get(WelfareOrganization, invitation.organization_id) if invitation else None
    if (not invitation or not organization or organization.status != "ACTIVE" or invitation.accepted_at
        or invitation.revoked_at or _aware(invitation.expires_at) <= datetime.now(timezone.utc)):
        raise HTTPException(410, "Invitation expired, revoked or already accepted.")
    return organization


def invitation_context(db, request):
    try:
        payload = jwt.decode(request.cookies.get(INVITATION_COOKIE, ""), settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
        if payload.get("type") != "welfare_invitation_context":
            raise ValueError()
        invitation = db.get(WelfareInvitation, int(payload["invitation_id"]))
        if not invitation or not secrets.compare_digest(invitation.token_hash, payload.get("invitation_digest", "")):
            raise ValueError()
    except (JWTError, ValueError, KeyError, TypeError):
        raise HTTPException(410, "Invitation session ended. Open the invitation email again.") from None
    available_invitation(db, invitation)
    return invitation


def invited_account(db, invitation):
    return db.query(User).filter(func.lower(User.email) == invitation.email).first()


def matching_identity(db, invitation, actor):
    if not actor or actor.email.strip().lower() != invitation.email:
        return False
    users = db.query(User.id).filter(func.lower(User.email) == invitation.email).limit(2).all()
    return len(users) == 1 and users[0][0] == actor.id


def invitation_summary(db, invitation, actor):
    organization = available_invitation(db, invitation)
    return {"organization_name": organization.legal_name, "email": invitation.email, "role": invitation.role,
            "expires_at": invitation.expires_at, "account_exists": invited_account(db, invitation) is not None,
            "signed_in": actor is not None,
            "identity_matches": matching_identity(db, invitation, actor)}


@invitation_router.post("/session")
def start_invitation(body: InvitationTokenIn, request: Request, response: Response, db: Session = Depends(get_db),
                     actor: Optional[User] = Depends(get_current_user_optional)):
    digest = hashlib.sha256(body.token.encode()).hexdigest()
    invitation = db.query(WelfareInvitation).filter_by(token_hash=digest).first()
    summary = invitation_summary(db, invitation, actor)
    now = datetime.now(timezone.utc)
    expires = min(_aware(invitation.expires_at), now + timedelta(minutes=15))
    context = jwt.encode({"type": "welfare_invitation_context", "invitation_id": invitation.id,
        "invitation_digest": invitation.token_hash, "exp": expires}, settings.SECRET_KEY, algorithm=settings.ALGORITHM)
    response.set_cookie(INVITATION_COOKIE, context, httponly=True,
        secure=request.url.scheme == "https" or not database_is_local(settings.DATABASE_URL),
        samesite="lax", max_age=max(1, int((expires - now).total_seconds())), path=INVITATION_PATH)
    response.headers["Cache-Control"] = "no-store"
    return summary


@invitation_router.get("/session")
def resume_invitation(request: Request, response: Response, db: Session = Depends(get_db),
                      actor: Optional[User] = Depends(get_current_user_optional)):
    response.headers["Cache-Control"] = "no-store"
    return invitation_summary(db, invitation_context(db, request), actor)


@invitation_router.delete("/session", status_code=204)
def clear_invitation(response: Response):
    response.delete_cookie(INVITATION_COOKIE, path=INVITATION_PATH)


@invitation_router.post("/accept")
def accept_invitation(body: AcceptInvitationIn, request: Request, response: Response,
                      db: Session = Depends(get_db), actor: Optional[User] = Depends(get_current_user_optional)):
    invitation = (db.query(WelfareInvitation).filter_by(token_hash=hashlib.sha256(body.token.encode()).hexdigest()).first()
                  if body.token else invitation_context(db, request))
    if not invitation:
        raise HTTPException(410, "Invitation expired, revoked or already accepted.")
    organization = db.query(WelfareOrganization).filter_by(id=invitation.organization_id).with_for_update().one()
    db.refresh(invitation)
    if (organization.status != "ACTIVE" or invitation.accepted_at or invitation.revoked_at
        or _aware(invitation.expires_at) <= datetime.now(timezone.utc)):
        raise HTTPException(410, "Invitation expired, revoked or already accepted.")
    if actor is None and invited_account(db, invitation) is None:
        # The emailed link proves the address, as it does for company invitations.
        if not body.password or not (body.name or "").strip():
            raise HTTPException(422, "Name and password are required for a new account.")
        # "welfare" grants nothing by itself; access comes from the membership below.
        actor = User(email=invitation.email, name=body.name.strip(), role="welfare",
                     hashed_password=get_password_hash(body.password))
        db.add(actor)
        try:
            db.flush()
        except IntegrityError:
            db.rollback()
            raise HTTPException(409, "Account changed. Sign in with the invited email and accept again.") from None
    if not matching_identity(db, invitation, actor):
        raise HTTPException(403, "Sign in with the invited email before accepting.")
    member = db.query(WelfareMembership).filter_by(organization_id=organization.id, user_id=actor.id).first()
    if member:
        raise HTTPException(409, "Membership already exists. Ask an administrator to manage your access.")
    db.add(WelfareMembership(organization_id=organization.id, user_id=actor.id, role=invitation.role, enabled=True))
    invitation.accepted_at = datetime.now(timezone.utc)
    draft = db.query(WelfareOnboardingDraft).filter_by(organization_id=organization.id).one()
    db.add(WelfareOnboardingAudit(draft_id=draft.id, actor_id=actor.id, action="INVITATION_ACCEPTED",
        details=f"Invitation {invitation.id}: {invitation.email}, {invitation.role}"))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Membership changed; sign in and retry.") from None
    response.delete_cookie(INVITATION_COOKIE, path=INVITATION_PATH)
    response.headers["Cache-Control"] = "no-store"
    return {"organization_id": organization.id, "role": invitation.role}


@router.post("/{draft_id}/invitation/revoke")
def revoke_invitation(draft_id: int, db: Session = Depends(get_db), actor: User = Depends(superadmin)):
    row = load(db, draft_id, lock=True)
    if row.status != "COMPLETED" or not row.organization_id:
        raise HTTPException(409, "No activated organization exists for this draft.")
    organization = db.query(WelfareOrganization).filter_by(id=row.organization_id).with_for_update().one()
    address = str(TypeAdapter(EmailStr).validate_python(row.payload["initial_admin_email"])).strip().lower()
    invitations = db.query(WelfareInvitation).filter_by(organization_id=organization.id, email=address, role="ADMIN", accepted_at=None, revoked_at=None).all()
    if not invitations:
        raise HTTPException(409, "There is no pending invitation to revoke.")
    for invitation in invitations:
        invitation.revoked_at = datetime.now(timezone.utc)
    record(db, row, actor, "INVITATION_REVOKED")
    db.commit()
    return {"status": "revoked"}


class SuspensionIn(BaseModel):
    reason: str = Field(min_length=1, max_length=1000)


class RecoveryIn(SuspensionIn):
    model_config = ConfigDict(extra="forbid")
    restore_initial_admin: bool = False


@router.post("/{draft_id}/suspend")
def suspend_organization(draft_id: int, body: SuspensionIn, db: Session = Depends(get_db), actor: User = Depends(superadmin)):
    reason = body.reason.strip()
    if not reason:
        raise HTTPException(422, "A suspension reason is required.")
    row = load(db, draft_id, lock=True)
    if row.status != "COMPLETED" or not row.organization_id:
        raise HTTPException(409, "No activated organization exists for this draft.")
    organization = db.query(WelfareOrganization).filter_by(id=row.organization_id).with_for_update().one()
    if organization.status != "ACTIVE":
        raise HTTPException(409, "Organization is not active.")
    organization.status = "SUSPENDED"
    # Retain the reason with the audited event, not in the organization profile.
    event = WelfareOnboardingAudit(draft_id=row.id, actor_id=actor.id, action="SUSPENDED", details=reason)
    db.add(event)
    db.commit()
    return {"status": organization.status}


@router.post("/{draft_id}/recover")
def recover_organization(draft_id: int, body: RecoveryIn, db: Session = Depends(get_db), actor: User = Depends(superadmin)):
    reason = body.reason.strip()
    if not reason:
        raise HTTPException(422, "A recovery reason is required.")
    row = load(db, draft_id, lock=True)
    if row.status != "COMPLETED" or not row.organization_id:
        raise HTTPException(409, "No activated organization exists for this draft.")
    organization = db.query(WelfareOrganization).filter_by(id=row.organization_id).with_for_update().one()
    if organization.status != "SUSPENDED" or not organization.verified_at or not organization.verified_by_user_id:
        raise HTTPException(409, "Only a verified suspended organization can be recovered.")
    has_admin = db.query(WelfareMembership.id).filter_by(organization_id=organization.id, role="ADMIN", enabled=True).first()
    pending = db.query(WelfareInvitation).filter_by(organization_id=organization.id, role="ADMIN", accepted_at=None, revoked_at=None).all()
    valid_invite = any(_aware(item.expires_at) > datetime.now(timezone.utc) for item in pending)
    prepared = None
    if body.restore_initial_admin:
        if has_admin:
            raise HTTPException(409, "An active administrator already exists. Recover without restoring membership.")
        address = str(TypeAdapter(EmailStr).validate_python(row.payload["initial_admin_email"])).strip().lower()
        identities = db.query(User.id).filter(func.lower(User.email) == address).limit(2).all()
        member = (db.query(WelfareMembership).filter_by(organization_id=organization.id, user_id=identities[0][0])
                  .populate_existing().with_for_update().first()) if len(identities) == 1 else None
        if not member or member.enabled or member.role != "ADMIN":
            raise HTTPException(409, "Recovery can restore only the disabled initial administrator's existing ADMIN membership.")
        member.enabled = True
        now = datetime.now(timezone.utc)
        for invitation in db.query(WelfareInvitation).filter_by(organization_id=organization.id, email=address, accepted_at=None, revoked_at=None):
            invitation.revoked_at = now
        db.add(WelfareOrganizationAudit(organization_id=organization.id, actor_id=actor.id,
            target_membership_id=member.id, action="INITIAL_ADMIN_RESTORED",
            previous={"role": "ADMIN", "enabled": False}, current={"role": "ADMIN", "enabled": True}))
        db.add(WelfareOnboardingAudit(draft_id=row.id, actor_id=actor.id, action="INITIAL_ADMIN_RESTORED",
            details=reason))
    elif not has_admin and not valid_invite:
        address = str(TypeAdapter(EmailStr).validate_python(row.payload["initial_admin_email"])).strip().lower()
        existing = (db.query(WelfareMembership.id).join(User, User.id == WelfareMembership.user_id)
                    .filter(WelfareMembership.organization_id == organization.id, func.lower(User.email) == address).first())
        if existing:
            raise HTTPException(409, "The initial administrator already has a membership. Audited Super Admin membership recovery is required.")
        prepared = _prepare_invitation(db, organization, address, actor)
    organization.status = "ACTIVE"
    db.add(WelfareOnboardingAudit(draft_id=row.id, actor_id=actor.id, action="RECOVERED", details=reason))
    db.commit()
    if prepared:
        invitation, token = prepared
        _deliver_invitation(db, invitation.id, token, actor.id, row.id)
    return {"status": organization.status}
