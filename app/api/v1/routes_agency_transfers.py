from app.services.agent_ports import agent_call_port_filter, require_agent_call_port
"""Exclusive selected-provider transport. Completion never confirms vessel movement."""

from typing import Literal, Optional

from datetime import datetime, timedelta, timezone
import hashlib
import secrets
import json
import jwt
from fastapi import APIRouter, Depends, HTTPException, Response, Query, Header
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.orm import Session
from app.api.v1.routes_auth import get_current_user
from app.api.v1.routes_agents import _agent_vessel, _movement_out
from app.core.config import settings
from app.db.session import get_db
from app.db.models.agency_transfer import AgencyTransfer, AgencyTransferEvent
from app.db.models.agent_profile import AgentProfile
from app.db.models.aggregator_profile import AggregatorProfile
from app.db.models.crew_assignment import CrewAssignment
from app.db.models.vessel_call import VesselCall
from app.db.models.driver import Driver
from app.db.models.user import User
from app.services.result_limits import capped_response
from app.services import crew_movement, trip_checkpoints

router = APIRouter()
public_router = APIRouter()


def now():
    return datetime.now(timezone.utc)


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def aware(dt):
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def agent(db, actor):
    if actor.role != "agent":
        raise HTTPException(403, "Agent access required")
    row = db.query(AgentProfile).filter_by(user_id=actor.id).first()
    if row is None:
        raise HTTPException(403, "Agency profile required")
    return row


def provider(db, actor):
    if actor.role != "aggregator":
        raise HTTPException(403, "Provider access required")
    row = db.query(AggregatorProfile).filter_by(user_id=actor.id).first()
    if row is None or (row.status or "").lower() != "active":
        raise HTTPException(403, "Active provider profile required")
    return row


def release_driver(db, t):
    from app.services.booking_service import _release_driver

    if t.driver_id:
        _release_driver(db, t.driver_id, transfer_id=t.id)


def selected_provider(db, provider_id, call, agency_id):
    row = (
        db.query(AggregatorProfile)
        .filter_by(id=provider_id, operating_port_id=call.port_id)
        .with_for_update()
        .first()
    )
    if row is None or (row.status or "").lower() != "active":
        raise HTTPException(422, "Select an active provider at this call's port")
    # PD-08/PD-09: only new offers are gated; past transfers keep their provider.
    if not row.accepts_agency_transfers_from(agency_id):
        raise HTTPException(403, "This provider is not authorised for your agency's transfers")
    return row


def state(t):
    return {"status": t.status, "provider_id": t.provider_id, "driver_id": t.driver_id}


def record(db, t, actor, action, before=None, reason=None, driver=None, detail=None):
    db.add(
        AgencyTransferEvent(
            transfer_id=t.id,
            actor_user_id=actor.id if actor else None,
            actor_driver_id=driver,
            action=action,
            previous_state=before,
            next_state={**state(t), **(detail or {})},
            reason=reason,
        )
    )


def call_zone(row, call_id):
    """TZ-01: the call's own port zone (additive field), never the viewer's."""
    from sqlalchemy.orm import object_session
    from app.services.port_time import call_port_timezone

    db = object_session(row)
    return call_port_timezone(db, db.get(VesselCall, call_id)) if db is not None else None


def passenger_count(t):
    return t.passenger_count if t.passenger_count is not None else len(t.assignment_ids or [])


def serialize(t):
    return {
        "id": t.id,
        "vessel_call_id": t.vessel_call_id,
        "port_timezone": call_zone(t, t.vessel_call_id),
        "provider_id": t.provider_id,
        "assignment_ids": t.assignment_ids,
        "passenger_kind": "OTHER" if t.passenger_count is not None else "CREW",
        "passenger_count": passenger_count(t),
        "movement_type": t.movement_type,
        "trip_direction": t.trip_direction,
        "pickup": t.pickup,
        "destination": t.destination,
        "travel_at": t.travel_at,
        "requirements": t.requirements,
        "status": t.status,
        "driver_id": t.driver_id,
        "started_at": t.started_at,
        "completed_at": t.completed_at,
        "billing": "Agency settles shipping company and provider outside HeyPorts",
    }


TRIP_GROUPS = {
    "requested": ("OFFERED", "ACCEPTED", "DRIVER_ASSIGNED", "DECLINED"),
    "ongoing": ("ON_TRIP",),
    "completed": ("COMPLETED",),
}
TRIP_TYPES = {"SIGN_ON": "Crew Sign-On", "SIGN_OFF": "Crew Sign-Off", "ONWARD": "Onward travel", "TRANSFER": "Crew Transfer"}


