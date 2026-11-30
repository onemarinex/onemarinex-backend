"""Super Admin onboarding. Draft, review, verify, invite. No shared passwords."""

from datetime import datetime, timezone, timedelta
from urllib.parse import quote
import secrets
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, EmailStr, TypeAdapter
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from app.db.session import get_db
from app.db.models.user import User
from app.db.models.shipping_company import (
    ShippingCompany,
    CompanyUserMembership,
)
from app.db.models.company_profile import CompanyProfile, CompanyOnboardingDraft
from app.db.models.company_invitation import CompanyInvitation
from app.api.v1.routes_auth import get_current_user
from app.api.v1.routes_shipping_company import _normalized
from app.api.v1.routes_company_staff import aware, deliver_invitation, digest
from app.services import company_verification as verification, email as mail
from app.core.config import settings

router = APIRouter()


def admin(actor: User = Depends(get_current_user)):
    if actor.role != "superadmin":
        raise HTTPException(403, "Super Admin access is required.")
    return actor


class DraftIn(BaseModel):
    legal_name: str = Field(default="", max_length=255)
    trading_name: str = Field(default="", max_length=255)
    country: str = Field(default="", max_length=120)
    registration_number: str = Field(default="", max_length=120)
    address: str = Field(default="", max_length=1000)
    website: str = Field(default="", max_length=255)
    representative_name: str = Field(default="", max_length=120)
    designation: str = Field(default="", max_length=120)
    email: str = Field(default="", max_length=255)
    phone: str = Field(default="", max_length=80)
    evidence_type: str = Field(default="", max_length=120)
    evidence_reference: str = Field(default="", max_length=255)
    authority_evidence: str = Field(default="", max_length=1000)


def out(row):
    return {
        "id": row.id,
        "details": row.payload,
        "status": row.status,
        "company_id": row.company_id,
        "updated_at": row.updated_at,
    }


def load(db, draft_id, lock=False):
    q = db.query(CompanyOnboardingDraft).filter_by(id=draft_id)
    if lock:
        q = q.with_for_update()
    row = q.first()
    if row is None:
        raise HTTPException(404, "Onboarding draft not found.")
    return row


@router.get("")
def drafts(
    offset: int = Query(0, ge=0),
    limit: int = Query(25, ge=1, le=100),
    db: Session = Depends(get_db),
    actor=Depends(admin),
):
    q = db.query(CompanyOnboardingDraft)
    return {
        "items": [
            out(r)
            for r in q.order_by(
                CompanyOnboardingDraft.updated_at.desc(),
                CompanyOnboardingDraft.id.desc(),
            )
            .offset(offset)
            .limit(limit)
            .all()
        ],
        "total": q.count(),
        "offset": offset,
        "limit": limit,
    }


@router.post("", status_code=201)
def create(body: DraftIn, db: Session = Depends(get_db), actor=Depends(admin)):
    row = CompanyOnboardingDraft(
        payload=body.model_dump(), created_by_user_id=actor.id, status="DRAFT"
    )
    db.add(row)
    db.commit()
    return out(row)


def first_admin(db, company_id):
    """Status of the onboarding first-admin invitation, and whether it can be reissued.

    Super Admin may reissue only to the onboarded address and only until the company
    has an enabled administrator; after that, the company's administrators own staff invites.
    """
    initial = (
        db.query(CompanyInvitation)
        .filter_by(company_id=company_id, role="ADMIN")
        .order_by(CompanyInvitation.id)
        .first()
    )
    if initial is None:
        return None
    latest = (
        db.query(CompanyInvitation)
        .filter_by(company_id=company_id, role="ADMIN", email=initial.email)
        .order_by(CompanyInvitation.id.desc())
        .first()
    )
    company = db.get(ShippingCompany, company_id)
    has_admin = (
        db.query(CompanyUserMembership.id)
        .filter_by(company_id=company_id, role="ADMIN", enabled=True)
        .first()
        is not None
    )
    state = (
        "ACCEPTED" if latest.accepted_at
        else "REVOKED" if latest.revoked_at
        else "EXPIRED" if aware(latest.expires_at) <= datetime.now(timezone.utc)
        else "PENDING"
    )
    return {
        "email": latest.email,
        "state": state,
        "expires_at": latest.expires_at,
        "delivery_status": latest.delivery_status,
        "can_resend": company.status == "VERIFIED" and not has_admin,
    }


def detailed(db, row):
    data = out(row)
    if row.company_id:
        data["first_admin_invitation"] = first_admin(db, row.company_id)
    return data


@router.get("/{draft_id}")
def detail(draft_id: int, db: Session = Depends(get_db), actor=Depends(admin)):
    return detailed(db, load(db, draft_id))


