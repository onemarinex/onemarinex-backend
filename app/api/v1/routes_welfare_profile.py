"""Tenant-bound organization profile, sanitized logos and administrative history."""
import hashlib
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, ConfigDict, EmailStr, Field, HttpUrl, field_validator
from sqlalchemy.orm import Session

from app.api.v1.routes_auth import get_current_user
from app.db.models.user import User
from app.db.models.welfare_profile import SUPERADMIN_CHANGES, WelfareProfile, WelfareProfileAudit
from app.db.session import get_db
from app.services.branding_images import LogoIn, clean_logo
from app.services.welfare_access import current_welfare_member
from app.services.welfare_branding import resolve_welfare_branding

router = APIRouter()


class ProfileIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    display_name: Optional[str] = Field(default=None, max_length=255)
    address: Optional[str] = Field(default=None, max_length=2000)
    website: Optional[Annotated[HttpUrl, Field(max_length=2000)]] = None
    contact_name: Optional[str] = Field(default=None, max_length=255)
    contact_email: Optional[Annotated[EmailStr, Field(max_length=255)]] = None
    contact_phone: Optional[str] = Field(default=None, max_length=80)

    @field_validator("*", mode="before")
    @classmethod
    def blank_to_none(cls, value):
        return value.strip() or None if isinstance(value, str) else value


def details(profile):
    return {key: getattr(profile, key) if profile else None for key in ProfileIn.model_fields}


def profile_out(organization, profile, membership_role):
    branding = resolve_welfare_branding(organization, profile)
    return {**branding, "membership_role": membership_role, "status": organization.status, "verified_at": organization.verified_at,
            "details": details(profile), "updated_at": profile.updated_at if profile else None}


def audit(db, organization_id, actor_id, action, previous, current):
    db.add(WelfareProfileAudit(organization_id=organization_id, actor_id=actor_id,
                              action=action, previous=previous, current=current))


def logo_metadata(profile):
    content = profile.logo_png if profile else None
    return {"has_logo": bool(content), "sha256": hashlib.sha256(content).hexdigest() if content else None}


@router.get("")
def get_profile(organization_id: int, response: Response, db: Session = Depends(get_db), actor: User = Depends(get_current_user)):
    organization, member, _ = current_welfare_member(db, organization_id=organization_id, user_id=actor.id)
    response.headers["Cache-Control"] = "private, no-store"
    return profile_out(organization, db.get(WelfareProfile, organization_id), member.role)


@router.put("")
def update_profile(organization_id: int, body: ProfileIn, response: Response, db: Session = Depends(get_db), actor: User = Depends(get_current_user)):
    organization, member, _ = current_welfare_member(db, organization_id=organization_id, user_id=actor.id, admin=True, lock=True)
    profile = db.get(WelfareProfile, organization_id)
    previous, current = details(profile), body.model_dump(mode="json")
    if previous != current:
        if profile is None:
            profile = WelfareProfile(organization_id=organization_id)
            db.add(profile)
        for key, value in current.items():
            setattr(profile, key, value)
        profile.updated_by_user_id = actor.id
        audit(db, organization_id, actor.id, "PROFILE_UPDATED", previous, current)
        db.commit()
    response.headers["Cache-Control"] = "private, no-store"
    return profile_out(organization, profile, member.role)


@router.put("/logo")
def update_logo(organization_id: int, body: LogoIn, response: Response, db: Session = Depends(get_db), actor: User = Depends(get_current_user)):
    organization, member, _ = current_welfare_member(db, organization_id=organization_id, user_id=actor.id, admin=True, lock=True)
    content = clean_logo(body.content)
    profile = db.get(WelfareProfile, organization_id)
    if profile is None:
        profile = WelfareProfile(organization_id=organization_id)
        db.add(profile)
    if profile.logo_png != content:
        previous = logo_metadata(profile)
        profile.logo_png = content
        profile.updated_by_user_id = actor.id
        audit(db, organization_id, actor.id, "LOGO_UPDATED", previous, logo_metadata(profile))
        db.commit()
    response.headers["Cache-Control"] = "private, no-store"
    return profile_out(organization, profile, member.role)


@router.delete("/logo", status_code=204)
def remove_logo(organization_id: int, response: Response, db: Session = Depends(get_db), actor: User = Depends(get_current_user)):
    current_welfare_member(db, organization_id=organization_id, user_id=actor.id, admin=True, lock=True)
    profile = db.get(WelfareProfile, organization_id)
    if profile and profile.logo_png:
        previous = logo_metadata(profile)
        profile.logo_png = None
        profile.updated_by_user_id = actor.id
        audit(db, organization_id, actor.id, "LOGO_REMOVED", previous, logo_metadata(profile))
        db.commit()
    response.headers["Cache-Control"] = "private, no-store"


@router.get("/activity")
def list_activity(organization_id: int, response: Response, offset: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=100),
                  db: Session = Depends(get_db), actor: User = Depends(get_current_user)):
    current_welfare_member(db, organization_id=organization_id, user_id=actor.id, admin=True)
    query = db.query(WelfareProfileAudit).filter(WelfareProfileAudit.organization_id == organization_id,
                                                 WelfareProfileAudit.action.notin_(SUPERADMIN_CHANGES))
    total = query.count()
    rows = query.order_by(WelfareProfileAudit.id.desc()).offset(offset).limit(limit).all()
    response.headers["Cache-Control"] = "private, no-store"
    return {"items": [{"id": row.id, "actor_id": row.actor_id, "action": row.action, "previous": row.previous,
                       "current": row.current, "created_at": row.created_at} for row in rows],
            "total": total, "offset": offset, "limit": limit}
