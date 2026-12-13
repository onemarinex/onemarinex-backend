from app.services.collection_pages import page_all
from datetime import datetime, timezone
from typing import Optional, List, Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.api.v1.routes_auth import get_current_user
from app.db.models.crew_sos import CrewSos, CrewSosNote, CrewSosTimelineEvent
from app.db.models.crew_profile import CrewProfile
from app.services.sos_delivery_store import retry_not_sent, stop_pending, summary as delivery_summary
from app.services.port_time import strict_port_timezone
from app.db.models.user import User
from app.db.session import get_db

router = APIRouter()


class SosStatusUpdateIn(BaseModel):
    status: str
    status_version: int = Field(gt=0)
    resolution_summary: Optional[str] = Field(default=None, max_length=2000)


class SosStatusOut(BaseModel):
    id: int
    status: str
    status_version: int

    class Config:
        from_attributes = True


class SosAdminOut(BaseModel):
    id: int
    status: str
    status_version: int
    port_name: Optional[str] = None
    vessel: Optional[str] = None
    lat: Optional[float] = None
    lng: Optional[float] = None
    created_at: datetime
    crew_name: Optional[str] = None
    crew_email: Optional[str] = None
    sos_email: Optional[str] = None
    crew_phone: Optional[str] = None
    trip_id: Optional[str] = None

    class Config:
        from_attributes = True


def _active_agent_id(db: Session, user_id: int):
    from app.db.models.agent_profile import AgentProfile

    return db.query(AgentProfile.id).filter(
        AgentProfile.user_id == user_id,
        func.lower(func.trim(AgentProfile.status)) == "active",
    ).scalar()


def _event(sos: CrewSos, current_user, **fields) -> CrewSosTimelineEvent:
    """A timeline row stamped with the authenticated actor and case revision (SOS-27)."""
    fields.setdefault("source", "system")
    return CrewSosTimelineEvent(
        sos_id=sos.id, actor_name=getattr(current_user, "name", None),
        actor_user_id=getattr(current_user, "id", None), actor_role=getattr(current_user, "role", None),
        status_version=sos.status_version, **fields,
    )


def _stale(sos: CrewSos) -> HTTPException:
    # D08-CLOSE: a rejected stale write reports the current authoritative state.
    return HTTPException(
        status_code=409, detail="SOS status changed. Refresh before trying again.",
        headers={"X-SOS-Status": sos.status, "X-SOS-Status-Version": str(sos.status_version)},
    )


def _agent_may_handle(db: Session, current_user, sos: CrewSos) -> bool:
    if current_user.role == "superadmin":
        return True
    agent_profile_id = _active_agent_id(db, current_user.id)
    # An unresolved historical row has no provable agent owner. It remains
    # available to superadmin for reconciliation, but must never follow the
    # crew member's current manifest into an agency dashboard.
    return agent_profile_id is not None and sos.agency_id == agent_profile_id


@router.get("/admin", response_model=List[SosAdminOut])
def list_sos_requests(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    port_id: Optional[int] = None,
):
    if current_user.role not in {"superadmin", "agent"}:
        raise HTTPException(status_code=403, detail="Only superadmins or agents can view SOS")

    if current_user.role == "agent":
        agent_profile_id = _active_agent_id(db, current_user.id)
        if agent_profile_id is None:
            return []
        sos_list = page_all(
            db.query(CrewSos)
            .filter(CrewSos.agency_id == agent_profile_id)
            .order_by(CrewSos.created_at.desc()),
            collection="routes_sos.list_sos_requests.0",
            label="Sos requests",
        )
    else:
        sos_list = page_all(
            db.query(CrewSos).order_by(CrewSos.created_at.desc()),
            collection="routes_sos.list_sos_requests.1",
            label="Sos requests",
        )

    if port_id is not None:
        sos_list = [sos for sos in sos_list if sos.port_id == port_id]

    port_clocks = {key: strict_port_timezone(db, port_id=key[0], port_name=key[1]) for key in {(s.port_id, s.port_name) for s in sos_list}}
    return [
        {
            "id": sos.id,
            "status": sos.status,
            "status_version": sos.status_version,
            "port_name": sos.port_name,
            "port_timezone": port_clocks[(sos.port_id, sos.port_name)],
            "vessel": sos.vessel,
            "lat": sos.lat,
            "lng": sos.lng,
            "created_at": sos.created_at,
            "crew_name": sos.crew_profile.full_name if sos.crew_profile else None,
            "crew_email": (
                sos.crew_email or (sos.user.email if sos.user else None)
                if current_user.role == "superadmin"
                else None
            ),
            "sos_email": sos.sos_email if current_user.role == "superadmin" else None,
            "crew_phone": sos.user.mobile_number if sos.user else None,
            "trip_id": sos.trip_id,
        }
        for sos in sos_list
    ]


