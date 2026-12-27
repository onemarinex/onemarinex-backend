"""Shore leave by port call: one calculation for agency, company, welfare and Super Admin views.

Owner specification, 26 Dec 2026. Raw totals are added up first and divided
once, so ports and vessels are never averaged against each other.
"""
from datetime import datetime, timezone
from typing import NamedTuple, Optional

from sqlalchemy import and_, or_
from sqlalchemy.orm import selectinload

from app.db.models.agency_transfer import AgencyTransfer
from app.db.models.cab_booking import BookingStatus, CabBooking
from app.db.models.driver_magic_link import DriverMagicLink
from app.db.models.vessel_call import VesselCall
from app.services import trip_checkpoints as marks

# Owner's estimate for a confirmed unmanaged call, which has no reliable crew list.
ESTIMATED_CREW = 22
BASIS = ("Crew passenger journeys divided by crew onboard. A person who goes ashore twice counts twice, "
         "so this can pass 100%. Sign-on, sign-off and non-crew transport are not counted.")


class Journey(NamedTuple):
    call_id: int
    seats: int
    people: frozenset
    full: Optional[float]  # minutes, Pickup Point Reached to Return to Port
    meaningful: Optional[float]  # the same, or between immigration checkpoints on Foreign-Going vessels
    facilities: tuple  # one entry per welfare facility stop reached
    ashore: int = 0  # passengers picked up and not yet recorded back; a ride back counts too


def _utc(value):
    return value.replace(tzinfo=timezone.utc) if value and value.tzinfo is None else value


def _minutes(start, end):
    return (end - start).total_seconds() / 60 if start and end and end >= start else None


def _durations(classification, start, end, reached):
    """(full, meaningful) minutes; None for whatever the recorded times cannot support."""
    full = _minutes(start, end)
    if full is None:
        return None, None
    if classification != marks.FOREIGN_GOING:
        return full, full if classification == "COASTAL" else None
    out, back = reached.get(marks.OUT_DONE), reached.get(marks.IN_REACHED)
    return full, _minutes(out, back) if out and back and start <= out and back <= end else None


def _facilities(stops, reached):
    # A stop linked to a known facility is one facility however often it is typed.
    return tuple(("known", s["facility_id"]) if s.get("facility_id") else ("stop", " ".join(str(s.get("name")).lower().split()))
                 for s in stops if s["id"] in reached)


def _bookings(db, calls, company_id):
    from app.services.booking_service import pickup_reached_at
    from app.services.crew_ashore import ENDED_TRIP_STATUSES
    from app.services.event_origin import resolved_origin

    query = db.query(CabBooking).filter(
        CabBooking.vessel_call_id.in_(list(calls)), resolved_origin(CabBooking),
        CabBooking.status != BookingStatus.CANCELLED, CabBooking.trip_started_at.isnot(None),
    ).options(selectinload(CabBooking.magic_link).selectinload(DriverMagicLink.reach_events))
    if company_id:
        from app.services.company_aggregates import tenure_scoped
        query = tenure_scoped(db, query, company_id=company_id, vessel_column=CabBooking.vessel_id,
                              occurred_column=CabBooking.trip_started_at, include_declared=True)
    for b in query:
        link = b.magic_link
        stops = [s for s in (link.itinerary_stops if link else None) or [] if isinstance(s, dict)]
        reached = {e.stop_id: _utc(e.reached_at) for e in link.reach_events} if link else {}
        returned = _utc(b.final_return_at) or next((reached[s["id"]] for s in stops if s.get("type") == "trip_end" and s.get("id") in reached), None)
        # A ride back to the port on its own is not a whole journey ashore, so it has no duration.
        ride_back = (b.quote_snapshot or {}).get("transfer_direction") == "return_to_port"
        full, meaningful = (None, None) if ride_back else _durations(
            calls[b.vessel_call_id].vessel_classification, pickup_reached_at(b), returned, reached)
        seats = max(b.num_passengers or 1, 1)
        out = returned is None and b.status not in ENDED_TRIP_STATUSES and pickup_reached_at(b) is not None
        yield Journey(b.vessel_call_id, seats, frozenset([b.crew_id or f"booking:{b.id}"]), full, meaningful,
                      _facilities([s for s in stops if s.get("type") == "facility"], reached), seats * out)


