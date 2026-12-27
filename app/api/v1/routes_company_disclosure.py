"""Explicit safety escalation and exact field/item disclosure. Fail closed."""

from typing import Literal, Optional
from datetime import date, datetime, timezone, timedelta
import hashlib
import json
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from sqlalchemy import or_, and_, literal, func, cast, String
from app.db.session import get_db
from app.api.v1.routes_auth import get_current_user
from app.api.v1.routes_company_onboarding import admin
from app.api.v1.routes_shipping_company import current_company_member
from app.api.v1.routes_company_intelligence import (
    selected_call,
    booking_query,
)
from app.db.models.company_disclosure import (
    CompanySafetyEscalation as Escalation,
    CompanyDisclosureRequest as Request,
)
from app.db.models.shipping_company import (
    ShippingCompany,
    CompanyAuditEvent,
    VesselRoleClaim,
)
from app.db.models.incident import Incident, IncidentNote, IncidentTimelineEvent
from app.db.models.crew_sos import CrewSos, CrewSosNote, CrewSosTimelineEvent
from app.db.models.crew_assignment import CrewAssignment
from app.db.models.crew_profile import CrewProfile
from app.db.models.user import User
from app.db.models.vessel_call import VesselCall
from app.db.models.cab_booking import CabBooking
from app.db.models.booking_review import BookingReview
from app.services.company_aggregates import tenure_scoped
from app.services.event_origin import resolved_origin
from app.services.company_access import covering_claim
from app.services.event_origin import classify, CONFIRMED
from app.services.company_pdf import render
from app.services.port_time import strict_port_timezone
from app.services.report_time import local_period, validate_local_dates

company_router = APIRouter()
admin_router = APIRouter()
REVIEWABLE = ("AUTO_ACCEPTED", "SUBMITTED", "UNDER_REVIEW", "MORE_EVIDENCE")
CASE_FIELDS = {
    "case.title",
    "case.description",
    "case.category",
    "case.severity",
    "case.status",
    "case.reported_at",
    "case.resolved_at",
    "crew.name",
    "crew.rank",
    "crew.nationality",
    "crew.phone",
    "location.latitude",
    "location.longitude",
    "trip.reference",
    "trip.driver",
    "trip.vehicle",
    "vessel.name",
    "vessel.imo",
    "port.name",
    "call.eta",
    "call.etd",
    "timeline",
    "notes",
}
CALL_FIELDS = {
    "reviews.text",
    "reviews.rating",
    "reviews.type",
    "reviews.created_at",
    "rides.reference",
    "rides.pickup",
    "rides.destination",
    "rides.status",
    "rides.started_at",
    "rides.completed_at",
}


def now():
    return datetime.now(timezone.utc)


def aware(dt):
    return dt.replace(tzinfo=timezone.utc) if dt and dt.tzinfo is None else dt


def scalar(v):
    return (
        v.value
        if hasattr(v, "value")
        else v.isoformat() if isinstance(v, datetime) else v
    )


def audit(db, actor, company_id, target_id, action, scope=None):
    db.add(
        CompanyAuditEvent(
            company_id=company_id,
            actor_user_id=actor.id,
            target_type="company_disclosure",
            target_id=target_id,
            action=action,
            after_state=scope,
        )
    )


def case_source(db, kind, source_id):
    row = db.get(Incident if kind == "INCIDENT" else CrewSos, source_id)
    if row is None or (kind == "INCIDENT" and row.title == "Crew Feedback"):
        raise HTTPException(404, "Safety case not found.")
    return row


SAFE_LIFECYCLE_EVENTS = {
    "created",
    "acknowledged",
    "closed",
    "cancelled",
    "resolved",
    "status_changed",
    "reported",
    "received",
    "investigating",
    "reopened",
}


def case_items(db, source, group):
    incident = isinstance(source, Incident)
    model = (
        (IncidentNote if group == "notes" else IncidentTimelineEvent)
        if incident
        else (CrewSosNote if group == "notes" else CrewSosTimelineEvent)
    )
    fk = model.incident_id if incident else model.sos_id
    return db.query(model).filter(fk == source.id), model


def case_time(row):
    return aware(getattr(row, "occurred_at", None) or row.created_at)


def escalation_for(db, company_id, escalation_id):
    row = (
        db.query(Escalation).filter_by(id=escalation_id, company_id=company_id).first()
    )
    if row is None or row.revoked_at:
        raise HTTPException(404, "Escalation not found.")
    source = case_source(db, row.source_kind, row.source_id)
    call = selected_call(db, company_id, row.vessel_call_id)
    if (
        source.vessel_call_id != call.id
        or classify(source, call) not in CONFIRMED
        or not covering_claim(
            db,
            company_id=company_id,
            vessel_id=call.vessel_id,
            occurred_at=case_time(source),
        )
    ):
        raise HTTPException(404, "Escalation not found.")
    return row, source, call


class EscalateIn(BaseModel):
    model_config = {"str_strip_whitespace": True}
    source_kind: Literal["INCIDENT", "SOS"]
    source_id: int = Field(gt=0)
    company_id: int = Field(gt=0)
    summary: str = Field(min_length=10, max_length=4000)
    urgency: Literal["ROUTINE", "HIGH", "URGENT"] = "HIGH"