@router.post("/{draft_id}/invitation/resend", status_code=201)
def resend_first_admin(draft_id: int, db: Session = Depends(get_db), actor=Depends(admin)):
    row = load(db, draft_id)
    if row.status != "COMPLETED" or not row.company_id:
        raise HTTPException(409, "Complete onboarding before resending the invitation.")
    # Serialize with invitation acceptance and staff invites, which lock the company row.
    company = (
        db.query(ShippingCompany).filter_by(id=row.company_id).with_for_update().one()
    )
    status = first_admin(db, company.id)
    if status is None:
        raise HTTPException(404, "No administrator invitation is recorded for this company.")
    if company.status != "VERIFIED":
        raise HTTPException(409, "The company is not active. Reinstate it before resending.")
    if not status["can_resend"]:
        raise HTTPException(
            409, "The company has an administrator. Its administrators manage invitations."
        )
    if not mail.is_configured():
        raise HTTPException(503, "Configure email delivery before resending the invitation.")
    address = status["email"]
    user = db.query(User).filter(func.lower(User.email) == address).first()
    if user and db.query(CompanyUserMembership.id).filter_by(user_id=user.id, enabled=True).first():
        # Acceptance would refuse it, so do not send a link that cannot work.
        raise HTTPException(409, "The proposed administrator already belongs to a company.")
    stamp = datetime.now(timezone.utc)
    # Only one usable link: earlier unaccepted links for this address are
    # superseded once this one is delivered; a failed send leaves them valid.
    token = secrets.token_urlsafe(32)
    invitation = CompanyInvitation(
        company_id=company.id,
        email=address,
        role="ADMIN",
        token_hash=digest(token),
        invited_by_user_id=actor.id,
        expires_at=stamp + timedelta(hours=48),
        delivery_status="PENDING",
        delivery_attempts=0,
    )
    db.add(invitation)
    db.commit()  # F13-02: deliver only what has committed
    link = settings.APP_PUBLIC_BASE_URL.rstrip("/") + "/company-invitation#" + quote(token)
    after = {"email": address, "role": "ADMIN"}
    deliver_invitation(
        db,
        invitation,
        "Your HeyPorts company administrator invitation",
        f"A new administrator invitation for {company.legal_name} was issued. Earlier links no longer work. Set your credentials or sign in through {link}. The link expires in 48 hours.",
        dict(actor_user_id=actor.id, company_id=company.id, target_type="company_membership",
             target_id=invitation.id, action="initial_administrator_reinvited", after_state=after),
        dict(actor_user_id=actor.id, company_id=company.id, target_type="company_membership",
             target_id=invitation.id, after_state=after),
        "The invitation was not sent. The previous link is unchanged; try again.",
    )
    return detailed(db, row)


@router.put("/{draft_id}")
def update(
    draft_id: int, body: DraftIn, db: Session = Depends(get_db), actor=Depends(admin)
):
    row = load(db, draft_id, True)
    if row.status != "DRAFT":
        raise HTTPException(409, "This onboarding is complete.")
    row.payload = body.model_dump()
    db.commit()
    return out(row)


@router.post("/{draft_id}/complete")
def complete(draft_id: int, db: Session = Depends(get_db), actor=Depends(admin)):
    row = load(db, draft_id, True)
    if row.status == "COMPLETED":
        return detailed(db, row)
    data = row.payload
    required = [
        "legal_name",
        "country",
        "registration_number",
        "address",
        "representative_name",
        "email",
        "evidence_type",
        "evidence_reference",
        "authority_evidence",
    ]
    missing = [
        k.replace("_", " ") for k in required if not str(data.get(k, "")).strip()
    ]
    if missing:
        raise HTTPException(422, "Complete these fields: " + ", ".join(missing))
    try:
        address = (
            str(TypeAdapter(EmailStr).validate_python(data["email"])).lower().strip()
        )
    except ValueError:
        raise HTTPException(422, "Enter a valid business email.") from None
    normalized = _normalized(data["legal_name"])
    if db.query(ShippingCompany.id).filter_by(normalized_name=normalized).first():
        raise HTTPException(409, "This company is already registered.")
    existing = (
        db.query(User)
        .filter(func.lower(User.email) == address)
        .with_for_update()
        .first()
    )
    if (
        existing
        and db.query(CompanyUserMembership.id)
        .filter_by(user_id=existing.id, enabled=True)
        .first()
    ):
        raise HTTPException(
            409, "The proposed administrator already belongs to a company."
        )
    if not mail.is_configured():
        raise HTTPException(
            503, "Configure email delivery before completing onboarding."
        )
    company = ShippingCompany(
        legal_name=data["legal_name"].strip(),
        normalized_name=normalized,
        status="PENDING_VERIFICATION",
    )
    try:
        db.add(company)
        db.flush()
        verification.verify(
            db,
            company=company,
            actor=actor,
            evidence_type=data["evidence_type"],
            evidence_reference=data["evidence_reference"],
            reason="Super Admin onboarding; representative authority evidence recorded.",
        )
        db.add(
            CompanyProfile(
                company_id=company.id,
                corporate_details=data,
                updated_by_user_id=actor.id,
            )
        )
        token = secrets.token_urlsafe(32)
        invitation = CompanyInvitation(
            company_id=company.id,
            email=address,
            role="ADMIN",
            token_hash=digest(token),
            invited_by_user_id=actor.id,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=48),
            delivery_status="PENDING",
            delivery_attempts=0,
        )
        db.add(invitation)
        row.company_id = company.id
        row.status = "COMPLETED"
        # F13-02: the company and its invitation commit before any email goes
        # out. A failed send leaves a completed onboarding whose undelivered
        # link is revoked; Super Admin recovers it with the first-admin resend.
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            409, "The company or administrator changed. Review the draft and retry."
        ) from None
    link = (
        settings.APP_PUBLIC_BASE_URL.rstrip("/")
        + "/company-invitation#"
        + quote(token)
    )
    after = {"email": address, "role": "ADMIN"}
    deliver_invitation(
        db,
        invitation,
        "Your HeyPorts company administrator invitation",
        f"Your company has been onboarded to HeyPorts. Set your credentials or sign in through {link}. The link expires in 48 hours.",
        dict(actor_user_id=actor.id, company_id=company.id, target_type="company_membership",
             target_id=invitation.id, action="initial_administrator_invited", after_state=after),
        dict(actor_user_id=actor.id, company_id=company.id, target_type="company_onboarding_draft",
             target_id=draft_id, after_state=after),
        "Onboarding was completed but the administrator invitation was not sent. Resend it from this onboarding record.",
    )
    return detailed(db, row)
