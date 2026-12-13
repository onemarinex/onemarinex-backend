"""Current assigned-port entitlement, resolved separately from retained call history."""
from fastapi import HTTPException
from app.db.models.agent_profile import AgentProfile
from app.db.models.port import Port
from app.db.models.user import User
from app.services.vessel_lifecycle import current_call_for
from app.services.port_identity import canonical_port_key
from app.services.port_time import strict_port_timezone


def verified_agent_port(db, assigned_port, *, lock=False):
    key = canonical_port_key(assigned_port)
    matches = [port for port in db.query(Port) if key and key in {
        port.canonical_key, canonical_port_key(port.code), canonical_port_key(port.name)}]
    if len(matches) == 1 and lock:
        matches = [db.query(Port).filter_by(id=matches[0].id).with_for_update().populate_existing().one()]
    if len(matches) != 1 or not matches[0].is_active or not strict_port_timezone(db, port_id=matches[0].id):
        raise HTTPException(422, "Select one active registered port with a verified time zone.")
    return matches[0]


def verified_agent_for_voyage(db, agent_user_id):
    user = db.query(User).filter_by(id=agent_user_id, role="agent").with_for_update().populate_existing().first()
    profile = db.query(AgentProfile).filter_by(user_id=agent_user_id).with_for_update().populate_existing().first()
    if user is None or profile is None or (profile.status or "").strip().lower() != "active":
        raise HTTPException(422, "Select an active agent with a verified port.")
    verified_agent_port(db, profile.assigned_port, lock=True)
    return profile


def agent_call_port_filter(db, user):
    from sqlalchemy import and_, false, func, or_
    from app.db.models.vessel_call import VesselCall
    profile = db.query(AgentProfile).filter_by(user_id=user.id).populate_existing().first()
    if profile is None:
        return false()
    try:
        port = verified_agent_port(db, profile.assigned_port)
    except HTTPException:
        return false()
    return or_(VesselCall.port_id == port.id, and_(
        VesselCall.port_id.is_(None),
        func.lower(func.trim(VesselCall.port_name)).in_([port.code.lower(), port.name.lower()])
    ))


def require_agent_call_port(db, user, call):
    if user.role != "agent":
        return
    profile = db.query(AgentProfile).filter_by(user_id=user.id).populate_existing().first()
    if profile is None or call is None:
        raise HTTPException(403, "This call is outside your assigned port.")
    try:
        port = verified_agent_port(db, profile.assigned_port)
    except HTTPException:
        raise HTTPException(403, "This call is outside your assigned port.") from None
    if call.agency_id is not None and call.agency_id != profile.id:
        raise HTTPException(403, "This call is outside your assigned port.")
    matches_port = call.port_id == port.id
    if call.port_id is None:
        matches_port = canonical_port_key(call.port_name) in {
            port.canonical_key, canonical_port_key(port.code), canonical_port_key(port.name)}
    if not matches_port:
        raise HTTPException(403, "This call is outside your assigned port.")


def require_agent_vessel_port(db, user, vessel):
    if user.role != "agent":
        return
    if vessel is None or vessel.agent_id != user.id:
        raise HTTPException(403, "This vessel is outside your assigned port.")
    require_agent_call_port(db, user, current_call_for(db, vessel.id))