@admin_router.get("/safety-escalations/recipients")
def escalation_recipients(
    source_kind: Literal["INCIDENT", "SOS"], source_id: int,
    db: Session = Depends(get_db), actor=Depends(admin),
):
    source = case_source(db, source_kind, source_id)
    call = db.get(VesselCall, source.vessel_call_id) if source.vessel_call_id else None
    if call is None or classify(source, call) not in CONFIRMED:
        return []
    result = []
    for company in db.query(ShippingCompany).filter_by(status="VERIFIED").order_by(ShippingCompany.id):
        if covering_claim(db, company_id=company.id, vessel_id=call.vessel_id, occurred_at=case_time(source)):
            result.append({"id": company.id, "legal_name": company.legal_name, "status": company.status})
    return result


@admin_router.post("/safety-escalations", status_code=201)
def escalate(body: EscalateIn, db: Session = Depends(get_db), actor=Depends(admin)):
    company = db.get(ShippingCompany, body.company_id)
    if company is None or company.status != "VERIFIED":
        raise HTTPException(422, "Select a verified company.")
    source = case_source(db, body.source_kind, body.source_id)
    call = selected_call(db, company.id, source.vessel_call_id)
    if classify(source, call) not in CONFIRMED or not covering_claim(
        db,
        company_id=company.id,
        vessel_id=call.vessel_id,
        occurred_at=case_time(source),
    ):
        raise HTTPException(
            422, "Reconcile the case origin and company tenure before escalation."
        )
    row = Escalation(
        **body.model_dump(), vessel_call_id=call.id, created_by_user_id=actor.id
    )
    try:
        db.add(row)
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            409, "This case has already been escalated to this company."
        ) from None
    audit(
        db,
        actor,
        company.id,
        row.id,
        "case_escalated",
        {"source_kind": body.source_kind, "source_id": body.source_id},
    )
    db.commit()
    return {"id": row.id, "status": "ESCALATED"}


@admin_router.delete("/safety-escalations/{escalation_id}", status_code=204)
def revoke_escalation(
    escalation_id: int, db: Session = Depends(get_db), actor=Depends(admin)
):
    row = db.query(Escalation).filter_by(id=escalation_id).with_for_update().first()
    if row is None:
        raise HTTPException(404, "Escalation not found.")
    row.revoked_at = now()
    audit(db, actor, row.company_id, row.id, "escalation_revoked")
    db.commit()


@company_router.get("/safety-escalations")
def escalations(
    search: str = Query("", max_length=120), port_name: str = Query("", max_length=120), status: Optional[str] = Query(None, max_length=32),
    severity: Optional[str] = Query(None, max_length=32), vessel_id: Optional[int] = Query(None, gt=0),
    port_id: Optional[int] = Query(None, gt=0), start: Optional[datetime] = None, end: Optional[datetime] = None,
    local_start_date: Optional[date] = None, local_end_date: Optional[date] = None,
    offset: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=100),
    db: Session = Depends(get_db), context=Depends(current_company_member),
):
    from app.services.company_safety_oversight import progress
    has_local_dates = validate_local_dates(local_start_date, local_end_date)
    if (start and start.tzinfo is None) or (end and end.tzinfo is None) or (start and end and end <= start):
        raise HTTPException(422, "Use a valid reporting period with time zones.")
    company, _ = context
    query = db.query(Escalation).filter_by(company_id=company.id, revoked_at=None)
    items = []
    for row in query.order_by(Escalation.created_at.desc(), Escalation.id.desc()).yield_per(100):
        try:
            e, source, call = escalation_for(db, company.id, row.id)
        except HTTPException:
            continue
        if vessel_id and call.vessel_id != vessel_id or port_id and call.port_id != port_id:
            continue
        if port_name and port_name.casefold() not in (call.port_name or "").casefold():
            continue
        at = case_time(source)
        zone = strict_port_timezone(db, port_id=call.port_id, port_name=call.port_name)
        record_start, record_end = start, end
        if has_local_dates:
            if zone is None:
                raise HTTPException(422, "A case port has no reviewed timezone. Record it before filtering local calendar dates.")
            window = local_period(local_start_date, local_end_date, zone)
            record_start, record_end = window.start, window.end
        if record_start and at < record_start or record_end and at >= record_end:
            continue
        item = dict(progress(db, e, source, call), port_timezone=zone)
        if status and item["status"] != status.upper() or severity and (item["severity"] or "").lower() != severity.lower():
            continue
        if search and search.casefold() not in " ".join(str(item.get(k) or "") for k in ("reference", "vessel_name", "imo_number", "port_name", "category")).casefold():
            continue
        items.append(item)
    return {"items": items[offset:offset+limit], "total":len(items), "offset":offset, "limit":limit,
        "summary": {"open":sum(r["status"]=="OPEN" for r in items), "critical":sum((r["severity"] or "").lower()=="critical" for r in items), "investigating":sum(r["status"]=="INVESTIGATING" for r in items), "resolved":sum(r["status"] in ("RESOLVED","CLOSED") for r in items), "unavailable":sum(r["status"] is None for r in items)}}


@company_router.get("/safety-escalations/{escalation_id}")
def summary(escalation_id: int, db: Session = Depends(get_db), context=Depends(current_company_member)):
    from app.services.company_safety_oversight import progress
    company, _ = context
    e, source, call = escalation_for(db, company.id, escalation_id)
    return dict(progress(db, e, source, call, detail=True), port_timezone=strict_port_timezone(db, port_id=call.port_id, port_name=call.port_name), request_end=call.ended_at or now()+timedelta(days=6), available_fields=sorted(CASE_FIELDS))


