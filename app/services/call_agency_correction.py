"""D05: exceptional, atomic and audited agency/port correction of one call.

Only a Super Admin calls this. In one transaction it moves the call and the
ACCESS columns (agency_id, port_id) of that call's bookings, SOS, incidents,
agency transfers and report snapshots from the wrong agency to the corrected
one, and appends one audit row holding every prior value. Identifiers, event
and timeline history, and text stamps (port/agency names written at the time)
are never rewritten. Shore passes and crew assignments follow the call itself.
Access is computed per request, so the wrong agency loses it at commit.
"""
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.db.models.agency_transfer import AgencyTransfer
from app.db.models.agent_profile import AgentProfile
from app.db.models.cab_booking import CabBooking
from app.db.models.call_agency_correction import CallAgencyCorrection
from app.db.models.crew_sos import CrewSos
from app.db.models.incident import Incident
from app.db.models.port import Port
from app.db.models.report_snapshot import ReportSnapshot
from app.db.models.user import User
from app.db.models.vessel import Vessel
from app.db.models.vessel_call import VesselCall

DOWNSTREAM = (
    ("cab_bookings", CabBooking),
    ("crew_sos_requests", CrewSos),
    ("incidents", Incident),
    ("agency_transfers", AgencyTransfer),
    ("report_snapshots", ReportSnapshot),
)


def _entitled(profile: AgentProfile, port: Port) -> bool:
    assigned = (profile.assigned_port or "").strip().lower()
    return bool(assigned) and assigned in {(port.code or "").strip().lower(), (port.name or "").strip().lower()}


def correct_call_agency(
    db: Session, *, call_id: int, to_agency_id: int, to_port_id: Optional[int], reason: str, actor: User,
    expected_revision: int, evidence_reference: str,
) -> CallAgencyCorrection:
    reason = (reason or "").strip()
    if len(reason) < 10:
        raise HTTPException(status_code=422, detail="Give the reason for this correction (at least 10 characters).")
    call = db.query(VesselCall).filter(VesselCall.id == call_id).with_for_update().populate_existing().first()
    if call is None:
        raise HTTPException(status_code=404, detail="Port call not found")
    revision = db.query(CallAgencyCorrection).filter_by(vessel_call_id=call_id).count()
    if expected_revision != revision:
        raise HTTPException(409, "The call agency changed. Reload before correcting it.")
    evidence_reference = (evidence_reference or "").strip()
    if not evidence_reference:
        raise HTTPException(422, "Provide the evidence reference for this correction.")
    target = db.query(AgentProfile).filter(AgentProfile.id == to_agency_id).first()
    target_user = db.get(User, target.user_id) if target else None
    if target is None or target_user is None or target_user.role != "agent":
        raise HTTPException(status_code=404, detail="Agency not found")
    if not isinstance(target.status, str) or target.status.strip().lower() != "active":  # same rule as require_active_account
        raise HTTPException(status_code=409, detail="The corrected agency is suspended or inactive")
    if to_port_id is not None:
        port = db.get(Port, to_port_id)
    else:  # keep the call's port if the agency may work there, else its own assigned port
        port = db.get(Port, call.port_id) if call.port_id is not None else None
        if port is None or not _entitled(target, port):
            assigned = (target.assigned_port or "").strip().lower()
            port = db.query(Port).filter(
                (func.lower(Port.code) == assigned) | (func.lower(Port.name) == assigned)
            ).first() if assigned else None
    if port is None:
        raise HTTPException(status_code=422, detail="The call has no registered port; choose one")
    if not _entitled(target, port):
        raise HTTPException(status_code=422, detail="The corrected agency is not assigned to this port")
    if target.id == call.agency_id and port.id == call.port_id:
        raise HTTPException(status_code=409, detail="The call already has this agency and port")

    from_agency, from_port = call.agency_id, call.port_id
    previous = {"expected_revision": revision, "evidence_reference": evidence_reference, "call": {
        "agency_id": from_agency, "agency_name": call.agency_name, "port_id": from_port,
        "port_name": call.port_name, "port_timezone": call.port_timezone,
    }}
    for table, model in DOWNSTREAM:
        rows = (db.query(model).filter(model.vessel_call_id == call.id, model.agency_id == from_agency)
                .order_by(model.id).with_for_update().all()) if from_agency is not None else []
        moved = []
        for row in rows:
            before = {"id": row.id, "agency_id": row.agency_id}
            row.agency_id = target.id
            if hasattr(model, "port_id") and row.port_id == from_port:
                before["port_id"] = row.port_id
                row.port_id = port.id
            moved.append(before)
        previous[table] = moved

    vessel = db.query(Vessel).filter(Vessel.id == call.vessel_id).with_for_update().first() if call.vessel_id else None
    if vessel is not None and call.ended_at is None:
        previous["vessel"] = {"id": vessel.id, "agent_id": vessel.agent_id, "agency_name": vessel.agency_name}
        vessel.agent_id = target.user_id
        vessel.agency_name = target.agency_name

    call.agency_id = target.id
    call.agency_name = target.agency_name
    if port.id != from_port:
        from app.services.port_time import strict_port_timezone

        call.port_id, call.port_name = port.id, port.name
        call.port_timezone = strict_port_timezone(db, port_id=port.id)  # D05-R05: the corrected call port's zone

    audit = CallAgencyCorrection(
        vessel_call_id=call.id, from_agency_id=from_agency, to_agency_id=target.id,
        from_port_id=from_port, to_port_id=port.id, reason=reason, actor_user_id=actor.id, previous=previous,
    )
    db.add(audit)
    db.commit()
    db.refresh(audit)
    return audit


def serialize_correction(row: CallAgencyCorrection) -> dict:
    return {
        "id": row.id, "vessel_call_id": row.vessel_call_id,
        "from_agency_id": row.from_agency_id, "to_agency_id": row.to_agency_id,
        "from_port_id": row.from_port_id, "to_port_id": row.to_port_id,
        "reason": row.reason, "actor_user_id": row.actor_user_id, "previous": row.previous,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }
