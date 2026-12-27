"""Separately gated QR confirmation and crew-owned institutional visits."""
import hashlib
import secrets
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, or_, text
from sqlalchemy.orm import Session

from app.api.v1.routes_auth import get_current_user
from app.api.v1.routes_supplies import audited, configure, port_settings, settings_revision, welfare_qr_enabled
from app.api.v1.routes_welfare_onboarding import superadmin
from app.core.config import settings
from app.db.models.crew_assignment import CrewAssignment
from app.db.models.crew_profile import CrewProfile
from app.db.models.port import Port
from app.db.models.user import User
from app.db.models.vessel_call import VesselCall
from app.db.models.welfare_facility import WelfareFacility, WelfareFacilityAudit, WelfareFacilityPortLink
from app.db.models.welfare_visit import MAX_VISIT, WelfareFacilityQr, WelfareVisit, WelfareVisitReview, WelfareVisitThrottle
from app.db.session import get_db
from app.services.vessel_lifecycle import CURRENT_CALL_STATUSES


def enabled():
    if not settings.WELFARE_VISITS_ENABLED:
        raise HTTPException(404, "Not found.")


from app.services.port_time import strict_port_timezone

# Not gated: Super Admin must be able to read why attendance is unavailable.
settings_router = APIRouter()
admin_router = APIRouter(dependencies=[Depends(enabled)])
crew_router = APIRouter(dependencies=[Depends(enabled)])


def _utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _crew(db: Session, user: User):
    if user.role != "crew":
        raise HTTPException(403, "Crew access is required.")
    profile = db.query(CrewProfile).filter_by(user_id=user.id).with_for_update().one_or_none()
    if profile is None:
        raise HTTPException(403, "Crew profile is required.")
    return profile


def _limit(db: Session, user: User):
    profile = _crew(db, user)
    now = datetime.now(timezone.utc)
    limit = db.query(WelfareVisitThrottle).filter_by(crew_profile_id=profile.id).one_or_none()
    if limit is None:
        limit = WelfareVisitThrottle(crew_profile_id=profile.id, window_start=now, attempts=0)
        db.add(limit)
    elif now - _utc(limit.window_start) >= timedelta(minutes=1):
        limit.window_start, limit.attempts = now, 0
    if limit.attempts >= 60:
        raise HTTPException(429, "Too many visit requests. Try again later.", headers={"Retry-After": "60"})
    limit.attempts += 1
    # Every crew request passes here, so a forgotten visit is closed before it is read, shown or checked in over.
    for visit in db.query(WelfareVisit).filter(WelfareVisit.crew_profile_id == profile.id, WelfareVisit.status == "OPEN",
                                               WelfareVisit.checkin_at <= now - MAX_VISIT):
        visit.checkout_at, visit.status = visit.checkin_at + MAX_VISIT, "COMPLETED"
    profile_id = profile.id
    db.commit()
    return profile_id


def _attendance_port(db: Session, facility_id: int):
    links = db.query(WelfareFacilityPortLink.port_id).filter_by(facility_id=facility_id).distinct()
    return any(welfare_qr_enabled(db, port_id) for port_id, in links)


def qr_blocker(db: Session, facility):
    """Why a QR cannot be issued for this facility, in words an admin can act on."""
    if not settings.WELFARE_VISITS_ENABLED:
        return "QR attendance is switched off on the HeyPorts server, so no port can use it yet."
    if facility.publication_state != "PUBLISHED" or facility.archived_at is not None:
        return "Publish this facility first."
    if facility.verification_state not in ("HEYPORTS_VERIFIED", "SWFS_VERIFIED"):
        return "QR attendance needs verified information. Withdraw the facility to a draft, verify it against evidence, then publish it again."
    if not _attendance_port(db, facility.id):
        return "Turn on QR attendance for this facility's port in Port Management, under Welfare Settings."
    return None


