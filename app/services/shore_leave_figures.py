"""Shore leave by port call: one calculation for agency, company, welfare and Super Admin views.

Owner specification, 25 and 26 Dec 2026. Raw totals are added up first and divided
once, so ports and vessels are never averaged against each other.
"""
from collections import Counter
from datetime import datetime, timezone
from typing import NamedTuple, Optional

from sqlalchemy import and_, func, or_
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
    booked: int = 0  # passengers on a confirmed journey, started or not
    returned: int = 0  # passengers whose Return to Port is recorded; a completed status alone is not a return
    unclear: int = 0  # passengers who started, but the records show them neither ashore nor back
    classification: Optional[str] = None
    active: bool = False  # started, with no return and no recorded end
    booked_at: Optional[datetime] = None
    started_at: Optional[datetime] = None
    returned_at: Optional[datetime] = None


# A request nobody has accepted yet is not a booked ride.
CONFIRMED_BOOKINGS = (BookingStatus.PROVIDER_ACCEPTED, BookingStatus.DRIVER_ASSIGNED, BookingStatus.DRIVER_ACCEPTED,
                      BookingStatus.CONFIRMED, BookingStatus.ARRIVED)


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


def _visible(db, company_id, until):
    """seen(vessel, moment): the moment, or None after the cutoff or outside the company's own tenure."""
    from app.db.models.shipping_company import VesselRoleClaim
    from app.services.company_access import covering_claim

    # Only a role that has an end can hide the later part of a journey it saw start.
    ending = bool(company_id) and db.query(VesselRoleClaim.id).filter(
        VesselRoleClaim.company_id == company_id, VesselRoleClaim.effective_end.isnot(None)).first() is not None

    def seen(vessel_id, moment):
        moment = _utc(moment)
        if moment is None or moment > until:
            return None
        return moment if not ending or covering_claim(
            db, company_id=company_id, vessel_id=vessel_id, occurred_at=moment, include_declared=True) else None
    return seen


def _after_departure(call, started):
    from app.services.vessel_lifecycle import departed_at

    left = departed_at(call)
    return bool(started and left and started > left)


def _bookings(db, calls, company_id, until=None):
    from app.services.booking_service import pickup_reached_at
    from app.services.crew_ashore import ENDED_TRIP_STATUSES
    from app.services.event_origin import resolved_origin

    until = until or datetime.now(timezone.utc)
    query = db.query(CabBooking).filter(
        CabBooking.vessel_call_id.in_(list(calls)), resolved_origin(CabBooking),
        CabBooking.status != BookingStatus.CANCELLED,
        or_(CabBooking.trip_started_at.isnot(None), CabBooking.status.in_(CONFIRMED_BOOKINGS)),
    ).options(selectinload(CabBooking.magic_link).selectinload(DriverMagicLink.reach_events))
    if company_id:
        from app.services.company_aggregates import tenure_scoped
        query = tenure_scoped(db, query, company_id=company_id, vessel_column=CabBooking.vessel_id,
                              occurred_column=func.coalesce(CabBooking.trip_started_at, CabBooking.created_at), include_declared=True)
    see = _visible(db, company_id, until)
    for b in query:
        call, seen = calls[b.vessel_call_id], lambda moment, vessel=b.vessel_id: see(vessel, moment)
        started, booked_at = seen(b.trip_started_at), _utc(b.created_at)
        if _after_departure(call, started) or (not started and booked_at and booked_at > until):
            continue
        seats = max(b.num_passengers or 1, 1)
        if not started:
            yield Journey(b.vessel_call_id, 0, frozenset(), None, None, (), booked=seats,
                          classification=call.vessel_classification, booked_at=booked_at)
            continue
        link = b.magic_link
        stops = [s for s in (link.itinerary_stops if link else None) or [] if isinstance(s, dict)]
        reached = {e.stop_id: at for e in link.reach_events if (at := seen(e.reached_at))} if link else {}
        pickup = seen(pickup_reached_at(b))
        returned = seen(b.final_return_at) or next((reached[s["id"]] for s in stops if s.get("type") == "trip_end" and s.get("id") in reached), None)
        # A ride back to the port on its own is not a whole journey ashore, so it has no duration.
        ride_back = (b.quote_snapshot or {}).get("transfer_direction") == "return_to_port"
        full, meaningful = (None, None) if ride_back else _durations(call.vessel_classification, pickup, returned, reached)
        over = b.status in ENDED_TRIP_STATUSES and (b.trip_completed_at is None or _utc(b.trip_completed_at) <= until)
        active = returned is None and not over
        out = seats * (active and pickup is not None)
        back = seats * (returned is not None)
        yield Journey(b.vessel_call_id, seats, frozenset([b.crew_id or f"booking:{b.id}"]), full, meaningful,
                      _facilities([s for s in stops if s.get("type") == "facility"], reached), out,
                      seats, back, seats - out - back, call.vessel_classification, active, booked_at, started, returned)