class OversightIn(BaseModel):
    model_config = {"str_strip_whitespace": True, "extra": "forbid"}
    action: Literal["ACKNOWLEDGE", "COMMENT", "CLARIFY", "FLAG"]
    message: str = Field(min_length=3, max_length=2000)


@company_router.post("/safety-escalations/{escalation_id}/oversight", status_code=201)
def company_oversight(escalation_id: int, body: OversightIn, db: Session = Depends(get_db), context=Depends(current_company_member), actor=Depends(get_current_user)):
    company, _ = context
    escalation_for(db, company.id, escalation_id)
    event = CompanyAuditEvent(company_id=company.id, actor_user_id=actor.id,
        target_type="company_safety_oversight", target_id=escalation_id, action=body.action,
        after_state={"message":body.message})
    db.add(event); db.commit()
    return {"id":event.id,"action":body.action,"created_at":event.created_at}


class AskIn(BaseModel):
    model_config = {"str_strip_whitespace": True}
    source_kind: Literal["CALL", "CASE"]
    source_id: int = Field(gt=0)
    fields: list[str] = Field(min_length=1, max_length=50)
    reason: str = Field(min_length=10, max_length=4000)
    event_start: datetime
    event_end: datetime


@company_router.post("/disclosure-requests", status_code=201)
def ask(
    body: AskIn,
    db: Session = Depends(get_db),
    context=Depends(current_company_member),
    actor=Depends(get_current_user),
):
    company, _ = context
    if body.source_kind == "CASE":
        _, _, call = escalation_for(db, company.id, body.source_id)
    else:
        call = selected_call(db, company.id, body.source_id)
    allowed = CASE_FIELDS if body.source_kind == "CASE" else CALL_FIELDS
    if not set(body.fields) <= allowed:
        raise HTTPException(
            422, "The requested fields are not supported for this source."
        )
    if (
        body.event_start.tzinfo is None
        or body.event_end.tzinfo is None
        or not body.event_start < body.event_end
        or body.event_start >= aware(call.ended_at or now() + timedelta(days=7))
        or body.event_end <= aware(call.started_at)
    ):
        raise HTTPException(422, "Select an event window overlapping this call.")
    # Serialize duplicate submissions on the company row.
    db.query(ShippingCompany).filter_by(id=company.id).with_for_update().one()
    if (
        db.query(Request.id)
        .filter_by(
            company_id=company.id,
            source_kind=body.source_kind,
            source_id=body.source_id,
            status="REQUESTED",
        )
        .first()
    ):
        raise HTTPException(409, "A request for this source is already pending.")
    row = Request(
        company_id=company.id,
        vessel_call_id=call.id,
        requested_by_user_id=actor.id,
        **body.model_dump(),
    )
    db.add(row)
    db.flush()
    audit(
        db, actor, company.id, row.id, "disclosure_requested", {"fields": body.fields}
    )
    db.commit()
    return {"id": row.id, "status": row.status}


def request_out(row, db=None):
    status = row.status
    if status in ("APPROVED", "PARTIALLY_APPROVED") and (
        row.revoked_at
        or not row.access_expires_at
        or aware(row.access_expires_at) <= now()
    ):
        status = "REVOKED" if row.revoked_at else "EXPIRED"
    call = db.get(VesselCall, row.vessel_call_id) if db else None
    return {
        "vessel_name": call.vessel_name if call else None,
        "imo_number": call.imo_number if call else None,
        "call_started_at": call.started_at if call else None,
        "call_ended_at": call.ended_at if call else None,
        "port_name": call.port_name if call else None,
        "id": row.id,
        "company_id": row.company_id,
        "company_name": (
            db.get(ShippingCompany, row.company_id).legal_name if db else None
        ),
        "source_kind": row.source_kind,
        "source_id": row.source_id,
        "vessel_call_id": row.vessel_call_id,
        "fields": row.fields,
        "reason": row.reason,
        "event_start": row.event_start,
        "event_end": row.event_end,
        "status": status,
        "approved_fields": (row.approved_scope or {}).get("fields", []),
        "access_expires_at": row.access_expires_at,
        "decision_reason": row.decision_reason,
        "created_at": row.created_at,
    }


