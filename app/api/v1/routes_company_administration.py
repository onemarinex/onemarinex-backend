"""Company administration. Tenant-bound assets and immutable access activity."""

import base64
from datetime import date, datetime
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from app.db.session import get_db
from app.db.models.company_profile import CompanyProfile
from app.db.models.company_invitation import CompanyInvitation
from app.db.models.shipping_company import CompanyAuditEvent
from app.db.models.user import User
from app.api.v1.routes_auth import get_current_user
from app.api.v1.routes_shipping_company import (
    current_company_member,
    _require_company_admin,
)
from app.api.v1.routes_company_staff import lock_admin, invite, InviteIn

from app.services.branding_images import LogoIn, clean_logo
from app.services.port_time import strict_port_timezone
from app.services.report_time import local_period, validate_local_dates
from app.db.models.vessel_call import VesselCall
from app.api.v1.routes_company_intelligence import calls_query

router = APIRouter()


def profile_out(company, profile):
    return {
        "company_id": company.id,
        "legal_name": company.legal_name,
        "status": company.status,
        "details": {
            k: v
            for k, v in (profile.corporate_details if profile else {}).items()
            if k
            in ("trading_name", "country", "registration_number", "address", "website")
        },
        "logo": (
            "data:image/png;base64," + base64.b64encode(profile.logo_png).decode()
            if profile and profile.logo_png
            else None
        ),
        "updated_at": profile.updated_at if profile else None,
    }


@router.get("/profile")
def profile(db: Session = Depends(get_db), context=Depends(current_company_member)):
    company, _ = context
    return profile_out(company, db.get(CompanyProfile, company.id))


@router.put("/profile/logo")
def put_logo(
    body: LogoIn,
    db: Session = Depends(get_db),
    context=Depends(current_company_member),
    actor: User = Depends(get_current_user),
):
    company, member = context
    lock_admin(db, company, member)
    content = clean_logo(body.content)
    record = db.get(CompanyProfile, company.id)
    if record is None:
        record = CompanyProfile(company_id=company.id, corporate_details={})
        db.add(record)
    before = {"has_logo": bool(record.logo_png)}
    record.logo_png = content
    record.updated_by_user_id = actor.id
    db.add(
        CompanyAuditEvent(
            company_id=company.id,
            actor_user_id=actor.id,
            target_type="company_branding",
            target_id=company.id,
            action="logo_updated",
            before_state=before,
            after_state={"has_logo": True},
        )
    )
    db.commit()
    return profile_out(company, record)


@router.delete("/profile/logo", status_code=204)
def remove_logo(
    db: Session = Depends(get_db),
    context=Depends(current_company_member),
    actor: User = Depends(get_current_user),
):
    company, member = context
    lock_admin(db, company, member)
    record = db.get(CompanyProfile, company.id)
    if record and record.logo_png:
        record.logo_png = None
        record.updated_by_user_id = actor.id
        db.add(
            CompanyAuditEvent(
                company_id=company.id,
                actor_user_id=actor.id,
                target_type="company_branding",
                target_id=company.id,
                action="logo_removed",
                before_state={"has_logo": True},
                after_state={"has_logo": False},
            )
        )
    db.commit()