def _transfers(db, calls, company_id, until=None):
    from app.api.v1.routes_agency_transfers import driver_events, itinerary

    until = until or datetime.now(timezone.utc)
    query = db.query(AgencyTransfer).join(VesselCall).filter(
        AgencyTransfer.vessel_call_id.in_(list(calls)), AgencyTransfer.movement_type == "TRANSFER",
        AgencyTransfer.passenger_count.is_(None),
        AgencyTransfer.status.in_(("ACCEPTED", "DRIVER_ASSIGNED", "ON_TRIP", "COMPLETED")),
        AgencyTransfer.agency_id == VesselCall.agency_id)
    if company_id:
        from app.services.company_aggregates import tenure_scoped
        query = tenure_scoped(db, query, company_id=company_id, vessel_column=VesselCall.vessel_id,
                              occurred_column=func.coalesce(AgencyTransfer.started_at, AgencyTransfer.created_at), include_declared=True)
    rows = query.all()
    events = driver_events(db, [t.id for t in rows])
    see = _visible(db, company_id, until)
    for t in rows:
        people = frozenset(f"assignment:{i}" for i in t.assignment_ids or [])
        call = calls[t.vessel_call_id]
        started, booked_at = see(call.vessel_id, t.started_at), _utc(t.created_at)
        if not people or _after_departure(call, started) or (not started and booked_at and booked_at > until):
            continue
        # An inbound transfer is the way back of a journey already counted.
        seats = len(people) * (t.trip_direction != "INBOUND")
        if not started:
            yield Journey(t.vessel_call_id, 0, frozenset(), None, None, (), booked=seats,
                          classification=call.vessel_classification, booked_at=booked_at)
            continue
        stops = itinerary(t, events.get(t.id, []), call)
        reached = {s["id"]: at for s in stops if s["reached"] and (at := see(call.vessel_id, s["reached_at"]))}
        ends_at_port = t.trip_direction in ("RETURN", "INBOUND")
        # Only a transfer booked as a return trip is a whole journey ashore.
        full, meaningful = _durations(call.vessel_classification, reached.get("pickup"),
                                      reached.get("destination"), reached) if t.trip_direction == "RETURN" else (None, None)
        over = "destination" in reached or (t.status == "COMPLETED" and (t.completed_at is None or _utc(t.completed_at) <= until))
        out = len(people) * (not over and "pickup" in reached)
        back = len(people) * (ends_at_port and "destination" in reached)
        yield Journey(t.vessel_call_id, seats, people, full, meaningful,
                      _facilities([s for s in stops if s["is_welfare_facility"]], reached), out, seats, back,
                      len(people) - out - back if ends_at_port or not over else 0, call.vessel_classification, not over, booked_at, started,
                      reached.get("destination") if ends_at_port else None)


def _gap(journey, field):
    """Why a started journey has no time in this average."""
    if journey.active:
        return "still_ashore"
    if not journey.returned:
        return "no_return_recorded"
    if journey.full is None or field == "full":
        return "times_missing"
    return "immigration_missing" if journey.classification == marks.FOREIGN_GOING else "vessel_class_missing"


def _average(journeys, field, screened):
    from app.services.welfare_disclosure import threshold

    # One completed journey is one sample, however many people shared the cab.
    rows = [j for j in journeys if getattr(j, field) is not None]
    seats = sum(j.seats for j in rows)
    withheld = bool(screened and rows and len(frozenset().union(*(j.people for j in rows))) < threshold())
    return {"minutes": sum(getattr(j, field) for j in rows) / len(rows) if rows and not withheld else None,
            "journeys": None if withheld else len(rows), "passengers": None if withheld else seats, "withheld": withheld,
            "excluded": None if withheld else dict(Counter(_gap(j, field) for j in journeys if j.seats and getattr(j, field) is None))}


