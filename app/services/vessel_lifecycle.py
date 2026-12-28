"""Confirmed call lifecycle, with read-only estimates for legacy calls."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy.orm import Session
from sqlalchemy import and_, func, or_, select

from app.db.models.vessel import Vessel
from app.db.models.vessel_call import VesselCall


DEPARTING_WINDOW = timedelta(hours=5)
CURRENT_CALL_STATUSES = ("ACTIVE", "IN_PORT", "DEPARTING", "ARRIVED")


def current_call_predicate(now=None):
    """Read-only SQL boundary shared by current lists and crew operations."""
    current = _aware_utc(now) or datetime.now(timezone.utc)
    stored = func.lower(func.trim(func.coalesce(Vessel.status, "")))
    call_status = func.upper(func.trim(VesselCall.status))
    legacy_current = and_(
        call_status.in_(CURRENT_CALL_STATUSES),
        # Founder rule (22 Dec 2026): no active port call before ETA unless arrival is recorded.
        or_(VesselCall.eta.is_(None), VesselCall.eta <= current),
        or_(VesselCall.etd.is_(None), VesselCall.etd > current),
        or_(Vessel.etd > current, and_(Vessel.etd.is_(None), stored != "departed")),
    )
    return and_(
        VesselCall.ended_at.is_(None),
        VesselCall.started_at <= current,
        select(Vessel.id).where(
            Vessel.id == VesselCall.vessel_id, stored != "archived",
            or_(call_status == "ARRIVED", legacy_current),
        ).correlate(VesselCall).exists(),
    )


def call_is_current(call, *, now=None):
    current = _aware_utc(now) or datetime.now(timezone.utc)
    if call is None or call.ended_at is not None or call.vessel is None:
        return False
    if _aware_utc(call.started_at) and _aware_utc(call.started_at) > current:
        return False
    if str(call.vessel.status or "").lower() == "archived":
        return False
    status = str(call.status or "").strip().upper()
    if status == "ARRIVED":
        return True
    # Older rows have no recorded actual event. Preserve the previous admission rule.
    return (status in CURRENT_CALL_STATUSES
            and (_aware_utc(call.eta) is None or _aware_utc(call.eta) <= current)
            and (_aware_utc(call.etd) is None or _aware_utc(call.etd) > current)
            and effective_vessel_status(call.vessel, now=current) in {"Active", "Departing"})


def departed_at(call) -> Optional[datetime]:
    """When the call ended. Owner, 23 Dec 2026: only a recorded departure ends a call, never its ETD.

    Rows from before arrivals were recorded have nothing else to go by, so they keep their ETD.
    """
    if call.ended_at is not None:
        return _aware_utc(call.ended_at)
    legacy = str(call.status or "").strip().upper() not in ("ARRIVED", "SAILED", "SCHEDULED")
    return _aware_utc(call.etd) if legacy else None


def _aware_utc(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def operational_call(vessel: Vessel) -> Optional[VesselCall]:
    """Prefer the open call, then the most recent historical event period."""
    return max(getattr(vessel, "calls", ()), key=lambda row: (
        row.ended_at is None,
        _aware_utc(row.started_at) or _aware_utc(row.created_at) or datetime.min.replace(tzinfo=timezone.utc),
        row.id or 0,
    ), default=None)


def effective_vessel_status(
    vessel: Vessel,
    *,
    now: Optional[datetime] = None,
) -> str:
    if str(vessel.status or "").strip().lower() == "archived":
        return "Archived"
    latest = operational_call(vessel)
    if latest is not None and latest.ended_at is None:
        if latest.status == "SCHEDULED":
            return "Scheduled"
        if latest.status == "ARRIVED":
            # Departure is confirmed by the agent, so a late ship stays Departing, never Departed.
            leaving = _aware_utc(vessel.etd)
            current = _aware_utc(now) or datetime.now(timezone.utc)
            return "Departing" if leaving and current >= leaving - DEPARTING_WINDOW else "Active"
    if latest is not None and latest.status == "SAILED":
        return "Departed"
    if latest is None and str(vessel.status or "").strip().lower() == "scheduled":
        return "Scheduled"
    etd = _aware_utc(vessel.etd)
    if etd is None:
        # Legacy rows may have a reviewed manual state but no ETD to derive
        # from. Preserve a valid state rather than silently reopening a vessel.
        stored = str(vessel.status or "").strip().lower()
        if stored == "departed":
            return "Departed"
        if stored == "departing":
            return "Departing"
        return "Active"
    current = _aware_utc(now) or datetime.now(timezone.utc)
    if current >= etd:
        return "Departed"
    if current >= etd - DEPARTING_WINDOW:
        return "Departing"
    return "Active"


def current_call_for(db: Session, vessel_id: int) -> Optional[VesselCall]:
    """The vessel's open call, or its most recent one if none is open.

    Everything an agent sees on a vessel's page belongs to the call the ship is
    on right now. Falling back to the last call rather than to nothing matters
    for a ship that has just sailed: its page should still show the call that
    was, not the whole of its history.
    """
    return (
        db.query(VesselCall)
        .filter(VesselCall.vessel_id == vessel_id, VesselCall.ended_at.is_(None))
        .order_by(VesselCall.started_at.desc(), VesselCall.id.desc())
        .first()
    ) or (
        db.query(VesselCall)
        .filter(VesselCall.vessel_id == vessel_id)
        .order_by(VesselCall.started_at.desc(), VesselCall.id.desc())
        .first()
    )


def belongs_to_call(call_id_column, vessel_id_column, created_at_column,
                    *, vessel_id: int, call: Optional[VesselCall]):
    """Rows of one call, for tables that carry `vessel_call_id`.

    A ship that returns gets a new call, and the previous call's crew, trips,
    incidents and SOS alerts must not follow it there — MV JIM MING 82 came
    back and its page showed everything from calls 131 and 133 alongside the
    new one.

    Rows stamped with another call are excluded outright. Rows predating the
    column carry no call at all; they are matched by vessel and admitted only
    if they happened inside this call's window, so an unattributable record
    from a year ago does not surface under today's arrival.
    """
    from sqlalchemy import and_, or_

    if call is None:
        # No call ever opened for this ship: nothing can be attributed to one,
        # so fall back to the vessel and show what there is.
        return vessel_id_column == vessel_id

    unattributed = [call_id_column.is_(None), vessel_id_column == vessel_id]
    started = _aware_utc(call.started_at) or _aware_utc(call.created_at)
    if started is not None:
        unattributed.append(created_at_column >= started)
    ended = _aware_utc(call.ended_at)
    if ended is not None:
        unattributed.append(created_at_column <= ended)

    return or_(call_id_column == call.id, and_(*unattributed))