def _published(db: Session, facility):
    return (facility is not None and facility.publication_state == "PUBLISHED" and facility.archived_at is None
            and facility.verification_state in ("HEYPORTS_VERIFIED", "SWFS_VERIFIED")
            and db.query(WelfareFacilityPortLink.id).filter_by(facility_id=facility.id).first() is not None)


def _qr(db: Session, token: str, *, lock=False):
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    identity = db.query(WelfareFacilityQr).filter_by(token_hash=token_hash).one_or_none()
    if identity is None:
        raise HTTPException(404, "QR identity is unavailable.")
    facility_query = db.query(WelfareFacility).filter_by(id=identity.facility_id)
    facility = (facility_query.with_for_update() if lock else facility_query).one_or_none()
    identity_query = db.query(WelfareFacilityQr).filter_by(id=identity.id)
    identity = (identity_query.with_for_update() if lock else identity_query).populate_existing().one_or_none()
    if (identity is None or identity.revoked_at is not None or not _published(db, facility)
            or not _attendance_port(db, facility.id)):
        raise HTTPException(404, "QR identity is unavailable.")
    return facility


def _visit_output(db: Session, visit: WelfareVisit):
    review = db.query(WelfareVisitReview).filter_by(visit_id=visit.id).one_or_none()
    facility = db.query(WelfareFacility).filter_by(id=visit.facility_id).one_or_none()
    links = db.query(WelfareFacilityPortLink.port_id).filter_by(facility_id=visit.facility_id).all()
    port_ids = {link[0] for link in links}
    call = db.get(VesselCall, visit.vessel_call_id) if visit.vessel_call_id else None
    port_id = call.port_id if call and call.port_id in port_ids else next(iter(port_ids)) if len(port_ids) == 1 else None
    zones = {strict_port_timezone(db, port_id=value) for value in port_ids}
    zone = strict_port_timezone(db, port_id=port_id) if port_id else next(iter(zones)) if len(zones) == 1 else None
    return {"id": visit.id, "facility_id": visit.facility_id, "facility_name": facility.canonical_name if facility else None,
            "port_id": port_id, "port_timezone": zone,
            "vessel_call_id": visit.vessel_call_id, "checkin_at": _utc(visit.checkin_at).isoformat(),
            "checkout_at": _utc(visit.checkout_at).isoformat() if visit.checkout_at else None,
            "status": visit.status, "auto_closed": visit.auto_closed, "review": {"rating": review.rating, "comment": review.comment} if review else None}


class IssueQrIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm_rotation: bool = Field(default=False, strict=True)


class QrIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(min_length=32, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")


class CheckinIn(QrIn):
    confirm: bool = Field(strict=True)
    request_key: UUID
    assignment_id: Optional[int] = Field(default=None, gt=0)


class ReviewIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    rating: int = Field(ge=1, le=5, strict=True)
    comment: Optional[str] = Field(default=None, max_length=4000)


class PortWelfareIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    directory: bool = Field(strict=True)
    qr_attendance: bool = Field(strict=True)


def _port_welfare(db: Session, port_id: int):
    port = db.get(Port, port_id)
    if port is None:
        raise HTTPException(404, "Port not found.")
    # One stored switch per port: the crew directory and Supplies read this same row.
    saved = port_settings(db.scalar(text("SELECT config FROM supplies_settings WHERE port_id=:pid"), {"pid": port_id}))
    return port, saved


def _port_welfare_output(port, saved):
    return {"port_id": port.id, "directory": saved["welfare"], "qr_attendance": saved["welfareQr"],
            "qr_supported": settings.WELFARE_VISITS_ENABLED}


@settings_router.get("/port-settings/{port_id}")
def get_port_welfare(port_id: int, db: Session = Depends(get_db), actor: User = Depends(superadmin)):
    return _port_welfare_output(*_port_welfare(db, port_id))


@settings_router.put("/port-settings/{port_id}")
def set_port_welfare(port_id: int, body: PortWelfareIn, db: Session = Depends(get_db), actor: User = Depends(superadmin)):
    db.execute(text("SELECT pg_advisory_xact_lock(71236, :pid)"), {"pid": port_id})  # Shared with Supplies settings.
    port, saved = _port_welfare(db, port_id)
    if body.qr_attendance and not saved["welfareQr"] and not settings.WELFARE_VISITS_ENABLED:
        raise HTTPException(409, "QR attendance is switched off on the HeyPorts server, so it cannot be turned on for a port yet.")
    audited(db, actor.id, port_id, "settings", lambda: configure(db, actor, port, "settings", {
        "welfare": body.directory, "welfareQr": body.qr_attendance, "revision": settings_revision(saved)}))
    db.commit()
    return _port_welfare_output(*_port_welfare(db, port_id))


@settings_router.get("/attendance/report")
def attendance_report(port_id: int = Query(gt=0), start: date = Query(), end: date = Query(),
                      db: Session = Depends(get_db), actor: User = Depends(superadmin)):
    """QR check-ins per facility linked to a port, over whole port-local days (both included)."""
    if db.get(Port, port_id) is None:
        raise HTTPException(404, "Port not found.")
    if not start <= end < date.max:
        raise HTTPException(422, "The end date must be on or after the start date.")
    zone = strict_port_timezone(db, port_id=port_id)
    if zone is None:
        raise HTTPException(409, "Set this port's time zone in Port Management before viewing attendance.")
    midnight = lambda day: datetime.combine(day, time.min, ZoneInfo(zone)).astimezone(timezone.utc)
    linked = db.query(WelfareFacilityPortLink.facility_id).filter_by(port_id=port_id)
    rows = (db.query(WelfareVisit, WelfareFacility.canonical_name, WelfareVisitReview.rating)
            .join(WelfareFacility, WelfareFacility.id == WelfareVisit.facility_id)
            .outerjoin(WelfareVisitReview, WelfareVisitReview.visit_id == WelfareVisit.id)
            .filter(WelfareVisit.facility_id.in_(linked), WelfareVisit.checkin_at >= midnight(start),
                    WelfareVisit.checkin_at < midnight(end + timedelta(days=1)))
            .order_by(WelfareFacility.canonical_name, WelfareFacility.id).all())
    groups = {}
    for row in rows:
        groups.setdefault((row[0].facility_id, row[1]), []).append(row)

    now = datetime.now(timezone.utc)

    def summary(items):
        stays = [v.stay_minutes(now) for v, _, _ in items]
        minutes = [stay for stay in stays if stay is not None]
        ratings = [rating for _, _, rating in items if rating is not None]
        return {"visits": len(items), "crew": len({v.crew_profile_id for v, _, _ in items}),
                "still_open": stays.count(None),
                "average_minutes": round(sum(minutes) / len(minutes)) if minutes else None,
                "average_rating": round(sum(ratings) / len(ratings), 1) if ratings else None}

    return {"port_timezone": zone, "total": summary(rows),
            "facilities": [{"facility_id": key[0], "facility_name": key[1], **summary(items)} for key, items in groups.items()]}


@settings_router.get("/{facility_id}/qr")
def qr_status(facility_id: int, db: Session = Depends(get_db), actor: User = Depends(superadmin)):
    row = db.get(WelfareFacility, facility_id)
    if row is None:
        raise HTTPException(404, "Facility not found.")
    return {"reason": qr_blocker(db, row),
            "active": db.query(WelfareFacilityQr.id).filter_by(facility_id=facility_id, revoked_at=None).first() is not None}


@admin_router.post("/{facility_id}/qr", status_code=201)
def issue_qr(facility_id: int, response: Response, body: Optional[IssueQrIn] = None,
             db: Session = Depends(get_db), actor: User = Depends(superadmin)):
    facility = db.query(WelfareFacility).filter_by(id=facility_id).with_for_update().one_or_none()
    if facility is None:
        raise HTTPException(404, "Facility not found.")
    blocker = qr_blocker(db, facility)
    if blocker:
        raise HTTPException(409, blocker)
    existing = db.query(WelfareFacilityQr).filter_by(facility_id=facility_id, revoked_at=None).one_or_none()
    if existing is not None and (body is None or not body.confirm_rotation):
        raise HTTPException(409, "Confirm rotation to invalidate the existing QR identity.")
    now = datetime.now(timezone.utc)
    if existing is not None:
        existing.revoked_at = now
    token = secrets.token_urlsafe(32)
    db.add(WelfareFacilityQr(facility_id=facility_id, token_hash=hashlib.sha256(token.encode()).hexdigest(), created_by_user_id=actor.id))
    db.add(WelfareFacilityAudit(facility_id=facility_id, actor_id=actor.id, action="ISSUE_QR"))
    db.commit()
    response.headers["Cache-Control"] = "private, no-store"
    return {"facility_id": facility_id, "token": token, "notice": "Save this token now; it cannot be retrieved again."}


@admin_router.delete("/{facility_id}/qr", status_code=204)
def revoke_qr(facility_id: int, db: Session = Depends(get_db), actor: User = Depends(superadmin)):
    facility = db.query(WelfareFacility).filter_by(id=facility_id).with_for_update().one_or_none()
    if facility is None:
        raise HTTPException(404, "Facility not found.")
    count = db.query(WelfareFacilityQr).filter_by(facility_id=facility_id, revoked_at=None).update({"revoked_at": datetime.now(timezone.utc)})
    if count:
        db.add(WelfareFacilityAudit(facility_id=facility_id, actor_id=actor.id, action="REVOKE_QR"))
    db.commit()


@crew_router.post("/resolve")
def resolve_qr(body: QrIn, response: Response, db: Session = Depends(get_db), actor: User = Depends(get_current_user)):
    profile_id = _limit(db, actor)
    facility = _qr(db, body.token)
    visit = db.query(WelfareVisit).filter_by(crew_profile_id=profile_id, facility_id=facility.id, status="OPEN").first()
    response.headers["Cache-Control"] = "private, no-store"
    return {"facility_id": facility.id, "facility_name": facility.canonical_name, "open_visit": visit and _visit_output(db, visit),
            "notice": "A scan does not record a visit. Confirmation records a claim, not independently verified physical presence."}


def _confirmed_calls(db: Session, profile_id: int, facility_id: int):
    return (db.query(CrewAssignment, VesselCall).join(VesselCall, VesselCall.id == CrewAssignment.vessel_call_id)
        .join(WelfareFacilityPortLink, WelfareFacilityPortLink.port_id == VesselCall.port_id)
        .filter(CrewAssignment.crew_profile_id == profile_id,
                CrewAssignment.source.in_(("MANIFEST", "SIGN_ON")),
                or_(CrewAssignment.signed_on_at <= datetime.now(timezone.utc),
                    (CrewAssignment.signed_on_at.is_(None) & CrewAssignment.vessel_crew_id.is_not(None))),
                CrewAssignment.signed_off_at.is_(None), CrewAssignment.ended_at.is_(None), VesselCall.ended_at.is_(None),
                func.upper(func.trim(VesselCall.status)).in_(CURRENT_CALL_STATUSES),
                WelfareFacilityPortLink.facility_id == facility_id))


def _confirmed_call(db: Session, profile_id: int, facility_id: int, assignment_id: int):
    match = _confirmed_calls(db, profile_id, facility_id).filter(CrewAssignment.id == assignment_id).first()
    if match is None:
        raise HTTPException(422, "A confirmed current assignment at a linked port is required.")
    return match[1].id


@crew_router.post("/check-in")
def checkin(body: CheckinIn, response: Response, db: Session = Depends(get_db), actor: User = Depends(get_current_user)):
    if not body.confirm:
        raise HTTPException(422, "Explicit check-in confirmation is required.")
    profile_id = _limit(db, actor)
    _crew(db, actor)
    facility = _qr(db, body.token, lock=True)
    key = str(body.request_key)
    previous = db.query(WelfareVisit).filter_by(crew_profile_id=profile_id, checkin_request_key=key).one_or_none()
    if previous:
        if previous.facility_id != facility.id or (body.assignment_id and previous.assignment_id != body.assignment_id):
            raise HTTPException(409, "This request key was used for a different visit.")
        response.headers["Cache-Control"] = "private, no-store"
        return {**_visit_output(db, previous), "already_recorded": True}
    current = db.query(WelfareVisit).filter_by(crew_profile_id=profile_id, status="OPEN").first()
    if current and current.facility_id == facility.id:
        # A second scan before check-out is the same attendance.
        response.headers["Cache-Control"] = "private, no-store"
        return {**_visit_output(db, current), "already_recorded": True}
    if current:
        raise HTTPException(409, "Check out of your open visit before starting another.")
    if body.assignment_id:
        assignment_id, call_id = body.assignment_id, _confirmed_call(db, profile_id, facility.id, body.assignment_id)
    else:
        # The QR page does not know the ship. Record it when there is exactly one it can be; never refuse the visit.
        calls = _confirmed_calls(db, profile_id, facility.id).limit(2).all()
        assignment_id, call_id = (calls[0][0].id, calls[0][1].id) if len(calls) == 1 else (None, None)
    visit = WelfareVisit(facility_id=facility.id, crew_profile_id=profile_id, vessel_call_id=call_id,
                         assignment_id=assignment_id, checkin_request_key=key, checkin_at=datetime.now(timezone.utc), status="OPEN")
    db.add(visit)
    db.commit()
    db.refresh(visit)
    response.headers["Cache-Control"] = "private, no-store"
    return _visit_output(db, visit)


def _owned_visit(db: Session, profile_id: int, visit_id: int):
    visit = db.query(WelfareVisit).filter_by(id=visit_id, crew_profile_id=profile_id).with_for_update().one_or_none()
    if visit is None:
        raise HTTPException(404, "Visit not found.")
    return visit


@crew_router.post("/{visit_id}/check-out")
def checkout(visit_id: int, response: Response, db: Session = Depends(get_db), actor: User = Depends(get_current_user)):
    profile_id = _limit(db, actor)
    _crew(db, actor)
    visit = _owned_visit(db, profile_id, visit_id)
    if visit.status == "OPEN":
        visit.checkout_at, visit.status = datetime.now(timezone.utc), "COMPLETED"
        db.commit()
        db.refresh(visit)
    response.headers["Cache-Control"] = "private, no-store"
    return _visit_output(db, visit)


@crew_router.put("/{visit_id}/review")
def review_visit(visit_id: int, body: ReviewIn, response: Response, db: Session = Depends(get_db), actor: User = Depends(get_current_user)):
    profile_id = _limit(db, actor)
    _crew(db, actor)
    visit = _owned_visit(db, profile_id, visit_id)
    if visit.status != "COMPLETED":
        raise HTTPException(409, "Check out before reviewing this visit.")
    review = db.query(WelfareVisitReview).filter_by(visit_id=visit.id).one_or_none()
    if review is None:
        review = WelfareVisitReview(visit_id=visit.id, rating=body.rating, comment=body.comment)
        db.add(review)
    else:
        review.rating, review.comment = body.rating, body.comment
    db.commit()
    response.headers["Cache-Control"] = "private, no-store"
    return _visit_output(db, visit)


@crew_router.get("")
def history(response: Response, offset: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=100),
            db: Session = Depends(get_db), actor: User = Depends(get_current_user)):
    profile_id = _limit(db, actor)
    visits = db.query(WelfareVisit).filter_by(crew_profile_id=profile_id).order_by(WelfareVisit.id.desc()).offset(offset).limit(limit).all()
    response.headers["Cache-Control"] = "private, no-store"
    return [_visit_output(db, visit) for visit in visits]