def _by_class(journeys, screened):
    """Both averages for each vessel class, or None when a hidden one could be found by subtracting."""
    parts = {name: {field: _average([j for j in journeys if j.classification == name], key, screened)
                    for field, key in (("full_duration", "full"), ("meaningful_duration", "meaningful"))}
             for name in ("COASTAL", marks.FOREIGN_GOING, None)}
    unknown = parts.pop(None)
    return None if any(a["withheld"] for part in (*parts.values(), unknown) for a in part.values()) else parts


def crew_size(db, call):
    """(onboard, eligible, estimated) for one call, or None without a crew list."""
    from app.services.crew_linkage import onboard_and_eligible

    if call.agency_id is None and (call.agency_name or "").strip().lower() == "other":
        return ESTIMATED_CREW, ESTIMATED_CREW, True
    onboard, eligible = onboard_and_eligible(db, call)
    return (onboard, eligible, False) if onboard else None


def collect_journeys(db, calls, company_id=None, until=None) -> list:
    calls = {call.id: call for call in calls}
    return [*_bookings(db, calls, company_id, until), *_transfers(db, calls, company_id, until)] if calls else []


def collect(db, calls, company_id=None, until=None):
    """Everything the figures need, read once: the journeys, and (onboard, eligible, estimated) per call or None."""
    calls = list(calls)
    return collect_journeys(db, calls, company_id, until), {call.id: crew_size(db, call) for call in calls}


def figures(journeys, crew, screened=False) -> dict:
    """The shared definitions, over any set of calls already collected."""
    onboard = {call: known for call, known in crew.items() if known}
    total = sum(known[0] for known in onboard.values())
    covered = sum(j.seats for j in journeys if j.call_id in onboard)
    known_percent = covered * 100 / total if total else None
    visits = [f for j in journeys for f in j.facilities]
    active = {j.call_id for j in journeys if j.seats}
    return {
        "basis": BASIS,
        "calls": len(crew),
        "calls_with_shore_leave": len(active),
        "estimated_calls": sum(known[2] for known in onboard.values()),
        "estimated_crew": sum(known[0] for known in onboard.values() if known[2]),
        "calls_without_crew_list": len(crew) - len(onboard),
        "crew_onboard": total if onboard else None,
        "crew_eligible": sum(known[1] for known in onboard.values()) if onboard else None,
        "passenger_journeys": sum(j.seats for j in journeys),
        "journeys": sum(j.seats > 0 for j in journeys),
        "booked_rides": sum(j.booked > 0 for j in journeys),
        "booked_passengers": sum(j.booked for j in journeys),
        "awaiting_pickup": sum(j.booked > 0 and j.started_at is None for j in journeys),
        "progress": {
            "returned": sum(j.returned for j in journeys),
            "ashore": sum(j.ashore for j in journeys),
            "unclear": sum(j.unclear for j in journeys),
            "active_trips": sum(j.active for j in journeys),
            "completed_journeys": sum(j.returned > 0 for j in journeys),
        },
        # Only calls with a known crew size are on either side of the division.
        "utilisation_journeys": covered,
        # The figure for every call exists only when every call has a crew size.
        "utilisation_percent": known_percent if len(onboard) == len(crew) else None,
        "known_crew_utilisation_percent": known_percent,
        "full_duration": _average(journeys, "full", screened),
        "meaningful_duration": _average(journeys, "meaningful", screened),
        "by_class": _by_class(journeys, screened),
        "facility_visits": len(visits),
        # A typed name is not proof of which place it was, so it is counted as a visit but not as a facility.
        "unique_facilities": len({f for f in visits if f[0] == "known"}),
        "unlinked_facility_visits": sum(f[0] != "known" for f in visits),
    }


def without_small_groups(row) -> dict:
    """For welfare organizations: how many are still out is itself a small group that could point to a person."""
    from app.services.welfare_disclosure import threshold

    averages = {}
    for field in ("full_duration", "meaningful_duration"):
        excluded = Counter()
        for reason, count in (row[field]["excluded"] or {}).items():
            excluded["no_return_recorded" if reason == "still_ashore" else reason] += count
        averages[field] = {**row[field], "excluded": dict(excluded) if row[field]["excluded"] is not None else None}
    small = any(0 < count < threshold() for count in row["progress"].values())
    # The class split repeats the reasons, so it goes whenever the counts do.
    return {**row, **averages, "progress": None if small else row["progress"], "by_class": None if small else row["by_class"]}


def summarise(db, calls, company_id=None, screened=False, until=None) -> dict:
    """``screened`` withholds averages from too few people; always on for a company."""
    row = figures(*collect(db, calls, company_id, until), screened=bool(company_id or screened))
    return without_small_groups(row) if screened else row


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