def _transfers(db, calls, company_id):
    from app.api.v1.routes_agency_transfers import driver_events, itinerary

    query = db.query(AgencyTransfer).join(VesselCall).filter(
        AgencyTransfer.vessel_call_id.in_(list(calls)), AgencyTransfer.movement_type == "TRANSFER",
        AgencyTransfer.passenger_count.is_(None), AgencyTransfer.status.in_(("ON_TRIP", "COMPLETED")),
        AgencyTransfer.agency_id == VesselCall.agency_id)
    if company_id:
        from app.services.company_aggregates import tenure_scoped
        query = tenure_scoped(db, query, company_id=company_id, vessel_column=VesselCall.vessel_id,
                              occurred_column=AgencyTransfer.started_at, include_declared=True)
    rows = query.all()
    events = driver_events(db, [t.id for t in rows])
    for t in rows:
        people = frozenset(f"assignment:{i}" for i in t.assignment_ids or [])
        if not people:
            continue
        stops = itinerary(t, events.get(t.id, []), calls[t.vessel_call_id])
        reached = {s["id"]: _utc(s["reached_at"]) for s in stops if s["reached"]}
        # Only a transfer booked as a return trip ends back at the port.
        full, meaningful = _durations(calls[t.vessel_call_id].vessel_classification, reached.get("pickup"),
                                      reached.get("destination"), reached) if t.trip_direction == "RETURN" else (None, None)
        # An inbound transfer is the way back of a journey already counted.
        yield Journey(t.vessel_call_id, len(people) * (t.trip_direction != "INBOUND"), people, full, meaningful,
                      _facilities([s for s in stops if s["is_welfare_facility"]], reached),
                      len(people) * (t.status == "ON_TRIP" and "pickup" in reached and "destination" not in reached))


def _average(journeys, field, screened):
    from app.services.welfare_disclosure import threshold

    # One completed journey is one sample, however many people shared the cab.
    rows = [j for j in journeys if getattr(j, field) is not None]
    seats = sum(j.seats for j in rows)
    withheld = bool(screened and rows and len(frozenset().union(*(j.people for j in rows))) < threshold())
    return {"minutes": sum(getattr(j, field) for j in rows) / len(rows) if rows and not withheld else None,
            "journeys": None if withheld else len(rows), "passengers": None if withheld else seats, "withheld": withheld}


def crew_size(db, call):
    """(onboard, eligible, estimated) for one call, or None without a crew list."""
    from app.services.crew_linkage import onboard_and_eligible

    if call.agency_id is None and (call.agency_name or "").strip().lower() == "other":
        return ESTIMATED_CREW, ESTIMATED_CREW, True
    onboard, eligible = onboard_and_eligible(db, call)
    return (onboard, eligible, False) if onboard else None


def collect(db, calls, company_id=None):
    """Everything the figures need, read once: the journeys, and (onboard, eligible, estimated) per call or None."""
    calls = {call.id: call for call in calls}
    crew = {}
    for call in calls.values():
        crew[call.id] = crew_size(db, call)
    return [*_bookings(db, calls, company_id), *_transfers(db, calls, company_id)] if calls else [], crew


def figures(journeys, crew, screened=False) -> dict:
    """The shared definitions, over any set of calls already collected."""
    onboard = {call: known for call, known in crew.items() if known}
    total = sum(known[0] for known in onboard.values())
    covered = sum(j.seats for j in journeys if j.call_id in onboard)
    visits = [f for j in journeys for f in j.facilities]
    return {
        "basis": BASIS,
        "calls": len(crew),
        "estimated_calls": sum(known[2] for known in onboard.values()),
        "calls_without_crew_list": len(crew) - len(onboard),
        "crew_onboard": total if onboard else None,
        "crew_eligible": sum(known[1] for known in onboard.values()) if onboard else None,
        "passenger_journeys": sum(j.seats for j in journeys),
        "journeys": sum(j.seats > 0 for j in journeys),
        # Only calls with a known crew size are on either side of the division.
        "utilisation_journeys": covered,
        "utilisation_percent": covered * 100 / total if total else None,
        "full_duration": _average(journeys, "full", screened),
        "meaningful_duration": _average(journeys, "meaningful", screened),
        "facility_visits": len(visits),
        "unique_facilities": len(set(visits)),
    }


def summarise(db, calls, company_id=None, screened=False) -> dict:
    """``screened`` withholds averages from too few people; always on for a company."""
    return figures(*collect(db, calls, company_id), screened=bool(company_id or screened))


def period_calls(query, start, end, per_port_periods=None):
    """Calls that actually departed in the period, plus those alongside now when the period is still running."""
    from app.services.report_time import port_period_clause
    from app.services.vessel_lifecycle import current_call_predicate

    now = datetime.now(timezone.utc)
    departed = and_(VesselCall.status == "SAILED",
                    port_period_clause(VesselCall.port_id, VesselCall.ended_at, start, end, per_port_periods))
    if per_port_periods is None:
        running = current_call_predicate(now) if _utc(start) <= now < _utc(end) else None
    else:
        ports = [port for port, window in per_port_periods.items() if window.start <= now < window.end]
        running = and_(current_call_predicate(now), VesselCall.port_id.in_(ports)) if ports else None
    return query.filter(departed if running is None else or_(departed, running)), running is not None