@company_router.get("/disclosure-requests")
def requests(
    status: Optional[
        Literal[
            "REQUESTED",
            "APPROVED",
            "PARTIALLY_APPROVED",
            "REJECTED",
            "EXPIRED",
            "REVOKED",
        ]
    ] = None,
    offset: int = Query(0, ge=0),
    limit: int = Query(25, ge=1, le=100),
    search: str = Query("", max_length=120), source_kind: Optional[Literal["CALL", "CASE"]] = None,
    db: Session = Depends(get_db),
    context=Depends(current_company_member),
):
    company, _ = context
    q = db.query(Request).filter_by(company_id=company.id)
    if source_kind:
        q = q.filter(Request.source_kind == source_kind)
    if search.strip():
        term = "%" + search.strip().replace("%", "\\%").replace("_", "\\_") + "%"
        q = q.join(VesselCall, VesselCall.id == Request.vessel_call_id).filter(or_(
            VesselCall.vessel_name.ilike(term, escape="\\"), VesselCall.imo_number.ilike(term, escape="\\"),
            VesselCall.port_name.ilike(term, escape="\\"), cast(Request.id, String).ilike(term, escape="\\")))
    if status == "EXPIRED":
        q = q.filter(
            Request.status.in_(["APPROVED", "PARTIALLY_APPROVED"]),
            Request.revoked_at.is_(None),
            Request.access_expires_at <= now(),
        )
    elif status == "REVOKED":
        q = q.filter(or_(Request.revoked_at.isnot(None), Request.status == "REVOKED"))
    elif status in ("APPROVED", "PARTIALLY_APPROVED"):
        q = q.filter(
            Request.status == status,
            Request.revoked_at.is_(None),
            Request.access_expires_at > now(),
        )
    elif status:
        q = q.filter(Request.status == status)
    return {
        "items": [
            request_out(r, db)
            for r in q.order_by(Request.id.desc()).offset(offset).limit(limit).all()
        ],
        "total": q.count(),
        "offset": offset,
        "limit": limit,
    }


@company_router.get("/disclosure-requests/{request_id}")
def request_metadata(request_id: int, db: Session = Depends(get_db), context=Depends(current_company_member)):
    row = db.query(Request).filter_by(id=request_id, company_id=context[0].id).first()
    if row is None:
        raise HTTPException(404, "Request not found.")
    return request_out(row, db)


@admin_router.get("/disclosure-requests")
def review_queue(
    offset: int = Query(0, ge=0),
    limit: int = Query(25, ge=1, le=100),
    db: Session = Depends(get_db),
    actor=Depends(admin),
):
    q = db.query(Request)
    return {
        "items": [
            request_out(r, db)
            for r in q.order_by(Request.id.desc()).offset(offset).limit(limit).all()
        ],
        "total": q.count(),
        "offset": offset,
        "limit": limit,
    }


class ReviewIn(BaseModel):
    model_config = {"str_strip_whitespace": True}
    action: Literal["APPROVE", "REJECT", "REVOKE"]
    fields: list[str] = Field(default_factory=list, max_length=50)
    reason: str = Field(min_length=10, max_length=4000)
    event_start: Optional[datetime] = None
    event_end: Optional[datetime] = None
    expires_at: Optional[datetime] = None
    note_ids: list[int] = Field(default_factory=list, max_length=500)
    timeline_ids: list[int] = Field(default_factory=list, max_length=500)
    review_ids: list[int] = Field(default_factory=list, max_length=500)
    redact_terms: list[str] = Field(default_factory=list, max_length=100)
    preview_sha256: Optional[str] = Field(default=None, pattern="^[0-9a-f]{64}$")


def scrub(text, terms):
    for term in terms:
        if term:
            text = text.replace(term, "[redacted]")
    return text


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


RELATIONSHIP_BLOCKERS = {
    "REVIEW_NEEDED": "Independently review the vessel relationship before approving restricted data. "
                     "Automatic acceptance permits aggregates only.",
    "OUT_OF_PERIOD": "The approved relationship does not cover the dates being released. "
                     "Correct the dates here, or correct the relationship period in Company Review.",
    "WINDOW": "The dates selected do not overlap this port call. Choose dates inside it.",
    "NONE": "No matching vessel relationship. The company must declare this vessel and give evidence, "
            "and a Super Admin must approve it in Company Review, before restricted data can be released.",
    "CALL": "The relationship is approved, but it does not reach this port call. Check the relationship's start "
            "and end in Company Review against the arrival and departure of this call.",
}


def relationship_blocker(db, row, state, start, end):
    """The reason, then exactly which company, vessel and dates an approval has to match."""
    if state not in RELATIONSHIP_BLOCKERS:
        return None
    call, start, end = relationship_window(db, row, start, end)
    text = RELATIONSHIP_BLOCKERS[state]
    if state == "WINDOW":
        return text
    company = db.get(ShippingCompany, row.company_id).legal_name
    text += (f" Needed: {company}, {call.vessel_name} (IMO {call.imo_number or 'not recorded'}), "
             f"{start:%d %b %Y} to {end:%d %b %Y}.")
    if state == "NONE":
        others = db.query(VesselRoleClaim.declared_vessel_name, VesselRoleClaim.imo_number).filter(
            VesselRoleClaim.company_id == row.company_id, VesselRoleClaim.status == "APPROVED",
            VesselRoleClaim.revoked_at.is_(None)).distinct().limit(10).all()
        if others:
            text += " Approved for this company now: " + "; ".join(
                f"{name or 'unnamed vessel'} (IMO {imo or 'not recorded'})" for name, imo in others) + "."
    return text


def relationship_window(db, row, start, end):
    """The period an approved relationship has to touch, and the vessel it is for."""
    call = db.get(VesselCall, row.vessel_call_id)
    if row.source_kind == "CASE":
        escalation = db.get(Escalation, row.source_id)
        at = case_time(case_source(db, escalation.source_kind, escalation.source_id))
        return call, at, at + timedelta(microseconds=1)
    # An open call has no end yet. Using the clock here gave each preview a new end, so approval never matched it.
    return call, max(start, aware(call.started_at)), min(end, aware(call.ended_at)) if call.ended_at else end