@router.get("/activity")
def activity(
    offset: int = Query(0, ge=0),
    limit: int = Query(25, ge=1, le=100),
    action: str = Query("", max_length=80), start: datetime = None, end: datetime = None,
    local_start_date: date = None, local_end_date: date = None, port_id: int = Query(None, gt=0),
    db: Session = Depends(get_db),
    context=Depends(current_company_member),
):
    company, member = context
    _require_company_admin(member)
    has_local_dates = validate_local_dates(local_start_date, local_end_date)
    ports = calls_query(db, company.id).with_entities(VesselCall.port_id, VesselCall.port_name).distinct().all()
    candidates = {identifier: name for identifier, name in ports if identifier is not None}
    selected_port = port_id if port_id is not None else (next(iter(candidates)) if len(candidates) == 1 else None)
    if port_id is not None and port_id not in candidates:
        raise HTTPException(404, "Company port clock is unavailable.")
    zone = strict_port_timezone(db, port_id=selected_port) if selected_port is not None else None
    if has_local_dates:
        if zone is None:
            raise HTTPException(422, "Select a company port with a reviewed timezone to filter global activity by local calendar dates.")
        window = local_period(local_start_date, local_end_date, zone)
        start, end = window.start, window.end
    if (start and start.tzinfo is None) or (end and end.tzinfo is None) or (start and end and end <= start):
        raise HTTPException(422, "Use a valid activity period with time zones.")
    query = (
        db.query(CompanyAuditEvent, User.name)
        .outerjoin(User, User.id == CompanyAuditEvent.actor_user_id)
        .filter(
            CompanyAuditEvent.company_id == company.id,
            CompanyAuditEvent.target_type.in_(
                ["company_membership", "company_branding", "company_report"]
            ),
        )
    )
    if action:
        query = query.filter(CompanyAuditEvent.action == action)
    if start:
        query = query.filter(CompanyAuditEvent.created_at >= start)
    if end:
        query = query.filter(CompanyAuditEvent.created_at < end)
    total = query.count()
    rows = (
        query.order_by(CompanyAuditEvent.created_at.desc(), CompanyAuditEvent.id.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    return {
        "items": [
            {
                "id": e.id,
                "actor": name or "Former user",
                "action": e.action,
                "created_at": e.created_at,
                "port_timezone": zone,
                "changes": {
                    k: v
                    for k, v in (e.after_state or {}).items()
                    if k in ("email", "role", "enabled", "has_logo", "format", "inline")
                },
            }
            for e, name in rows
        ],
        "port_timezone": zone,
        "clock_port_id": selected_port,
        "total": total,
        "offset": offset,
        "limit": limit,
    }


@router.post("/invitations/{invitation_id}/resend", status_code=201)
def resend(
    invitation_id: int,
    db: Session = Depends(get_db),
    context=Depends(current_company_member),
    actor: User = Depends(get_current_user),
):
    company, member = context
    lock_admin(db, company, member)
    row = (
        db.query(CompanyInvitation)
        .filter_by(id=invitation_id, company_id=company.id)
        .first()
    )
    if row is None:
        raise HTTPException(404, "Invitation not found")
    if row.accepted_at:
        raise HTTPException(
            409, "This invitation was accepted. Manage the member instead."
        )
    # Same path as a new invite: a new link, delivered after commit; earlier links
    # die only once it is delivered (F13-02).
    return invite(
        InviteIn(email=row.email, role=row.role), db=db, context=context, actor=actor
    )


@router.get("/members/page")
def member_page(search: str = Query("", max_length=120), offset: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=100), db: Session = Depends(get_db), context=Depends(current_company_member)):
    from app.db.models.shipping_company import CompanyUserMembership
    from sqlalchemy import or_
    company, member = context
    _require_company_admin(member)
    query = db.query(CompanyUserMembership, User).join(User, User.id == CompanyUserMembership.user_id).filter(CompanyUserMembership.company_id == company.id)
    if search.strip():
        term = "%" + search.strip().replace("%", "\\%").replace("_", "\\_") + "%"
        query = query.filter(or_(User.name.ilike(term, escape="\\"), User.email.ilike(term, escape="\\")))
    return {"items":[{"user_id":m.user_id,"name":u.name,"email":u.email,"role":m.role,"enabled":m.enabled,"last_active":None} for m,u in query.order_by(User.name,User.id).offset(offset).limit(limit)],"total":query.count(),"offset":offset,"limit":limit}


@router.get("/invitations/page")
def invitation_page(offset: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=100), db: Session = Depends(get_db), context=Depends(current_company_member)):
    from app.api.v1.routes_company_staff import now
    company, member = context
    _require_company_admin(member)
    query = db.query(CompanyInvitation).filter_by(company_id=company.id)
    return {"items":[{"id":r.id,"email":r.email,"role":r.role,"created_at":r.created_at,"expires_at":r.expires_at,"accepted_at":r.accepted_at,"revoked_at":r.revoked_at,"delivery_status":r.delivery_status} for r in query.order_by(CompanyInvitation.id.desc()).offset(offset).limit(limit)],"total":query.count(),"offset":offset,"limit":limit}


@router.get("/profile/header-preview.pdf")
def header_preview(db: Session = Depends(get_db), context=Depends(current_company_member)):
    from datetime import date, datetime, timezone
    from fastapi import Response
    from app.api.v1.routes_company_reports import ReportIn, prepare
    from app.services.company_pdf import render_report
    end = datetime.now(timezone.utc)
    start = datetime(end.year,end.month,1,tzinfo=timezone.utc)
    report = prepare(db, context[0], ReportIn(report_type="EXECUTIVE",start=start,end=end,configuration={"sections":["executive_summary"],"detail":"summary","charts":False,"tables":False}))
    return Response(render_report(report),media_type="application/pdf",headers={"Cache-Control":"private, no-store","Content-Disposition":"inline; filename=company-header-preview.pdf"})
