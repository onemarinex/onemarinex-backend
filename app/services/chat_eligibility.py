"""Who may read and post in a HeyChat port channel, and which messages they see.

The one owner of the HeyChat port invariant. REST history, socket admission,
every inbound socket frame, fanout recipient selection and reply targeting all
ask `chat_access`; none of them derives eligibility on its own.

SOURCED (PD-CANDIDATE-01 / R-11-06 / M11-06 / M11-10, approved originals):
only currently entitled crew may access a port; messages before the original
eligible join are excluded, including on first access; returning crew recover
previously authorized history; expiry and revocation are enforced on the
backend for REST and WebSocket; the server checks session, role and port.

INFERRED (the sources leave "posts during entitlement interruptions,
reassignment or port transfers" as a narrow technical binding; these choices
are this module's, not the owner's):
- Grant source: an agent-attested CrewAssignment (MANIFEST or SIGN_ON) linked
  to the user's CrewProfile on a VesselCall whose port_id is the channel.
  Profile current_port/vessel/selected_vessel_id, path/body/query values and
  SELF_SELECTED_UNMANAGED rows never grant.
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
from app.services.assignment_source import AGENT_ATTESTED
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
            CrewAssignment.source.in_(AGENT_ATTESTED),
            ~CrewAssignment.pending_join,
        )
        .all()
    )
    intervals, active = [], False
    for assignment, call, profile in rows:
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
    intervals.sort(key=lambda item: item[0])
    return ChatAccess(tuple(intervals), active)