def company_claims(db, row, call):
    from app.services.company_fleet_identity import claim_matches_vessel
    return db.query(VesselRoleClaim).filter(
        VesselRoleClaim.company_id == row.company_id, claim_matches_vessel(call.vessel_id))


def overlapping(query, start, end):
    return query.filter(VesselRoleClaim.effective_start < end,
                        or_(VesselRoleClaim.effective_end.is_(None), VesselRoleClaim.effective_end > start))


def relationship_state(db, row, start, end):
    call, start, end = relationship_window(db, row, start, end)
    if start >= end:
        return "WINDOW"
    live = company_claims(db, row, call).filter(VesselRoleClaim.revoked_at.is_(None))
    approved = live.filter(VesselRoleClaim.status == "APPROVED")
    if overlapping(approved, start, end).first():
        if row.source_kind == "CALL":
            try:
                selected_call(db, row.company_id, row.vessel_call_id)
            except HTTPException:
                return "CALL"
        return "APPROVED"
    if overlapping(live.filter(VesselRoleClaim.status.in_(REVIEWABLE)), start, end).first():
        return "REVIEW_NEEDED"
    return "OUT_OF_PERIOD" if approved.first() else "NONE"


def scope_for(db, row, body):
    if not set(body.fields) <= set(row.fields):
        raise HTTPException(422, "Approval cannot add fields that were not requested.")
    start = body.event_start or row.event_start
    end = body.event_end or row.event_end
    if (
        start.tzinfo is None
        or end.tzinfo is None
        or not aware(row.event_start) <= start < end <= aware(row.event_end)
    ):
        raise HTTPException(
            422, "Approval must stay inside the requested event window."
        )
    expiry = body.expires_at or now() + timedelta(days=7)
    if row.source_kind == "CALL":
        state = relationship_state(db, row, start, end)
        if state != "APPROVED":
            raise HTTPException(422, relationship_blocker(db, row, state, start, end))
        _, start, end = relationship_window(db, row, start, end)
        selected_call(db, row.company_id, row.vessel_call_id)
    if expiry.tzinfo is None or not now() < expiry <= now() + timedelta(days=7):
        raise HTTPException(422, "Access must expire within seven days.")
    if any(len(t) > 1000 for t in body.redact_terms):
        raise HTTPException(422, "A redaction term is too long.")
    scope = {
        "fields": sorted(set(body.fields)),
        "event_start": start.isoformat(),
        "event_end": end.isoformat(),
        "redact_terms": body.redact_terms,
        "notes": {},
        "timeline": {},
        "reviews": {},
    }
    if row.source_kind == "CASE":
        if body.review_ids:
            raise HTTPException(422, "Case requests cannot release unrelated reviews.")
        e, s, c = escalation_for(db, row.company_id, row.source_id)
        for group, ids in [("notes", body.note_ids), ("timeline", body.timeline_ids)]:
            if ids and group not in body.fields:
                raise HTTPException(
                    422, "Selected items require approval of their field group."
                )
            query, model = case_items(db, s, group)
            items = {i.id: i for i in query.filter(model.id.in_(ids))}
            if not set(ids) <= set(items):
                raise HTTPException(422, "An item does not belong to this case.")
            for item_id in ids:
                item = items[item_id]
                text = (
                    item.note
                    if group == "notes"
                    else (item.label or "") + "\n" + (item.detail or "")
                )
                scope[group][str(item_id)] = {
                    "hash": digest(text),
                    "text": scrub(text, body.redact_terms),
                }
    elif body.note_ids or body.timeline_ids:
        raise HTTPException(422, "Operational requests cannot release case notes.")
    if row.source_kind == "CALL" and body.review_ids:
        if not any(f.startswith("reviews.") for f in body.fields):
            raise HTTPException(422, "Select at least one review field.")
        reviews = {
            r.id: r
            for r in review_query(db, row, start, end).filter(
                BookingReview.id.in_(body.review_ids)
            )
        }
        if not set(body.review_ids) <= set(reviews):
            raise HTTPException(
                422, "A review is outside this call, time window or company tenure."
            )
        scope["reviews"] = {
            str(i): digest(review_signature(r)) for i, r in reviews.items()
        }
    if row.source_kind == "CALL" and any(f.startswith("rides.") for f in body.fields):
        scope["rides"] = reviewed_rides(db, row, scope)
    initial = permitted_data(db, row, scope)
    scope["approved_values"] = {
        k: v
        for k, v in initial.items()
        if k
        not in (
            "timeline",
            "notes",
            "rides",
            "reviews",
            "case.status",
            "case.resolved_at",
        )
    }
    return scope, expiry


def review_query(db, row, start, end):
    call = selected_call(db, row.company_id, row.vessel_call_id)
    query = (
        db.query(BookingReview)
        .join(CabBooking, CabBooking.id == BookingReview.booking_id)
        .filter(
            CabBooking.vessel_call_id == call.id,
            CabBooking.vessel_id == call.vessel_id,
            resolved_origin(CabBooking),
            BookingReview.created_at >= start,
            BookingReview.created_at < end,
        )
    )
    return tenure_scoped(
        db,
        query,
        company_id=row.company_id,
        vessel_column=CabBooking.vessel_id,
        occurred_column=BookingReview.created_at,
    )


def review_signature(review):
    return repr(
        (
            review.review_text,
            review.rating,
            review.review_type,
            aware(review.created_at).isoformat(),
        )
    )