def driver_events(db, transfer_ids):
    """What drivers recorded on their link, oldest first, per transfer."""
    found = {}
    if transfer_ids:
        for event in db.query(AgencyTransferEvent).filter(
            AgencyTransferEvent.transfer_id.in_(transfer_ids),
            AgencyTransferEvent.action.in_(("assign", "reassign", "start", "add_stop", "reach_stop", "complete")),
        ).order_by(AgencyTransferEvent.id):
            found.setdefault(event.transfer_id, []).append(event)
    return found


def needs_direction(t):
    """A crew transfer booked before directions were asked for. Shown for correction, never guessed."""
    return t.movement_type == "TRANSFER" and t.passenger_count is None and t.trip_direction is None


def checkpoints(t, call):
    """The immigration checkpoints of a trip that has not started. Other passengers and onward travel have none."""
    direction = {"SIGN_ON": "INBOUND", "SIGN_OFF": "OUTBOUND"}.get(t.movement_type, t.trip_direction)
    return trip_checkpoints.codes(call.vessel_classification if call else None,
                                  outbound=direction in ("OUTBOUND", "RETURN"), inbound=direction in ("INBOUND", "RETURN"))


def itinerary(t, events, call):
    """Pickup, checkpoints, extra stops and destination with the times and places the driver recorded.

    Extra stops live in the transfer's own append-only history, so the trip
    stays one record and needs no second booking.
    """
    # A reassignment starts the journey again with another provider's driver.
    last_reset = max((e.id for e in events if e.action == "reassign"), default=0)
    events = [e for e in events if e.id > last_reset]
    reached = {}
    for e in events:
        if e.action in ("start", "reach_stop", "complete"):
            # The first record wins: completing later never moves the drop-off arrival.
            reached.setdefault((e.next_state or {}).get("stop_id"), e)
    # Fixed when the trip starts, so a running trip is never asked for times it already passed.
    start = next((e for e in events if e.action == "start"), None)
    codes = (start.next_state or {}).get("checkpoints") or [] if start else checkpoints(t, call)
    marks = [(code, trip_checkpoints.NAMES[code], None, trip_checkpoints.TYPE) for code in codes]
    out = [m for m in marks if m[0] in (trip_checkpoints.OUT_REACHED, trip_checkpoints.OUT_DONE)]
    facility = {e.next_state["stop_id"]: e.next_state.get("is_welfare_facility") for e in events if e.action == "add_stop"}
    stops = [("pickup", "Pickup", t.pickup, "pickup"), *out]
    stops += [(e.next_state["stop_id"], e.next_state["name"], e.next_state.get("address"), "stop")
              for e in events if e.action == "add_stop"]
    stops += [m for m in marks if m not in out]
    stops.append(("destination", "Destination", t.destination, "drop"))
    arrived = reached.get("destination")
    times = {"pickup": t.started_at, "destination": arrived.created_at if arrived and arrived.action == "reach_stop" else t.completed_at}
    result = []
    for stop_id, name, address, kind in stops:
        event = reached.get(stop_id)
        at = times[stop_id] if stop_id in times else (event.created_at if event else None)
        place = (event.next_state or {}).get("location") if event else None
        result.append({"id": stop_id, "name": name, "address": address, "type": kind,
                       "is_welfare_facility": facility.get(stop_id),
                       "reached": at is not None, "reached_at": at, "reached_location": place})
    return result


