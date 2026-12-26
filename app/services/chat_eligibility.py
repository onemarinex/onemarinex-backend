"""Who may read and post in a HeyChat port channel, and which messages they see.

The one owner of the HeyChat port invariant. REST history, socket admission,
every inbound socket frame, fanout recipient selection and reply targeting all
ask `chat_access`; none of them derives eligibility on its own.

SOURCED (PD-CANDIDATE-01 / R-11-06 / M11-06 / M11-10, approved originals):
only currently entitled crew may access a port; messages before the original
eligible join are excluded, including on first access; returning crew recover
previously authorized history; expiry and revocation are enforced on the
backend for REST and WebSocket; the server checks session, role and port.

OWNER DECISION (25 Dec 2026): chat belongs to every signed-in crew member whose
vessel has arrived at the port. Agent attestation, a confirmed sign-on and shore
leave approval are not needed; before arrival and after departure nobody reads
or posts.

INFERRED (the sources leave "posts during entitlement interruptions,
reassignment or port transfers" as a narrow technical binding; these choices
are this module's, not the owner's):
- Grant source, in order: an agent's assignment on a ship now in port; otherwise
  a planned join, or the vessel the crew member selected (with or without the
  SELF_SELECTED_UNMANAGED row a booking writes). Selecting another vessel ends
  the earlier selection's access. The channel is always the VesselCall's port_id;
  profile current_port and path/body/query values never grant.
- A selection has no stored time of its own, so its interval starts at the later
  of the call's arrival and the last profile change: it can hide, never expose.
- Interval start: the latest stored timestamp among assignment.started_at,
  assignment.created_at, chat_binding_at, call.started_at and profile.created_at.
  The binding time resets when the profile, source or call changes.
- Interval end: the earliest of assignment.ended_at, assignment.signed_off_at
  and call.ended_at; for a call that is no longer current, also call.etd (when
  already past). An unrelated update cannot establish the time of closure. A closed
  interval with no stored end at all grants nothing.
- Current access additionally requires the call itself to be current
  (vessel_lifecycle.call_is_current), i.e. the same gate as new crew operations.
- Gaps: no read or post while no interval is open; messages created inside a
  gap stay hidden after return. A reply preview whose parent falls outside the
  viewer's intervals is withheld, and a reply cannot target such a parent.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional, Tuple

from sqlalchemy import and_, false, or_

from app.db.models.crew_assignment import CrewAssignment
from app.db.models.crew_profile import CrewProfile
from app.db.models.vessel_call import VesselCall
from app.db.models.port import Port
from app.services.assignment_source import AGENT_ATTESTED, is_agent_attested
from app.services.vessel_lifecycle import _aware_utc, call_is_current

Interval = Tuple[datetime, Optional[datetime]]  # [start, end); end None = open


@dataclass(frozen=True)
class ChatAccess:
    intervals: Tuple[Interval, ...] = ()
    active: bool = False

    def __bool__(self) -> bool:
        return self.active

    def can_see(self, created_at) -> bool:
        moment = _aware_utc(created_at)
        return moment is not None and any(
            start <= moment and (end is None or moment < end) for start, end in self.intervals
        )

    def created_at_filter(self, column):
        if not self.intervals:
            return false()
        return or_(*[
            column >= start if end is None else and_(column >= start, column < end)
            for start, end in self.intervals
        ])


NO_ACCESS = ChatAccess()


def _present(*values):
    return [moment for moment in map(_aware_utc, values) if moment is not None]


def _onboard_now(db, user, current) -> bool:
    """Whether an agent has this person on a ship that is in port now: that ship decides, not a plan or a selection."""
    rows = (
        db.query(VesselCall)
        .join(CrewAssignment, CrewAssignment.vessel_call_id == VesselCall.id)
        .join(CrewProfile, CrewProfile.id == CrewAssignment.crew_profile_id)
        .filter(CrewProfile.user_id == user.id, CrewAssignment.source.in_(AGENT_ATTESTED),
                ~CrewAssignment.pending_join, CrewAssignment.ended_at.is_(None),
                CrewAssignment.signed_off_at.is_(None))
    )
    return any(call_is_current(call, now=current) for call in rows)


def _selected_vessel_start(db, user, port_id, current) -> Optional[datetime]:
    """When a crew member with no assignment on the call joined through the vessel they selected, if they did."""
    row = (
        db.query(CrewProfile, VesselCall)
        .join(VesselCall, VesselCall.vessel_id == CrewProfile.selected_vessel_id)
        .join(Port, Port.id == VesselCall.port_id)
        .filter(CrewProfile.user_id == user.id, VesselCall.port_id == port_id,
                VesselCall.ended_at.is_(None), Port.is_active.is_(True))
        .order_by(VesselCall.id.desc())
        .first()
    )
    if row is None or not call_is_current(row[1], now=current):
        return None
    profile, call = row
    # A stay on this call that already ended is not reopened by the saved selection.
    if db.query(CrewAssignment.id).filter_by(crew_profile_id=profile.id, vessel_call_id=call.id).first():
        return None
    starts = _present(call.started_at, profile.created_at, profile.updated_at)
    return max(starts) if starts and max(starts) <= current else None


def chat_access(db, user, port_id, *, now=None) -> ChatAccess:
    """Authorized intervals for one crew user in one port channel."""
    current = _aware_utc(now) or datetime.now(timezone.utc)
    if user is None or getattr(user, "role", None) != "crew" or not isinstance(port_id, int):
        return NO_ACCESS
    rows = (
        db.query(CrewAssignment, VesselCall, CrewProfile)
        .join(VesselCall, VesselCall.id == CrewAssignment.vessel_call_id)
        .join(Port, Port.id == VesselCall.port_id)
        .join(CrewProfile, CrewProfile.id == CrewAssignment.crew_profile_id)
        .filter(
            CrewProfile.user_id == user.id,
            VesselCall.port_id == port_id,
            Port.is_active.is_(True),
        )
        .all()
    )
    onboard = _onboard_now(db, user, current)
    intervals, active = [], False
    for assignment, call, profile in rows:
        attested = is_agent_attested(assignment.source)
        if not attested and call.vessel_id != profile.selected_vessel_id:
            continue
        if onboard and (assignment.pending_join or not attested):
            continue
        starts = _present(assignment.signed_on_at, assignment.chat_binding_at, assignment.started_at, assignment.created_at, call.started_at, profile.created_at)
        if not starts:
            continue
        start = max(starts)
        ends = _present(assignment.ended_at, assignment.signed_off_at, call.ended_at)
        is_current = call_is_current(call, now=current)
        if not is_current:
            if call.status != "SAILED":
                ends += [moment for moment in _present(call.etd) if moment <= current]
            if not ends:
                continue
        end = min(ends) if ends else None
        if start > current or (end is not None and end <= start):
            continue
        intervals.append((start, end))
        if is_current and (end is None or current < end):
            active = True
    if not active and not onboard:
        start = _selected_vessel_start(db, user, port_id, current)
        if start is not None:
            intervals.append((start, None))
            active = True
    intervals.sort(key=lambda item: item[0])
    return ChatAccess(tuple(intervals), active)
