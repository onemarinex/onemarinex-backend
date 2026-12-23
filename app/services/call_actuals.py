"""Recorded arrival and departure of a port call, by Super Admin or the vessel's agent."""
from datetime import datetime, timezone
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.db.models.user import User
from app.db.models.vessel import Vessel
from app.db.models.vessel_call import VesselCall, VesselCallActual
from app.services.port_time import call_port_timezone
from app.services.vessel_lifecycle import _aware_utc


class DepartureIn(BaseModel):
    occurred_at: datetime
    evidence_reference: str = Field(min_length=1, max_length=255)
    expected_revision: int = Field(ge=0, le=2)


class CallActualIn(DepartureIn):
    event: Literal["ATA", "ATD"]


def record_actual(db: Session, call_id: int, body: CallActualIn, actor: User) -> dict:
    """The caller has already checked that `actor` may act on this call."""
    if body.occurred_at.utcoffset() is None or not body.evidence_reference.strip():
        raise HTTPException(422, "Provide a time with its UTC offset and an evidence reference.")
    occurred_at = body.occurred_at.astimezone(timezone.utc)
    if occurred_at > datetime.now(timezone.utc):
        raise HTTPException(422, "Actual events cannot be in the future.")
    # Lock the master before its call, in the same order as return admission.
    vessel_id = db.query(VesselCall.vessel_id).filter_by(id=call_id).scalar()
    if vessel_id is None:
        raise HTTPException(404, "Vessel call not found.")
    vessel = db.query(Vessel).filter_by(id=vessel_id).with_for_update().populate_existing().one()
    call = db.query(VesselCall).filter_by(id=call_id, vessel_id=vessel_id).with_for_update().populate_existing().one()
    actuals = {entry.event: entry for entry in db.query(VesselCallActual).filter_by(call_id=call_id)}
    if body.expected_revision != len(actuals) or call.ended_at is not None or vessel.status == "Archived":
        raise HTTPException(409, "The call has changed. Reload its current state.")
    if body.event == "ATA":
        if actuals or call.status not in {"SCHEDULED", "ACTIVE", "IN_PORT", "DEPARTING"}:
            raise HTTPException(409, "Arrival cannot be recorded for this call.")
        previous = db.query(func.max(VesselCall.ended_at)).filter(
            VesselCall.vessel_id == vessel_id, VesselCall.id != call_id,
        ).scalar()
        if previous and occurred_at < _aware_utc(previous):
            raise HTTPException(422, "Arrival precedes the end of an earlier call.")
        call.status, call.started_at, vessel.status = "ARRIVED", occurred_at, "Active"
    else:
        arrival = actuals.get("ATA")
        if arrival is None or "ATD" in actuals:
            raise HTTPException(409, "Record arrival before departure.")
        if occurred_at < _aware_utc(arrival.occurred_at):
            raise HTTPException(422, "Departure precedes arrival.")
        call.status, call.ended_at, vessel.status = "SAILED", occurred_at, "Departed"
    zone = call_port_timezone(db, call)
    db.add(VesselCallActual(port_timezone=zone, call_id=call.id, event=body.event, occurred_at=occurred_at,
                            actor_id=actor.id, evidence_reference=body.evidence_reference.strip()))
    db.commit()
    return {"call_id": call_id, "revision": len(actuals) + 1, "event": body.event, "occurred_at": occurred_at}