def operational_rows(db, transfers):
    """Agency trips for the agent and Super Admin monitoring screens.

    Read from the transfer itself: no cab booking is created, so nothing here
    can count as shore leave or as crew ashore.
    """
    def by_id(model, ids):
        ids = {i for i in ids if i is not None}
        return {row.id: row for row in db.query(model).filter(model.id.in_(ids))} if ids else {}

    calls = by_id(VesselCall, (t.vessel_call_id for t in transfers))
    providers_by_id = by_id(AggregatorProfile, (t.provider_id for t in transfers))
    drivers = by_id(Driver, (t.driver_id for t in transfers))
    agencies = by_id(AgentProfile, (t.agency_id for t in transfers))
    crew = by_id(CrewAssignment, (i for t in transfers for i in t.assignment_ids or []))
    events = driver_events(db, [t.id for t in transfers])
    rows = []
    for t in transfers:
        call, driver = calls.get(t.vessel_call_id), drivers.get(t.driver_id)
        issued = [e.created_at for e in events.get(t.id, []) if e.action == "assign"]
        if t.status == "COMPLETED":
            link = "Closed after completion"
        elif t.driver_token_hash is None:
            link = "Not issued" if not issued else "Revoked"
        elif t.status != "ON_TRIP" and t.driver_link_expires_at and aware(t.driver_link_expires_at) <= now():
            link = "Expired"
        else:
            link = "Active"
        rows.append({
            **serialize(t),
            "reference": f"AT-{t.id}",
            "trip_type": TRIP_TYPES.get(t.movement_type, t.movement_type),
            "vessel_name": call.vessel_name if call else None,
            "port_name": call.port_name if call else None,
            "agency_name": agencies[t.agency_id].agency_name if t.agency_id in agencies else None,
            "passengers": [{"name": crew[i].crew_name, "rank": crew[i].rank, "reference": crew[i].public_ref}
                           for i in t.assignment_ids or [] if i in crew],
            "provider_name": providers_by_id[t.provider_id].company_name if t.provider_id in providers_by_id else None,
            "driver_name": driver.name if driver else None,
            "driver_phone": driver.phone if driver else None,
            "driver_plate": driver.vehicle_number if driver else None,
            "created_at": t.created_at,
            "link_status": link,
            "link_issued_at": issued[-1] if issued else None,
            "itinerary": itinerary(t, events.get(t.id, []), call),
            "vessel_class_missing": call is None or call.vessel_classification is None,
            "direction_missing": needs_direction(t),
        })
    return rows


def scoped(db, transfer_id, actor, *, lock=False):
    query = db.query(AgencyTransfer).filter_by(id=transfer_id)
    if actor.role == "agent":
        query = query.filter_by(agency_id=agent(db, actor).id)
    elif actor.role == "aggregator":
        query = query.filter_by(provider_id=provider(db, actor).id)
    else:
        raise HTTPException(403, "Transfer access required")
    if lock:
        query = query.with_for_update()
    row = query.first()
    if row is None:
        raise HTTPException(404, "Transfer not found")
    require_agent_call_port(db, actor, db.get(VesselCall, row.vessel_call_id))
    return row


@router.get("/providers")
def providers(
    vessel_id: int,
    db: Session = Depends(get_db),
    actor: User = Depends(get_current_user),
):
    agency = agent(db, actor)
    vessel = _agent_vessel(db, actor, vessel_id)
    call = db.query(VesselCall).filter_by(vessel_id=vessel.id, ended_at=None).first()
    if call is None:
        raise HTTPException(409, "An active port call is required")
    return [
        {"id": p.id, "name": p.company_name}
        for p in db.query(AggregatorProfile)
        .filter(
            AggregatorProfile.operating_port_id == call.port_id,
            AggregatorProfile.status.ilike("active"),
            AggregatorProfile.agency_transfers_enabled.is_(True),
            AggregatorProfile.authorized_agencies.any(id=agency.id),
        )
        .order_by(AggregatorProfile.id)
        .limit(500)
        .all()
    ]


def _onward_ids(db, rows):
    """Require a real, uncorrected departure on this call, with no later rejoin."""
    from app.db.models.agency_transfer import CrewMovementEvent
    from app.services.crew_identity import normalized_passport_expression
    from app.services.vessel_lifecycle import current_call_predicate
    from sqlalchemy import and_, or_
    from sqlalchemy.orm import aliased

    ids = [a.id for a in rows if a.movement_status == "SIGNED_OFF"]
    if not ids:
        return set()
    other = aliased(CrewAssignment)
    later = db.query(other.id).filter(
        other.vessel_call_id == CrewAssignment.vessel_call_id,
        other.id != CrewAssignment.id,
        or_(other.ended_at.is_(None), other.started_at >= CrewAssignment.signed_off_at),
        or_(other.crew_profile_id == CrewAssignment.crew_profile_id,
            other.vessel_crew_id == CrewAssignment.vessel_crew_id,
            and_(other.nationality == CrewAssignment.nationality,
                 normalized_passport_expression(other.passport_number) ==
                 normalized_passport_expression(CrewAssignment.passport_number))),
    ).correlate(CrewAssignment).exists()
    return {i for (i,) in db.query(CrewAssignment.id)
            .join(VesselCall, VesselCall.id == CrewAssignment.vessel_call_id)
            .join(CrewMovementEvent, CrewMovementEvent.assignment_id == CrewAssignment.id)
            .filter(CrewAssignment.id.in_(ids), current_call_predicate(),
                    CrewAssignment.source.in_(("SIGN_ON", "MANIFEST")),
                    ~CrewAssignment.pending_join, ~later,
                    CrewAssignment.signed_off_at == CrewAssignment.ended_at,
                    CrewMovementEvent.action == "SIGN_OFF",
                    CrewMovementEvent.occurred_at == CrewAssignment.signed_off_at)}