def reviewed_rides(db, row, scope):
    start = datetime.fromisoformat(scope["event_start"])
    end = datetime.fromisoformat(scope["event_end"])
    call = selected_call(db, row.company_id, row.source_id)
    query = booking_query(db, row.company_id, call, CabBooking.created_at).filter(
        CabBooking.created_at >= start, CabBooking.created_at < end
    )
    if "rides" in scope:
        query = query.filter(CabBooking.id.in_([int(i) for i in scope["rides"]]))
    names = {
        "rides.reference": "booking_id",
        "rides.pickup": "pickup_address",
        "rides.destination": "drop_address",
        "rides.status": "status",
        "rides.started_at": "trip_started_at",
        "rides.completed_at": "trip_completed_at",
    }
    result = {}
    for booking in query.order_by(CabBooking.id):
        values = {}
        for field in scope["fields"]:
            if field not in names:
                continue
            value = getattr(booking, names[field])
            if isinstance(value, datetime) and not (start <= aware(value) < end and covering_claim(
                db, company_id=row.company_id, vessel_id=call.vessel_id, occurred_at=value
            )):
                value = None
            values[field.split(".")[1]] = scalar(value)
        result[str(booking.id)] = values
    return result


def permitted_data(db, row, scope):
    start = datetime.fromisoformat(scope["event_start"])
    end = datetime.fromisoformat(scope["event_end"])
    fields = set(scope["fields"])
    data = {}
    if row.source_kind == "CALL":
        call = selected_call(db, row.company_id, row.source_id)
        if any(f.startswith("rides.") for f in fields):
            # PD-11 Option A: release only reviewed ride IDs with their reviewed values.
            # Current tenure/call scope decides which of them are still visible.
            approved = scope.get("rides", {})
            current = reviewed_rides(db, row, scope) if approved else {}

            def covered(name, value):
                if name not in ("started_at", "completed_at") or value is None:
                    return value
                return value if covering_claim(
                    db, company_id=row.company_id, vessel_id=call.vessel_id,
                    occurred_at=datetime.fromisoformat(value),
                ) else None

            data["rides"] = [
                {name: covered(name, value) for name, value in approved[key].items()}
                for key in current
            ]
        if any(f.startswith("reviews.") for f in fields):
            data["reviews"] = []
            approved_reviews = scope.get("reviews", {})
            if approved_reviews:
                for review in review_query(db, row, start, end).filter(
                    BookingReview.id.in_([int(i) for i in approved_reviews])
                ):
                    if approved_reviews[str(review.id)] != digest(
                        review_signature(review)
                    ):
                        continue
                    values = {
                        "reviews.text": review.review_text,
                        "reviews.rating": review.rating,
                        "reviews.type": review.review_type,
                        "reviews.created_at": review.created_at,
                    }
                    data["reviews"].append(
                        {
                            key.split(".")[1]: scalar(value)
                            for key, value in values.items()
                            if key in fields
                        }
                    )
    else:
        escalation, source, call = escalation_for(db, row.company_id, row.source_id)
        case_at = case_time(source)
        if not start <= case_at < end:
            raise HTTPException(403, "The case is outside the approved event window.")
        values = {
            "case.title": getattr(source, "title", "SOS alert"),
            "case.description": getattr(source, "description", None),
            "case.category": getattr(source, "category", None),
            "case.severity": getattr(source, "severity", None),
            "case.status": source.status,
            "case.reported_at": source.created_at,
            "case.resolved_at": getattr(source, "resolved_at", None)
            or getattr(source, "closed_at", None),
            "vessel.name": call.vessel_name,
            "vessel.imo": call.imo_number,
            "port.name": call.port_name,
            "call.eta": call.eta,
            "call.etd": call.etd,
            "location.latitude": getattr(source, "lat", None),
            "location.longitude": getattr(source, "lng", None),
        }
        assignment = (
            db.get(CrewAssignment, source.crew_assignment_id)
            if source.crew_assignment_id
            else None
        )
        profile = (
            db.get(CrewProfile, source.crew_profile_id)
            if source.crew_profile_id
            else None
        )
        values.update(
            {
                "crew.name": (
                    assignment.crew_name
                    if assignment
                    else profile.full_name if profile else None
                ),
                "crew.rank": (
                    assignment.rank if assignment else profile.rank if profile else None
                ),
                "crew.nationality": (
                    assignment.nationality
                    if assignment
                    else profile.nationality if profile else None
                ),
            }
        )
        user = db.get(User, profile.user_id) if profile else None
        values["crew.phone"] = user.mobile_number if user else None
        booking = (
            db.query(CabBooking).filter_by(booking_id=source.trip_id).first()
            if source.trip_id
            else None
        )
        if booking and booking.vessel_call_id == call.id:
            values.update(
                {
                    "trip.reference": booking.booking_id,
                    "trip.driver": booking.driver_name,
                    "trip.vehicle": booking.vehicle_name,
                }
            )
        data = {
            key: (
                scrub(str(scalar(value)), scope.get("redact_terms", []))
                if isinstance(scalar(value), str)
                else scalar(value)
            )
            for key, value in values.items()
            if key in fields
        }
        for group in ("notes", "timeline"):
            if group not in fields:
                continue
            items = []
            query, model = case_items(db, source, group)
            approved_ids = [int(i) for i in scope[group]]
            if group == "notes":
                query = query.filter(model.id.in_(approved_ids))
            else:
                query = query.filter(
                    or_(
                        model.id.in_(approved_ids),
                        and_(
                            model.source == "system",
                            func.lower(model.event_type).in_(SAFE_LIFECYCLE_EVENTS),
                        ),
                    )
                )
            timestamp = model.created_at if group == "notes" else model.event_time
            query = query.filter(timestamp >= start, timestamp < end)
            query = tenure_scoped(
                db,
                query,
                company_id=row.company_id,
                vessel_column=literal(call.vessel_id),
                occurred_column=timestamp,
            )
            for item in query.yield_per(500):
                at = aware(item.created_at if group == "notes" else item.event_time)
                if not start <= at < end or not covering_claim(
                    db,
                    company_id=row.company_id,
                    vessel_id=call.vessel_id,
                    occurred_at=at,
                ):
                    continue
                text = (
                    item.note
                    if group == "notes"
                    else (item.label or "") + "\n" + (item.detail or "")
                )
                approved = scope[group].get(str(item.id))
                if approved and approved["hash"] == digest(text):
                    items.append(
                        {"id": item.id, "at": at.isoformat(), "text": approved["text"]}
                    )
                elif (
                    group == "timeline"
                    and item.source == "system"
                    and item.event_type.lower() in SAFE_LIFECYCLE_EVENTS
                ):
                    items.append(
                        {
                            "id": item.id,
                            "at": at.isoformat(),
                            "text": item.event_type.replace("_", " ").capitalize(),
                        }
                    )
            data[group] = sorted(items, key=lambda i: (i["at"], i["id"]))
    data.update(scope.get("approved_values", {}))

    def redact(value):
        if isinstance(value, str):
            return scrub(value, scope.get("redact_terms", []))
        if isinstance(value, list):
            return [redact(v) for v in value]
        if isinstance(value, dict):
            return {k: redact(v) for k, v in value.items()}
        return value

    return redact(data)