class SosTimelineEventOut(BaseModel):
    event: str
    label: str
    time: Optional[datetime] = None
    done: bool
    # Derived lifecycle rows have no id and are never editable. Rows an agent
    # added carry their id so the screen can offer edit and delete on exactly
    # those, and the audit trail stays untouchable.
    id: Optional[int] = None
    source: str = "system"
    detail: Optional[str] = None
    actor_name: Optional[str] = None
    editable: bool = False


class SosTimelineOut(BaseModel):
    id: int
    status: str
    status_version: int
    delivery_summary: Optional[dict] = None
    crew_name: Optional[str] = None
    crew_email: Optional[str] = None
    sos_email: Optional[str] = None
    crew_phone: Optional[str] = None
    trip_id: Optional[str] = None
    # TZ-01: the SOS port's own clock; viewers never format with a global zone.
    port_timezone: Optional[str] = None
    port_name: Optional[str] = None
    vessel: Optional[str] = None
    lat: Optional[float] = None
    lng: Optional[float] = None
    events: List[SosTimelineEventOut]
    timeline: List[dict] = Field(default_factory=list)
    notes: List[dict] = Field(default_factory=list)
    vessel_details: Optional[dict] = None
    crew_details: Optional[dict] = None
    trip: Optional[dict] = None


class SosCustomUpdateIn(BaseModel):
    label: str
    detail: Optional[str] = None


class SosNoteIn(BaseModel):
    note: str