@router.get("/assignments")
def assignments(
    vessel_id: int,
    response: Response,
    offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db),
    actor: User = Depends(get_current_user),
):
    vessel = _agent_vessel(db, actor, vessel_id)
    query = (
        db.query(CrewAssignment)
        .join(VesselCall)
        .filter(VesselCall.vessel_id == vessel.id, VesselCall.ended_at.is_(None))
        .order_by(CrewAssignment.id.desc())
        .offset(offset)
    )
    rows = capped_response(response, query, limit=limit)
    onward = _onward_ids(db, rows)
    return [_movement_out(a, reused=True).model_copy(update={"onward_eligible": a.id in onward})
            for a in rows]


class TransferIn(BaseModel):
    """Stage 2 A2. CREW passengers are manifest assignments; OTHER passengers
    (owner reps, agency staff) are a bare count with no identity and no
    assignment, so they can only ride a general TRANSFER, never a movement."""

    vessel_call_id: int = Field(gt=0)
    provider_id: int = Field(gt=0)
    passenger_kind: Literal["CREW", "OTHER"] = "CREW"
    assignment_ids: list[int] = Field(default_factory=list, max_length=100)
    passenger_count: Optional[int] = Field(default=None, ge=1, le=100)
    movement_type: str = Field(pattern="^(SIGN_ON|SIGN_OFF|TRANSFER|ONWARD)$")
    # Which way a crew transfer passes the port. Sign-on and sign-off already say it.
    trip_direction: Optional[Literal["OUTBOUND", "INBOUND", "RETURN"]] = None
    pickup: str = Field(min_length=2, max_length=500)
    destination: str = Field(min_length=2, max_length=500)
    travel_at: datetime
    requirements: str = Field(default="", max_length=2000)
    client_request_id: Optional[str] = Field(default=None, min_length=8, max_length=64)

    @model_validator(mode="after")
    def passengers_match_kind(self):
        if self.passenger_kind == "CREW":
            if not self.assignment_ids:
                raise ValueError("Select at least one crew member")
            if self.passenger_count is not None:
                raise ValueError("Crew passengers are counted from the selected crew")
        else:
            if self.assignment_ids:
                raise ValueError("Other passengers cannot reference crew assignments")
            if self.passenger_count is None:
                raise ValueError("Enter the number of other passengers")
            if self.movement_type != "TRANSFER":
                raise ValueError("Other passengers can only travel on a Crew Transfer")
        needed = self.movement_type == "TRANSFER" and self.passenger_kind == "CREW"
        if needed != (self.trip_direction is not None):
            raise ValueError("Choose the trip direction" if needed else "Only a crew transfer has a trip direction")
        return self