def preview_hash(scope, data):
    return digest(
        json.dumps(jsonable_encoder({"scope": scope, "data": data}), sort_keys=True)
    )


@admin_router.post("/disclosure-requests/{request_id}/preview")
def preview(
    request_id: int, body: ReviewIn, db: Session = Depends(get_db), actor=Depends(admin)
):
    row = db.get(Request, request_id)
    if row is None:
        raise HTTPException(404, "Request not found.")
    scope, expiry = scope_for(db, row, body)
    data = permitted_data(db, row, scope)
    return {
        "fields": scope["fields"],
        "expires_at": expiry,
        "data": data,
        "preview_sha256": preview_hash(scope, data),
    }


@admin_router.post("/disclosure-requests/{request_id}/decision")
def decide(
    request_id: int, body: ReviewIn, db: Session = Depends(get_db), actor=Depends(admin)
):
    row = db.query(Request).filter_by(id=request_id).with_for_update().first()
    if row is None:
        raise HTTPException(404, "Request not found.")
    if body.action == "REVOKE":
        if row.status not in ("APPROVED", "PARTIALLY_APPROVED"):
            raise HTTPException(409, "No active approval can be revoked.")
        row.revoked_at = now()
        row.status = "REVOKED"
    elif row.status != "REQUESTED":
        raise HTTPException(409, "This request was already decided.")
    elif body.action == "REJECT":
        row.status = "REJECTED"
    else:
        if not body.fields:
            raise HTTPException(422, "Approve at least one field.")
        scope, expiry = scope_for(db, row, body)
        data = permitted_data(db, row, scope)
        if not body.preview_sha256 or body.preview_sha256 != preview_hash(scope, data):
            raise HTTPException(
                409,
                "Preview the current company view before approval. The source or review scope has changed.",
            )
        row.approved_scope = scope
        row.access_expires_at = expiry
        row.status = (
            "APPROVED" if set(body.fields) == set(row.fields) else "PARTIALLY_APPROVED"
        )
    row.decision_reason = body.reason
    row.decided_by_user_id = actor.id
    audit(
        db,
        actor,
        row.company_id,
        row.id,
        "disclosure_" + row.status.lower(),
        {"fields": (row.approved_scope or {}).get("fields", [])},
    )
    db.commit()
    return request_out(row)


