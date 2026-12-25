"""Call-level shore-leave metrics shared by reporting audiences.

A reporting cohort consists of calls closing in the selected period. Open calls
can be included as provisional snapshots. Counts of passenger seats are not a
count of distinct people. Eligibility is the currently recorded flag, since the
assignment model does not retain a history of changes to that flag.
"""
from datetime import datetime, timedelta, timezone

from sqlalchemy import func

from app.db.models.agency_transfer import AgencyTransfer
from app.db.models.cab_booking import CabBooking, BookingStatus
from app.db.models.crew_assignment import CrewAssignment
from app.services import assignment_source
from app.services.company_access import covering_claim
from app.services.event_origin import resolved_origin


def utc(value):
    return value.replace(tzinfo=timezone.utc) if value and value.tzinfo is None else value


def snapshot_time(call, as_of):
    return min(utc(call.ended_at), utc(as_of)) if call.ended_at else utc(as_of)


def roster_members_at(rows, cutoff, *, closing):
    """Membership immediately before closure, or at an open-call snapshot."""
    cutoff = utc(cutoff)
    members = {}
    for row in rows:
        start = utc(row.started_at)
        if not start or start > cutoff or (closing and start == cutoff):
            continue
        source = row.source or assignment_source.MANIFEST
        if source == assignment_source.SIGN_ON:
            # A later manifest may adopt a planned sign-on without changing
            # its source. Such an adopted row is no longer a pending join.
            if not row.signed_on_at and not row.vessel_crew_id:
                continue
            if row.signed_on_at and utc(row.signed_on_at) > cutoff:
                continue
            if closing and row.signed_on_at and utc(row.signed_on_at) == cutoff:
                continue
        elif source not in (assignment_source.MANIFEST, assignment_source.SELF_SELECTED_UNMANAGED):
            continue
        end = utc(row.ended_at)
        signed_off = utc(row.signed_off_at)
        # A call-close cleanup may end the assignment at the same instant as
        # the call. An explicit sign-off at that instant still removes it.
        if end and (end < cutoff or (end == cutoff and not closing)):
            continue
        if signed_off and signed_off <= cutoff:
            continue
        key = (row.hpid or "").strip().upper()
        if key:
            key = ("hpid", key)
        elif row.crew_profile_id:
            key = ("profile", row.crew_profile_id)
        elif row.vessel_crew_id:
            key = ("manifest", row.vessel_crew_id)
        else:
            key = ("assignment", row.id)
        # Duplicate rows must not inflate the roster.
        members[key] = members.get(key, False) or bool(row.shore_pass_eligible)
    return members


def roster_at(rows, cutoff, *, closing):
    members = roster_members_at(rows, cutoff, closing=closing)
    return {"crew_onboard": len(members), "eligible_crew": sum(members.values())}


def _allowed(db, company_id, call, at):
    return company_id is None or bool(covering_claim(
        db, company_id=company_id, vessel_id=call.vessel_id,
        occurred_at=at, include_declared=True,
    ))


def call_rollup(db, call, as_of, *, company_id=None):
    """Return a closing/current snapshot and qualifying started journey seats.

    The caller must authorize the call itself. Company activity is additionally
    checked at each event time. No agent partnership is required for cab rows
    with a confirmed unmanaged origin.
    """
    cutoff = snapshot_time(call, as_of)
    start = utc(call.started_at)
    if not start or cutoff < start:
        return None
    closing = bool(call.ended_at and utc(call.ended_at) <= utc(as_of))
    auth_at = cutoff - timedelta(microseconds=1) if closing else cutoff
    if not _allowed(db, company_id, call, auth_at):
        return None

    rows = db.query(CrewAssignment).filter(CrewAssignment.vessel_call_id == call.id).all()
    roster = roster_at(rows, cutoff, closing=closing)
    # A missing roster cannot establish a zero complement.
    if not rows:
        roster = {"crew_onboard": None, "eligible_crew": None}

    started = func.coalesce(CabBooking.trip_started_at, CabBooking.started_at)
    bookings = db.query(CabBooking).filter(
        CabBooking.vessel_call_id == call.id, resolved_origin(CabBooking),
        CabBooking.status != BookingStatus.CANCELLED, started >= start, started < cutoff,
    ).all()
    seats = journeys = completed = 0
    for booking in bookings:
        at = utc(booking.trip_started_at or booking.started_at)
        if at and _allowed(db, company_id, call, at):
            seats += max(0, booking.num_passengers or 0)
            journeys += 1
            completed += booking.status == BookingStatus.COMPLETED

    transfers = db.query(AgencyTransfer).filter(
        AgencyTransfer.vessel_call_id == call.id,
        AgencyTransfer.agency_id == call.agency_id,
        AgencyTransfer.movement_type == "TRANSFER",
        AgencyTransfer.passenger_count.is_(None),
        AgencyTransfer.status.in_(("ON_TRIP", "COMPLETED")),
    ).all() if call.agency_id is not None else []
    for transfer in transfers:
        at = utc(transfer.started_at or transfer.completed_at)
        if not at or not start <= at < cutoff or not _allowed(db, company_id, call, at):
            continue
        ids = transfer.assignment_ids if isinstance(transfer.assignment_ids, list) else []
        valid = {row.id for row in rows}
        count = len({value for value in ids if type(value) is int and value in valid})
        if count:
            seats += count
            journeys += 1
            completed += transfer.status == "COMPLETED"

    return {
        **roster, "shore_leave_passenger_seats": seats, "shore_leave_journeys": journeys,
        "completed_shore_leave_journeys": completed,
        "participation_pct": (
            round(seats * 100 / roster["crew_onboard"], 2)
            if roster["crew_onboard"] else None
        ),
        "snapshot_at": cutoff, "provisional": not closing,
    }


def sum_rollups(rollups):
    """Sum call-level complements before computing the overall percentage."""
    rows = list(rollups)
    known = bool(rows) and all(r["crew_onboard"] is not None for r in rows)
    onboard = sum(r["crew_onboard"] for r in rows) if known else None
    eligible = sum(r["eligible_crew"] for r in rows) if known else None
    seats = sum(r["shore_leave_passenger_seats"] for r in rows)
    return {
        "closed_call_count": len(rows),
        "crew_onboard": onboard, "eligible_crew": eligible,
        "shore_leave_passenger_seats": seats,
        "shore_leave_journeys": sum(r["shore_leave_journeys"] for r in rows),
        "completed_shore_leave_journeys": sum(r["completed_shore_leave_journeys"] for r in rows),
        "participation_pct": round(seats * 100 / onboard, 2) if onboard else None,
        "provisional": any(r["provisional"] for r in rows),
    }