@router.post("", status_code=201)
def create(
    body: TransferIn,
    db: Session = Depends(get_db),
    actor: User = Depends(get_current_user),
):
    agency = agent(db, actor)
    if body.travel_at.tzinfo is None:
        raise HTTPException(422, "Travel time must include a timezone")
    db.query(AgentProfile).filter_by(id=agency.id).with_for_update().one()
    call = db.query(VesselCall).filter_by(id=body.vessel_call_id).with_for_update().populate_existing().first()
    if call is None or call.agency_id != agency.id:
        raise HTTPException(404, "Port call not found")
    require_agent_call_port(db, actor, call)
    payload = body.model_dump(mode="json", exclude={"client_request_id"})
    payload["travel_at"] = aware(body.travel_at).astimezone(timezone.utc).isoformat()
    fingerprint = digest(json.dumps(payload, sort_keys=True))
    if body.client_request_id:
        previous = (
            db.query(AgencyTransfer)
            .filter_by(agency_id=agency.id, client_request_id=body.client_request_id)
            .first()
        )
        if previous is not None:
            if previous.request_fingerprint != fingerprint:
                raise HTTPException(
                    409, "Retry key already belongs to a different transfer request"
                )
            return serialize(previous)
    if call.ended_at:
        raise HTTPException(409, "Port call is closed")
    selected_provider(db, body.provider_id, call, agency.id)
    ids = list(dict.fromkeys(body.assignment_ids))
    passengers = (
        db.query(CrewAssignment)
        .filter(CrewAssignment.id.in_(ids), CrewAssignment.vessel_call_id == call.id)
        .order_by(CrewAssignment.id)
        .with_for_update()
        .populate_existing()
        .all()
    )
    if len(passengers) != len(ids):
        raise HTTPException(422, "Every passenger must belong to this port call")
    if body.movement_type == "ONWARD":
        if _onward_ids(db, passengers) != set(ids):
            raise HTTPException(422, "Choose confirmed departures on this current call only")
        if any(body.travel_at < aware(p.signed_off_at) for p in passengers):
            raise HTTPException(422, "Onward travel must follow confirmed departure")
    else:
        required = "INCOMING" if body.movement_type == "SIGN_ON" else "ONBOARD"
        if any(p.movement_status != required for p in passengers):
            raise HTTPException(422, f"Only {required.lower()} crew can be selected for this trip")
    if not body.pickup.strip() or not body.destination.strip():
        raise HTTPException(422, "Pickup and destination required")
    t = AgencyTransfer(
        agency_id=agency.id,
        created_by_user_id=actor.id,
        request_fingerprint=fingerprint,
        **body.model_dump(exclude={"assignment_ids", "passenger_kind"}),
        assignment_ids=ids,
    )
    db.add(t)
    db.flush()
    record(db, t, actor, "offered")
    db.commit()
    return serialize(t)


@router.get("")
def transfers(
    response: Response,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=500),
    db: Session = Depends(get_db),
    actor: User = Depends(get_current_user),
    vessel_call_id: Optional[int] = None,
    vessel_id: Optional[int] = None,
    group: Optional[Literal["ongoing", "requested", "completed"]] = None,
    port_id: Optional[int] = None,
):
    query = db.query(AgencyTransfer)
    if actor.role == "agent":
        agency = agent(db, actor)
        query = query.filter_by(agency_id=agency.id).join(VesselCall).filter(
            agent_call_port_filter(db, actor)
        )
    elif actor.role == "aggregator":
        query = query.filter_by(provider_id=provider(db, actor).id)
    elif actor.role == "superadmin":
        query = query.join(VesselCall)
    else:
        raise HTTPException(403, "Transfer access required")
    if vessel_call_id is not None:
        query = query.filter(AgencyTransfer.vessel_call_id == vessel_call_id)
    if actor.role != "aggregator":
        if vessel_id is not None:
            query = query.filter(VesselCall.vessel_id == vessel_id)
        if port_id is not None:
            query = query.filter(VesselCall.port_id == port_id)
    if group is not None:
        query = query.filter(AgencyTransfer.status.in_(TRIP_GROUPS[group]))
    rows = capped_response(
        response, query.order_by(AgencyTransfer.id.desc()).offset(offset), limit=limit,
    )
    # A provider keeps its narrower view: counts, never who the passengers are.
    return [serialize(t) for t in rows] if actor.role == "aggregator" else operational_rows(db, rows)


@router.post("/{transfer_id}/admin-link")
def open_driver_link(
    transfer_id: int,
    response: Response,
    db: Session = Depends(get_db),
    actor: User = Depends(get_current_user),
):
    """A short-lived link to the driver's page for Super Admin.

    The driver's own token is stored only as a hash and cannot be shown again;
    issuing a new one would cut the driver off mid-trip.
    """
    if actor.role != "superadmin":
        raise HTTPException(403, "Super Admin access required")
    token = jwt.encode({"sub": str(transfer_id), "actor": actor.id, "aud": "agency-transfer-admin",
                        "exp": now() + timedelta(minutes=ADMIN_LINK_MINUTES)},
                       settings.SECRET_KEY, algorithm=settings.ALGORITHM)
    driver_transfer(db, token)
    response.headers["Cache-Control"] = "no-store"
    return {"token": token}


class ActionIn(BaseModel):
    action: str
    provider_id: Optional[int] = None
    driver_id: Optional[int] = None
    reason: str = Field(default="", max_length=1000)