@router.get("/{sos_id}/delivery-status")
def get_sos_delivery_status(
    sos_id: int,
    response: Response,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    sos = db.query(CrewSos).filter(CrewSos.id == sos_id).first()
    allowed = sos is not None and (
        (current_user.role == "crew" and sos.user_id == current_user.id)
        or (current_user.role in {"superadmin", "agent"} and _agent_may_handle(db, current_user, sos))
    )
    if not allowed:
        raise HTTPException(status_code=404, detail="SOS request not found")
    response.headers["Cache-Control"] = "no-store"
    return delivery_summary(db, sos_id, include_items=current_user.role == "superadmin")


@router.post("/{sos_id}/deliveries/{delivery_id}/retry", status_code=204)
def retry_sos_delivery(
    sos_id: int,
    delivery_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if current_user.role != "superadmin":
        raise HTTPException(status_code=403, detail="Only superadmins can retry alerts")
    from app.db.models.sos_delivery import SosDelivery
    sos = db.query(CrewSos).filter(CrewSos.id == sos_id).with_for_update().first()
    if not sos:
        raise HTTPException(status_code=404, detail="SOS request not found")
    if sos.status not in {"ACTIVE", "ACKNOWLEDGED"}:
        raise HTTPException(status_code=409, detail="This SOS is no longer active")
    delivery = db.query(SosDelivery).filter(SosDelivery.id == delivery_id, SosDelivery.sos_id == sos_id).first()
    if not delivery:
        raise HTTPException(status_code=404, detail="Alert record not found")
    if not retry_not_sent(db, delivery_id):
        raise HTTPException(status_code=409, detail="This alert cannot be retried without checking its result")
    db.add(_event(sos, current_user, event_type="DELIVERY_RETRY",
                  label="Alert retry requested", detail=f"Delivery record {delivery_id}"))
    db.commit()
    return Response(status_code=204)


class ProviderResultIn(BaseModel):
    result: Literal["ACCEPTED", "NOT_SENT"]
    reference: str = Field(min_length=1, max_length=255, pattern=r"^[a-zA-Z0-9._:+/=@<>-]+$")


@router.post("/{sos_id}/deliveries/{delivery_id}/confirm-result", status_code=204)
def record_provider_result(
    sos_id: int, delivery_id: int, body: ProviderResultIn,
    db: Session = Depends(get_db), current_user: User = Depends(get_current_user),
):
    from app.db.models.sos_delivery import SosDelivery

    if current_user.role != "superadmin":
        raise HTTPException(403, "Only a superadmin can confirm a provider result")
    case = db.query(CrewSos).filter_by(id=sos_id).with_for_update().populate_existing().first()
    if not case:
        raise HTTPException(404, "SOS request not found")
    if case.status not in {"ACTIVE", "ACKNOWLEDGED"}:
        raise HTTPException(409, "This SOS is no longer active")
    row = db.query(SosDelivery).filter_by(id=delivery_id, sos_id=sos_id).with_for_update().populate_existing().first()
    if not row:
        raise HTTPException(404, "Alert record not found")
    if row.status == body.result and row.provider_reference == body.reference:
        return Response(status_code=204)
    if row.status != "UNKNOWN":
        raise HTTPException(409, "Only an unknown result can be confirmed")
    row.status = body.result
    row.outcome_code = "MANUALLY_CONFIRMED_" + body.result
    row.provider_reference = body.reference
    row.finished_at = datetime.now(timezone.utc)
    db.add(_event(case, current_user, event_type="DELIVERY_RECONCILED",
                  label=f"Provider result confirmed: {body.result}", detail=f"Delivery {row.id}, reviewed by user {current_user.id}"))
    db.commit()
    return Response(status_code=204)


@router.get("/{sos_id}/timeline", response_model=SosTimelineOut)
def get_sos_timeline(
    sos_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    port_id: Optional[int] = None,
):
    """Ordered timeline of an SOS request's lifecycle for the admin view."""
    if current_user.role not in {"superadmin", "agent"}:
        raise HTTPException(status_code=403, detail="Only superadmins or agents can view SOS")

    sos = db.query(CrewSos).filter(CrewSos.id == sos_id).first()
    if not sos or (port_id is not None and sos.port_id != port_id):
        raise HTTPException(status_code=404, detail="SOS request not found")

    if not _agent_may_handle(db, current_user, sos):
        # Same response as a missing record, so an agent cannot probe for other
        # agencies' SOS ids.
        raise HTTPException(status_code=404, detail="SOS request not found")

    events: List[SosTimelineEventOut] = [
        SosTimelineEventOut(
            event="TRIGGERED",
            label="SOS triggered by crew",
            time=sos.created_at,
            done=True,
        ),
        SosTimelineEventOut(
            event="ACKNOWLEDGED",
            label="Acknowledged by admin",
            time=sos.acknowledged_at,
            done=sos.acknowledged_at is not None,
        ),
    ]
    if sos.cancelled_at is not None:
        events.append(SosTimelineEventOut(
            event="CANCELLED",
            label="Cancelled by crew",
            time=sos.cancelled_at,
            done=True,
        ))
    else:
        events.append(SosTimelineEventOut(
            event="CLOSED",
            label="Resolved & closed",
            time=sos.closed_at,
            done=sos.closed_at is not None,
        ))

    from app.db.models.vessel import Vessel
    from app.db.models.crew_assignment import CrewAssignment
    from app.db.models.vessel_call import VesselCall
    from app.services.historical_context import vessel_call_context
    from app.services.operations_context import booking_context, find_booking, vessel_context

    vessel = None
    vessel_call = (
        db.query(VesselCall).filter(VesselCall.id == sos.vessel_call_id).first()
        if sos.vessel_call_id
        else None
    )
    if vessel_call is None and sos.vessel_id:
        vessel = db.query(Vessel).filter(Vessel.id == sos.vessel_id).first()
    if vessel_call is None and vessel is None and sos.vessel:
        vessel = db.query(Vessel).filter(Vessel.name == sos.vessel).first()
    booking = find_booking(db, sos.trip_id, booking_id=sos.cab_booking_id)
    assignment = (
        db.query(CrewAssignment).filter(
            CrewAssignment.id == sos.crew_assignment_id
        ).first()
        if sos.crew_assignment_id else None
    )

    persisted_timeline = page_all(
        db.query(CrewSosTimelineEvent)
        .filter(CrewSosTimelineEvent.sos_id == sos.id)
        .order_by(CrewSosTimelineEvent.event_time.asc(), CrewSosTimelineEvent.id.asc()),
        collection="routes_sos.get_sos_timeline.0",
        label="Sos timeline",
    )
    timeline = [
        {
            "id": item.id,
            "source": item.source,
            "event_type": item.event_type,
            "label": item.label,
            "detail": item.detail,
            "actor_name": item.actor_name,
            "event_time": item.event_time,
            "editable": (
                (item.source or "system") in {"agent", "superadmin"}
                and (
                    current_user.role == "superadmin"
                    or (item.source or "system") == "agent"
                )
            ),
        }
        for item in persisted_timeline
    ]
    if not timeline:
        # Legacy SOS rows predate the event table. Preserve their real stamps
        # instead of manufacturing new times during migration.
        timeline = [
            {
                "id": None, "source": "system", "event_type": item.event,
                "label": item.label, "detail": None, "actor_name": None,
                "event_time": item.time,
            }
            for item in events if item.time is not None
        ]
    notes = page_all(
        db.query(CrewSosNote)
        .filter(CrewSosNote.sos_id == sos.id)
        .order_by(CrewSosNote.created_at.asc(), CrewSosNote.id.asc()),
        collection="routes_sos.get_sos_timeline.1",
        label="Sos timeline",
    )

    return SosTimelineOut(
        id=sos.id,
        status=sos.status,
        status_version=sos.status_version,
        delivery_summary=delivery_summary(db, sos.id, include_items=current_user.role == "superadmin"),
        crew_name=sos.crew_profile.full_name if sos.crew_profile else None,
        crew_email=(
            sos.crew_email or (sos.user.email if sos.user else None)
            if current_user.role == "superadmin"
            else None
        ),
        sos_email=sos.sos_email if current_user.role == "superadmin" else None,
        crew_phone=sos.user.mobile_number if sos.user else None,
        trip_id=sos.trip_id,
        port_name=sos.port_name,
        port_timezone=strict_port_timezone(db, port_id=sos.port_id, port_name=sos.port_name),
        vessel=sos.vessel,
        lat=sos.lat,
        lng=sos.lng,
        events=events,
        timeline=timeline,
        notes=[{
            "id": note.id, "author_name": note.author_name,
            "note": note.note, "created_at": note.created_at,
            "last_edited_by_user_id": note.last_edited_by_user_id,
            "edited_at": note.edited_at,
        } for note in notes],
        vessel_details=(
            vessel_call_context(vessel_call, fallback_port=sos.port_name)
            if vessel_call
            else vessel_context(vessel, port_name=sos.port_name)
        ),
        crew_details={
            "name": assignment.crew_name if assignment else (
                sos.crew_profile.full_name if sos.crew_profile else None
            ),
            "rank": assignment.rank if assignment else (
                sos.crew_profile.rank if sos.crew_profile else None
            ),
            "nationality": assignment.nationality if assignment else (
                sos.crew_profile.nationality if sos.crew_profile else None
            ),
            "phone": sos.user.mobile_number if sos.user else None,
            "email": (
                sos.crew_email or (sos.user.email if sos.user else None)
                if current_user.role == "superadmin"
                else None
            ),
        },
        # As of when the SOS was raised: where the crew actually were at that
        # moment, not wherever the cab ended up afterwards.
        trip=booking_context(db, booking, as_of=sos.created_at),
    )


@router.patch("/{sos_id}/status", response_model=SosStatusOut)
def update_sos_status(
    sos_id: int,
    body: SosStatusUpdateIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if current_user.role not in {"superadmin", "agent"}:
        raise HTTPException(status_code=403, detail="Only superadmins or agents can update SOS")

    sos = db.query(CrewSos).filter(CrewSos.id == sos_id).with_for_update().populate_existing().first()
    if not sos:
        raise HTTPException(status_code=404, detail="SOS request not found")

    if not _agent_may_handle(db, current_user, sos):
        # Same response as a missing record, so an agent cannot probe for other
        # agencies' SOS ids.
        raise HTTPException(status_code=404, detail="SOS request not found")

    if body.status_version != sos.status_version:
        raise _stale(sos)

    status_value = body.status.strip().upper()
    if status_value not in {"ACTIVE", "ACKNOWLEDGED", "CLOSED", "CANCELLED"}:
        raise HTTPException(status_code=400, detail="Invalid SOS status")
    summary = (body.resolution_summary or "").strip()
    if status_value == "CLOSED" and not summary:
        raise HTTPException(status_code=422, detail="A resolution summary is required to close an SOS")

    current_status = (sos.status or "ACTIVE").upper()
    if status_value == current_status:
        return sos
    allowed = {
        "ACTIVE": {"ACKNOWLEDGED", "CLOSED", "CANCELLED"},
        "ACKNOWLEDGED": {"CLOSED", "CANCELLED"},
        "CLOSED": set(),
        "CANCELLED": set(),
    }
    if status_value not in allowed.get(current_status, set()):
        raise HTTPException(
            status_code=409, detail="This SOS alert is already in a terminal state",
            headers={"X-SOS-Status": sos.status, "X-SOS-Status-Version": str(sos.status_version)},
        )

    sos.status = status_value
    if status_value in {"CLOSED", "CANCELLED"}:
        stop_pending(db, sos.id)
    sos.status_version += 1
    now = datetime.now(timezone.utc)
    if status_value == "ACKNOWLEDGED":
        sos.acknowledged_at = now
    if status_value == "CLOSED":
        sos.closed_at = now
    if status_value == "CANCELLED":
        sos.cancelled_at = now

    labels = {
        "ACKNOWLEDGED": "Agent responding",
        "CLOSED": "SOS resolved and closed",
        "CANCELLED": "SOS cancelled",
    }
    db.add(_event(
        sos, current_user,
        event_type=status_value,
        label=labels[status_value],
        detail=summary if status_value == "CLOSED" else None,
    ))

    try:
        db.commit()
        db.refresh(sos)
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))

    return sos


@router.post("/{sos_id}/updates")
def add_sos_update(
    sos_id: int,
    body: SosCustomUpdateIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if current_user.role not in {"superadmin", "agent"}:
        raise HTTPException(status_code=403, detail="Only superadmins or agents can add updates")
    sos = db.query(CrewSos).filter(CrewSos.id == sos_id).with_for_update().populate_existing().first()
    if not sos or not _agent_may_handle(db, current_user, sos):
        raise HTTPException(status_code=404, detail="SOS request not found")
    if (sos.status or "ACTIVE").upper() in {"CLOSED", "CANCELLED"}:
        raise HTTPException(status_code=409, detail="Timeline updates are locked for a terminal SOS alert")
    label = body.label.strip()
    if not label:
        raise HTTPException(status_code=400, detail="Update label is required")
    event = _event(
        sos, current_user,
        source=current_user.role,
        event_type="UPDATE",
        label=label,
        detail=(body.detail or "").strip() or None,
    )
    db.add(event)
    db.commit()
    db.refresh(event)
    return {
        "id": event.id, "source": event.source, "event_type": event.event_type,
        "label": event.label, "detail": event.detail,
        "actor_name": event.actor_name, "event_time": event.event_time,
    }


def _audit(db: Session, current_user, sos_id: int, event_type: str, label: str, detail: str):
    """Append-only before/after record of a note or manual-entry change (SOS-28).

    Called while the case row is locked by the *_or_404 helper, so the terminal
    check and this write share one serialization boundary.
    """
    db.add(_event(db.get(CrewSos, sos_id), current_user, source="audit",
                  event_type=event_type, label=label, detail=detail))


def _entry_text(event) -> str:
    time = event.event_time.isoformat() if event.event_time else "unknown time"
    return f"[{event.event_type}] {event.label} | {event.detail or ''} | {time}"


def _sos_note_or_404(db: Session, current_user, note_id: int):
    note = db.query(CrewSosNote).filter(CrewSosNote.id == note_id).first()
    if not note:
        raise HTTPException(status_code=404, detail="SOS note not found")
    sos = db.query(CrewSos).filter(CrewSos.id == note.sos_id).with_for_update().populate_existing().first()
    if not sos or not _agent_may_handle(db, current_user, sos):
        raise HTTPException(status_code=404, detail="SOS note not found")
    if current_user.role == "agent":
        if note.author_user_id != current_user.id:
            raise HTTPException(status_code=404, detail="SOS note not found")
    if (sos.status or "ACTIVE").upper() in {"CLOSED", "CANCELLED"}:
        raise HTTPException(
            status_code=409,
            detail="Notes are locked for a terminal SOS alert",
        )
    return note


@router.patch("/notes/{note_id}")
def edit_sos_note(
    note_id: int,
    body: SosNoteIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if current_user.role not in {"superadmin", "agent"}:
        raise HTTPException(status_code=403, detail="Only superadmins or agents can edit notes")
    note = _sos_note_or_404(db, current_user, note_id)
    text_value = body.note.strip()
    if not text_value:
        raise HTTPException(status_code=400, detail="Note is required")
    before = note.note
    note.note = text_value
    note.last_edited_by_user_id = current_user.id
    _audit(db, current_user, note.sos_id, "NOTE_EDITED", "Internal note edited",
           f"Note {note.id}\nBefore: {before}\nAfter: {text_value}")
    note.edited_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(note)
    return {
        "id": note.id, "author_name": note.author_name,
        "note": note.note, "created_at": note.created_at,
        "last_edited_by_user_id": note.last_edited_by_user_id,
        "edited_at": note.edited_at,
    }


@router.delete("/notes/{note_id}")
def delete_sos_note(
    note_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if current_user.role not in {"superadmin", "agent"}:
        raise HTTPException(status_code=403, detail="Only superadmins or agents can delete notes")
    note = _sos_note_or_404(db, current_user, note_id)
    _audit(db, current_user, note.sos_id, "NOTE_DELETED", "Internal note deleted",
           f"Note {note.id} by {note.author_name or 'unknown author'}\nRemoved text: {note.note}")
    db.delete(note)
    db.commit()
    return {"deleted": True, "id": note_id}


@router.post("/{sos_id}/notes")
def add_sos_note(
    sos_id: int,
    body: SosNoteIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if current_user.role not in {"superadmin", "agent"}:
        raise HTTPException(status_code=403, detail="Only superadmins or agents can add notes")
    sos = db.query(CrewSos).filter(CrewSos.id == sos_id).with_for_update().populate_existing().first()
    if not sos or not _agent_may_handle(db, current_user, sos):
        raise HTTPException(status_code=404, detail="SOS request not found")
    if (sos.status or "ACTIVE").upper() in {"CLOSED", "CANCELLED"}:
        raise HTTPException(status_code=409, detail="Notes are locked for a terminal SOS alert")
    text_value = body.note.strip()
    if not text_value:
        raise HTTPException(status_code=400, detail="Note is required")
    note = CrewSosNote(
        sos_id=sos.id, note=text_value,
        author_user_id=current_user.id,
        author_name=getattr(current_user, "name", None),
    )
    db.add(note)
    db.commit()
    db.refresh(note)
    return {
        "id": note.id, "author_name": note.author_name,
        "note": note.note, "created_at": note.created_at,
        "last_edited_by_user_id": note.last_edited_by_user_id,
        "edited_at": note.edited_at,
    }


# --- Manual timeline entries ("custom timings") ----------------------------

class SosTimelineEntryIn(BaseModel):
    label: str
    detail: Optional[str] = None
    event_time: Optional[datetime] = None
    event_type: Optional[str] = None


SOS_MANUAL_EVENT_TYPES = {"update", "investigation", "resolved", "note"}


def _sos_manual_event_or_404(db: Session, current_user, event_id: int):
    """A manual timeline row on an SOS this agent may handle.

    The automatic triggered/acknowledged/closed entries are the alert's own
    audit trail and stay immutable; a system row reports as not found so it is
    indistinguishable from one belonging to another agency.
    """
    from app.db.models.crew_sos import CrewSosTimelineEvent

    event = db.query(CrewSosTimelineEvent).filter(
        CrewSosTimelineEvent.id == event_id
    ).first()
    if not event:
        raise HTTPException(status_code=404, detail="Timeline entry not found")

    sos = db.query(CrewSos).filter(CrewSos.id == event.sos_id).with_for_update().populate_existing().first()
    if not sos or not _agent_may_handle(db, current_user, sos):
        raise HTTPException(status_code=404, detail="Timeline entry not found")

    source = event.source or "system"
    if source not in {"agent", "superadmin"}:
        raise HTTPException(status_code=404, detail="Timeline entry not found")
    if current_user.role == "agent" and source != "agent":
        raise HTTPException(status_code=404, detail="Timeline entry not found")

    # Same rule the creator applies: once an alert is closed or cancelled its
    # timeline is the record of what happened and stops accepting changes.
    if (sos.status or "ACTIVE").upper() in {"CLOSED", "CANCELLED"}:
        raise HTTPException(status_code=409,
                            detail="Timeline updates are locked for a terminal SOS alert")
    return event


def _sos_timeline_out(event, viewer_role: str) -> dict:
    return {
        "id": event.id,
        "source": event.source,
        "event_type": event.event_type,
        "label": event.label,
        "detail": event.detail,
        "actor_name": event.actor_name,
        "event_time": event.event_time,
        "editable": (
            (event.source or "system") in {"agent", "superadmin"}
            and (viewer_role == "superadmin" or (event.source or "system") == "agent")
        ),
    }


@router.patch("/timeline/{event_id}")
def edit_sos_timeline_entry(
    event_id: int,
    body: SosTimelineEntryIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if current_user.role not in {"superadmin", "agent"}:
        raise HTTPException(status_code=403, detail="Only superadmins or agents can edit updates")
    event = _sos_manual_event_or_404(db, current_user, event_id)

    label = (body.label or "").strip()
    if not label:
        raise HTTPException(status_code=400, detail="An update needs a label")
    before = _entry_text(event)
    event.label = label
    event.detail = (body.detail or "").strip() or None
    if body.event_time is not None:
        event.event_time = body.event_time
    if body.event_type:
        event_type = body.event_type.strip().lower()
        if event_type not in SOS_MANUAL_EVENT_TYPES:
            raise HTTPException(status_code=400, detail=f"Unknown update type: {event_type}")
        event.event_type = event_type
    _audit(db, current_user, event.sos_id, "TIMELINE_EDITED", "Timeline entry edited",
           f"Entry {event.id}\nBefore: {before}\nAfter: {_entry_text(event)}")
    db.commit()
    db.refresh(event)
    return _sos_timeline_out(event, current_user.role)


@router.delete("/timeline/{event_id}")
def delete_sos_timeline_entry(
    event_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if current_user.role not in {"superadmin", "agent"}:
        raise HTTPException(status_code=403, detail="Only superadmins or agents can delete updates")
    event = _sos_manual_event_or_404(db, current_user, event_id)
    _audit(db, current_user, event.sos_id, "TIMELINE_DELETED", "Timeline entry deleted",
           f"Entry {event.id}\nRemoved: {_entry_text(event)}")
    db.delete(event)
    db.commit()
    return {"deleted": True, "id": event_id}