@company_router.get("/disclosure-requests/{request_id}/data")
def read(
    request_id: int,
    format: Literal["json", "pdf"] = "json",
    db: Session = Depends(get_db),
    context=Depends(current_company_member),
    actor=Depends(get_current_user),
):
    company, _ = context
    row = db.query(Request).filter_by(id=request_id, company_id=company.id).first()
    if row is None:
        raise HTTPException(404, "Request not found.")
    if request_out(row)["status"] not in ("APPROVED", "PARTIALLY_APPROVED"):
        raise HTTPException(
            403, "Approved access is expired, revoked or not available."
        )
    data = permitted_data(db, row, row.approved_scope)
    if row.source_kind == "CASE":
        _, _, source_call = escalation_for(db, company.id, row.source_id)
    else:
        source_call = selected_call(db, company.id, row.source_id)
    port_zone = strict_port_timezone(db, port_id=source_call.port_id, port_name=source_call.port_name)
    generated = now().isoformat()
    # Render before auditing so a download is recorded only when bytes exist.
    try:
        pdf = render(
            "Approved case information",
            company.legal_name,
            [(k, v) for k, v in data.items()],
            f"Generated {generated} · Request {row.id}",
            port_timezone=port_zone,
        ) if format == "pdf" else None
    except Exception:
        # F13-04: record the attempt that produced no file, never a download.
        db.rollback()
        audit(db, actor, company.id, row.id, "disclosure_download_failed",
              {"fields": row.approved_scope["fields"]})
        db.commit()
        raise HTTPException(500, "The PDF could not be produced. Try again.") from None
    audit(
        db,
        actor,
        company.id,
        row.id,
        "disclosure_downloaded" if format == "pdf" else "disclosure_viewed",
        {"fields": row.approved_scope["fields"]},
    )
    db.commit()
    if format == "pdf":
        return Response(
            pdf,
            media_type="application/pdf",
            headers={
                "Content-Disposition": f'attachment; filename="approved-information-{row.id}.pdf"',
                "Cache-Control": "no-store",
            },
        )
    return JSONResponse(
        jsonable_encoder(
            {
                "request_id": row.id,
                "port_timezone": port_zone,
                "request": request_out(row, db),
                "generated_at": generated,
                "expires_at": row.access_expires_at,
                "fields": row.approved_scope["fields"],
                "data": data,
            }
        ),
        headers={"Cache-Control": "private, no-store"},
    )


@admin_router.get("/disclosure-requests/{request_id}/relationship")
def relationship(
    request_id: int, event_start: Optional[datetime] = None, event_end: Optional[datetime] = None,
    db: Session = Depends(get_db), actor=Depends(admin),
):
    """What stands between this company and this vessel. Reading it changes nothing."""
    from app.api.v1.routes_company_review import _overlap_query

    row = db.get(Request, request_id)
    if row is None:
        raise HTTPException(404, "Request not found.")
    if any(value is not None and value.tzinfo is None for value in (event_start, event_end)):
        raise HTTPException(422, "Use dates with time zones.")
    start, end = event_start or aware(row.event_start), event_end or aware(row.event_end)
    state = relationship_state(db, row, start, end)
    blocker = relationship_blocker(db, row, state, start, end)
    call, start, end = relationship_window(db, row, start, end)
    claims = company_claims(db, row, call)
    in_period = {id for id, in overlapping(claims.with_entities(VesselRoleClaim.id), start, end)} if start < end else set()
    items = []
    for claim in claims.order_by(VesselRoleClaim.effective_start.desc(), VesselRoleClaim.id.desc()).limit(50):
        reviewable = claim.status in REVIEWABLE and claim.revoked_at is None
        conflicts = _overlap_query(db, claim).join(
            ShippingCompany, ShippingCompany.id == VesselRoleClaim.company_id
        ).with_entities(VesselRoleClaim.id, ShippingCompany.legal_name, VesselRoleClaim.status,
                        VesselRoleClaim.effective_start, VesselRoleClaim.effective_end
        ).order_by(VesselRoleClaim.id).limit(20) if reviewable else []
        items.append({
            "id": claim.id, "role": claim.role, "status": "REVOKED" if claim.revoked_at and claim.status == "APPROVED" else claim.status,
            "effective_start": claim.effective_start, "effective_end": claim.effective_end,
            "evidence_type": claim.evidence_type, "evidence_reference": claim.evidence_reference,
            "review_note": claim.review_reason, "covers_dates": claim.id in in_period, "can_review": reviewable and claim.id in in_period,
            "conflicts": [dict(zip(("id", "company_name", "status", "effective_start", "effective_end"), conflict)) for conflict in conflicts],
        })
    return {"state": state, "blocker": blocker, "claims": items}


@admin_router.get("/disclosure-requests/{request_id}/source")
def review_source(request_id: int, db: Session = Depends(get_db), actor=Depends(admin)):
    row = db.get(Request, request_id)
    if row is None:
        raise HTTPException(404, "Request not found.")
    result = {
        "request": request_out(row, db),
        "notes": [],
        "timeline": [],
        "reviews": [],
    }
    if row.source_kind == "CALL":
        result["reviews"] = [
            {
                "id": r.id,
                "text": r.review_text or "No comment",
                "rating": r.rating,
                "type": r.review_type,
                "at": r.created_at,
            }
            for r in review_query(db, row, row.event_start, row.event_end)
            .order_by(BookingReview.id)
            .limit(501)
        ]
        if len(result["reviews"]) > 500:
            raise HTTPException(
                422, "Narrow the event window to review at most 500 source reviews."
            )
    if row.source_kind == "CASE":
        _, source, _ = escalation_for(db, row.company_id, row.source_id)
        for group in ("notes", "timeline"):
            query, model = case_items(db, source, group)
            timestamp = model.created_at if group == "notes" else model.event_time
            query = query.filter(
                timestamp >= row.event_start, timestamp < row.event_end
            ).order_by(timestamp, model.id)
            items = query.limit(501).all()
            if len(items) > 500:
                raise HTTPException(
                    422,
                    "Narrow the requested event window to at most 500 source items per group.",
                )
            result[group] = [
                {
                    "id": i.id,
                    "text": (
                        i.note
                        if group == "notes"
                        else (i.label or "") + "\n" + (i.detail or "")
                    ),
                    "at": getattr(
                        i, "created_at" if group == "notes" else "event_time"
                    ),
                }
                for i in items
            ]
    return result