@router.post("/{transfer_id}/actions")
def action(
    transfer_id: int,
    body: ActionIn,
    db: Session = Depends(get_db),
    actor: User = Depends(get_current_user),
):
    t = scoped(db, transfer_id, actor, lock=True)
    before = state(t)
    token = None
    if actor.role == "agent":
        if body.action not in ("cancel", "reassign"):
            raise HTTPException(403, "Agent cannot perform provider actions")
        if t.status in ("ON_TRIP", "COMPLETED", "CANCELLED"):
            raise HTTPException(
                409, "Transfer can no longer be withdrawn or reassigned"
            )
        if not body.reason.strip():
            raise HTTPException(422, "A reason is required")
        if body.action == "reassign":
            selected_provider(
                db, body.provider_id, db.get(VesselCall, t.vessel_call_id), t.agency_id
            )
            if body.provider_id == t.provider_id:
                raise HTTPException(422, "Select a different provider")
            t.provider_id = body.provider_id
            t.status = "OFFERED"
        else:
            t.status = "CANCELLED"
        release_driver(db, t)
        t.driver_token_hash = None
        t.driver_link_expires_at = None
        t.driver_id = None
    elif body.action in ("accept", "decline"):
        if t.status != "OFFERED":
            raise HTTPException(409, "Transfer is not awaiting a provider decision")
        t.status = "ACCEPTED" if body.action == "accept" else "DECLINED"
    elif body.action == "assign":
        if t.status not in ("ACCEPTED", "DRIVER_ASSIGNED"):
            raise HTTPException(409, "Accept the transfer before assigning a driver")
        driver = (
            db.query(Driver)
            .filter_by(id=body.driver_id, aggregator_id=t.provider_id)
            .with_for_update()
            .first()
        )
        if driver is None or (
            (driver.status or "").lower() != "available" and driver.id != t.driver_id
        ):
            raise HTTPException(422, "Select an available driver from your fleet")
        if t.driver_id != driver.id:
            release_driver(db, t)
        driver.status = "Busy"
        token = secrets.token_urlsafe(32)
        t.driver_token_hash = digest(token)
        t.driver_link_expires_at = now() + timedelta(hours=24)
        t.driver_id = driver.id
        t.status = "DRIVER_ASSIGNED"
    else:
        raise HTTPException(422, "Unknown transfer action")
    record(db, t, actor, body.action, before, body.reason)
    db.commit()
    result = serialize(t)
    if token:
        result["driver_token"] = token
    return result


@router.get("/{transfer_id}/audit")
def timeline(
    transfer_id: int,
    response: Response,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
    actor: User = Depends(get_current_user),
):
    t = scoped(db, transfer_id, actor)
    # Providers see only events during their current selection, never previous provider identities.
    if actor.role != "agent":
        raise HTTPException(403, "Only the agency can read transfer history")
    rows = capped_response(
        response,
        db.query(AgencyTransferEvent)
        .filter_by(transfer_id=t.id)
        .order_by(AgencyTransferEvent.id.desc())
        .offset(offset),
        limit=limit,
    )
    return [
        {
            "id": e.id,
            "action": e.action,
            "before": e.previous_state,
            "after": e.next_state,
            "reason": e.reason,
            "at": e.created_at,
        }
        for e in rows
    ]


ADMIN_LINK_MINUTES = 30


def admin_link(token):
    """The (transfer, Super Admin) a signed Super Admin link names, or None for a driver's own link."""
    try:
        claims = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM],
                            audience="agency-transfer-admin", options={"require": ["exp", "aud", "sub"]})
        return int(claims["sub"]), int(claims["actor"])
    except (jwt.PyJWTError, KeyError, ValueError):
        return None


def driver_transfer(db, token, *, lock=False):
    query = db.query(AgencyTransfer)
    signed = admin_link(token)
    if signed:
        # Only while the driver's own link is live, and only while the account is still a Super Admin.
        admin = db.get(User, signed[1])
        if admin is None or admin.role != "superadmin":
            raise HTTPException(404, "Trip link unavailable")
        query = query.filter(AgencyTransfer.id == signed[0], AgencyTransfer.driver_token_hash.isnot(None))
    else:
        query = query.filter_by(driver_token_hash=digest(token))
    if lock:
        query = query.with_for_update()
    t = query.first()
    if t is None or t.driver_id is None:
        raise HTTPException(404, "Trip link unavailable")
    # F09-10: a started trip keeps its link until it completes, within the same bound as booking links.
    from app.services.magic_link_service import MAGIC_LINK_ONGOING_TRIP_MAX_HOURS
    ongoing = (
        t.status == "ON_TRIP"
        and t.started_at is not None
        and aware(t.started_at) + timedelta(hours=MAGIC_LINK_ONGOING_TRIP_MAX_HOURS) > now()
    )
    if (
        t.driver_link_expires_at is None
        or (aware(t.driver_link_expires_at) <= now() and not ongoing)
        or t.status in ("CANCELLED", "DECLINED", "COMPLETED")
    ):
        raise HTTPException(410, "Trip link expired or closed")
    return t


def driver_output(db, t):
    """The trip in the shape the shared driver page shows.

    Founder rule (23 Dec 2026): the link needs no sign-in, so it gives only the
    passenger count, never names, references or passports.
    """
    row = operational_rows(db, [t])[0]
    return {
        "id": t.id,
        "reference": row["reference"],
        "trip_type": row["trip_type"],
        "pickup": t.pickup,
        "destination": t.destination,
        "travel_at": t.travel_at,
        "port_timezone": row["port_timezone"],
        "port_name": row["port_name"],
        "vessel_name": row["vessel_name"],
        "passenger_count": row["passenger_count"],
        "requirements": t.requirements,
        "provider_name": row["provider_name"],
        "driver_name": row["driver_name"],
        "driver_phone": row["driver_phone"],
        "driver_plate": row["driver_plate"],
        "itinerary": row["itinerary"],
        "vessel_class_missing": row["vessel_class_missing"],
        "direction_missing": row["direction_missing"],
        "status": t.status,
        "started_at": t.started_at,
        "completed_at": t.completed_at,
    }


@public_router.get("")
def public_trip(
    response: Response,
    token: str = Header(..., alias="X-Transfer-Token", min_length=32, max_length=512),
    db: Session = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return driver_output(db, driver_transfer(db, token))


MAX_EXTRA_STOPS = 20


class DriverAction(BaseModel):
    action: Literal["start", "complete", "add_stop", "reach_stop"]
    stop_id: Optional[str] = Field(default=None, max_length=64)
    name: Optional[str] = Field(default=None, max_length=255)
    address: Optional[str] = Field(default=None, max_length=500)
    latitude: Optional[float] = Field(default=None, ge=-90, le=90)
    longitude: Optional[float] = Field(default=None, ge=-180, le=180)
    is_welfare_facility: Optional[bool] = Field(default=None, strict=True)

    @property
    def location(self):
        if self.latitude is None or self.longitude is None:
            return None
        return {"lat": self.latitude, "lng": self.longitude}


@public_router.post("")
def public_action(
    body: DriverAction,
    response: Response,
    token: str = Header(..., alias="X-Transfer-Token", min_length=32, max_length=512),
    db: Session = Depends(get_db),
):
    t = driver_transfer(db, token, lock=True)
    before = state(t)
    allowed = {"start": ("DRIVER_ASSIGNED",), "add_stop": ("DRIVER_ASSIGNED", "ON_TRIP")}.get(body.action, ("ON_TRIP",))
    if t.status not in allowed:
        raise HTTPException(409, "Trip is not ready for this action")
    detail = {}
    call = db.get(VesselCall, t.vessel_call_id)
    stops = itinerary(t, driver_events(db, [t.id]).get(t.id, []), call)
    reached = {s["id"] for s in stops if s["reached"]}
    if body.action == "start":
        # F09-12: a suspended provider or retired driver cannot begin new work; a started trip may still finish.
        from app.services.booking_service import ensure_may_start_new_trip
        ensure_may_start_new_trip(db, db.query(Driver).filter_by(id=t.driver_id).first())
        t.status = "ON_TRIP"
        t.started_at = now()
        detail = {"stop_id": "pickup", "location": body.location, "checkpoints": checkpoints(t, call)}
    elif body.action == "complete":
        trip_checkpoints.require_order(stops, "destination", reached)
        t.status = "COMPLETED"
        t.completed_at = now()
        t.driver_token_hash = None
        release_driver(db, t)
        detail = {"stop_id": "destination", "location": body.location}
    else:
        extra = [s for s in stops if s["type"] == "stop"]
        if body.action == "add_stop":
            name = (body.name or "").strip()
            if not name:
                raise HTTPException(422, "Stop name is required")
            if body.is_welfare_facility is None:
                raise HTTPException(422, "Answer whether this stop is a welfare facility")
            trip_checkpoints.require_open_for_stops(reached)
            if len(extra) >= MAX_EXTRA_STOPS:
                raise HTTPException(409, "No more stops can be added to this trip")
            detail = {"stop_id": "stop-" + secrets.token_hex(4), "name": name, "address": (body.address or "").strip() or None,
                      "is_welfare_facility": body.is_welfare_facility}
            if body.is_welfare_facility:
                detail["facility_id"] = trip_checkpoints.known_facility_id(db, call.port_id, name)
        else:
            stop = next((s for s in stops if s["id"] == body.stop_id and s["type"] != "pickup"), None)
            if stop is None:
                raise HTTPException(404, "Stop not found on this trip")
            if stop["reached"]:
                return driver_output(db, t)
            trip_checkpoints.require_order(stops, body.stop_id, reached)
            detail = {"stop_id": body.stop_id, "location": body.location}
    signed = admin_link(token)
    if signed:
        record(db, t, db.get(User, signed[1]), body.action, before, detail=detail)
    else:
        record(db, t, None, body.action, before, driver=t.driver_id, detail=detail)
    db.commit()
    response.headers["Cache-Control"] = "no-store"
    return driver_output(db, t)


class PrepareIn(BaseModel):
    vessel_id: int = Field(gt=0)
    crew_name: str = Field(min_length=1, max_length=255)
    passport_number: str = Field(min_length=1, max_length=64)
    nationality: str = Field(min_length=2, max_length=80)
    rank: Optional[str] = Field(default=None, max_length=100)


@router.post("/passengers", status_code=201)
def prepare_passenger(
    body: PrepareIn,
    db: Session = Depends(get_db),
    actor: User = Depends(get_current_user),
):
    vessel = _agent_vessel(db, actor, body.vessel_id)
    try:
        a = crew_movement.sign_on(
            db,
            vessel=vessel,
            crew_name=body.crew_name,
            passport_number=body.passport_number,
            nationality=body.nationality,
            rank=body.rank,
            actor=actor,
            confirmed=False,
        )
    except crew_movement.MovementError as e:
        raise HTTPException(422, str(e))
    if a.movement_status != "INCOMING":
        raise HTTPException(409, "This passenger already has an assignment outside the incoming list")
    db.commit()
    return _movement_out(a, reused=False)


class ConfirmIn(BaseModel):
    action: str = Field(pattern="^(SIGN_ON|SIGN_OFF)$")
    # The agent's answer to the confirmation dialog; one stray click is never enough.
    confirmed: Literal[True]


@router.post("/assignments/{assignment_id}/confirm")
def confirm_movement(
    assignment_id: int,
    body: ConfirmIn,
    db: Session = Depends(get_db),
    actor: User = Depends(get_current_user),
):
    agency = agent(db, actor)
    a = (
        db.query(CrewAssignment)
        .join(VesselCall)
        .filter(
            CrewAssignment.id == assignment_id,
            VesselCall.agency_id == agency.id,
            VesselCall.ended_at.is_(None),
        )
        .populate_existing()
        .first()
    )
    if a is None:
        raise HTTPException(404, "Active assignment not found")
    try:
        call = crew_movement.lock_membership(db, a)
    except crew_movement.MovementError as exc:
        raise HTTPException(409, str(exc)) from exc
    require_agent_call_port(db, actor, call)
    if a.ended_at is not None or a.signed_off_at is not None:
        raise HTTPException(409, "Assignment is already closed")
    if body.action == "SIGN_ON":
        from app.services.crew_identity import validate_passport_number, normalize_nationality, CrewIdentityConflict
        try:
            validate_passport_number(a.passport_number)
            if not normalize_nationality(a.nationality, strict=True):
                raise ValueError("Nationality is required")
        except (CrewIdentityConflict, ValueError) as exc:
            raise HTTPException(422, str(exc)) from exc
        if a.source != "SIGN_ON" or (a.signed_on_at is None and not a.pending_join):
            raise HTTPException(422, "Only incoming crew can confirm sign-on")
        if a.signed_on_at is None:
            a.signed_on_at = now()
            crew_movement._audit_movement(db, a, actor, "SIGN_ON", a.signed_on_at)
            crew_movement.refresh_count(db, call.vessel)
    else:
        try:
            crew_movement.sign_off(db, assignment=a, actor=actor)
        except crew_movement.MovementError as exc:
            raise HTTPException(422, str(exc)) from exc
    db.commit()
    return _movement_out(a, reused=True)
