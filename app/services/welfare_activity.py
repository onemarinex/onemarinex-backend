"""Live welfare dashboard aggregates, from the figures every other portal uses.

A cell is one port (or facility) in one port-local month. A total is withheld as
soon as one of its cells is, so nothing hidden can be found by subtracting.
"""
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from statistics import median
from zoneinfo import ZoneInfo

from fastapi import HTTPException

from app.db.models.user import User
from app.db.models.vessel_call import VesselCall
from app.services.port_time import strict_port_timezone
from app.services.report_time import local_period
from app.services.shore_leave_figures import _utc, collect, crew_size, figures, period_calls, without_small_groups
from app.services.welfare_disclosure import threshold

HIDDEN = {"minutes": None, "journeys": None, "passengers": None, "withheld": True, "excluded": None}


def month_list(end_month: str, count: int) -> list:
    year, month = map(int, end_month.split("-"))
    last = year * 12 + month - 1
    return [f"{i // 12}-{i % 12 + 1:02d}" for i in range(last - count + 1, last + 1)]


def _windows(db, ports, months):
    """Per-port clock and whole reporting window; a port without a time zone has no local month."""
    zones = {port.id: strict_port_timezone(db, port_id=port.id) for port in ports}
    first = date.fromisoformat(f"{months[0]}-01")
    after = (date.fromisoformat(f"{months[-1]}-01") + timedelta(days=31)).replace(day=1)
    return zones, {port: local_period(first, after, zone) for port, zone in zones.items() if zone}


def _month(moment, zone):
    return _utc(moment).astimezone(ZoneInfo(zone)).strftime("%Y-%m")


def scoped_calls(db, ports, months):
    """Calls that departed in the months, plus those alongside now when the running month is included."""
    zones, periods = _windows(db, ports, months)
    if not periods:
        raise HTTPException(422, "The port time zone is unavailable.")
    query, _ = period_calls(db.query(VesselCall), None, None, periods)
    now = datetime.now(timezone.utc)
    return [(call, _month(call.ended_at or now, zones[call.port_id])) for call in query.order_by(VesselCall.id)], zones


def activity(db, ports, months) -> dict:
    rows, zones = scoped_calls(db, ports, months)
    journeys, crew = collect(db, [call for call, _ in rows])
    by_call, cells = defaultdict(list), defaultdict(list)
    for journey in journeys:
        by_call[journey.call_id].append(journey)
    for call, month in rows:
        cells[call.port_id, month].append(call)

    def total(calls):
        mine = [j for call in calls for j in by_call[call.id]]
        return {**without_small_groups(figures(mine, {call.id: crew[call.id] for call in calls}, screened=True)),
                "vessels": len({call.vessel_id or call.imo_number or call.vessel_name for call in calls}),
                "calls_with_journeys": len({j.call_id for j in mine if j.seats})}

    by_cell = {key: total(calls) for key, calls in cells.items()}

    def report(keep):
        keys = [key for key in cells if keep(*key)]
        result = total([call for key in keys for call in cells[key]])
        for field in ("full_duration", "meaningful_duration"):
            if any(by_cell[key][field]["withheld"] for key in keys):
                result[field] = HIDDEN
        for field in ("by_class", "progress"):
            if any(by_cell[key][field] is None for key in keys):
                result[field] = None
        return result

    known = [port for port in ports if zones[port.id]]
    now = datetime.now(timezone.utc)
    live = any(_month(now, zones[port.id]) in months for port in known)
    ashore = defaultdict(int)
    for call, _ in rows:
        if call.ended_at is None:
            ashore[call.port_id] += sum(j.ashore for j in by_call[call.id])
    few = any(0 < people < threshold() for people in ashore.values())
    return {"months": months,
            "live": live,
            # A snapshot of now, so it exists only when the running month is selected.
            "ashore_now": {"people": None if few else sum(ashore.values()), "withheld": few} if live else None,
            "total": report(lambda port, month: True),
            "trend": [{"month": m, **report(lambda port, month, m=m: month == m)} for m in months],
            "ports": [{"id": p.id, "name": p.name, **report(lambda port, month, p=p: port == p.id)} for p in known],
            "ports_without_time_zone": [port.name for port in ports if not zones[port.id]]}


def survey_coverage(db, ports, months) -> dict:
    """How many of the crew onboard sent a survey about these port calls. Never who, or what they answered."""
    from app.db.models.welfare_feedback import WelfareFeedback

    rows, _ = scoped_calls(db, ports, months)
    crew = {call.id: size[0] for call, _ in rows if (size := crew_size(db, call))}
    people = defaultdict(set)
    for call_id, user_id in (db.query(WelfareFeedback.vessel_call_id, WelfareFeedback.user_id)
                             .join(User, User.id == WelfareFeedback.user_id)
                             .filter(WelfareFeedback.vessel_call_id.in_(crew), User.welfare_publication_opt_out.isnot(True))):
        people[call_id].add(user_id)
    cells = defaultdict(lambda: [0, 0])
    for call, month in rows:
        if call.id in crew:
            cell = cells[call.port_id, month]
            cell[0] += len(people[call.id])
            cell[1] += crew[call.id]
    answered, onboard = (sum(cell[i] for cell in cells.values()) for i in (0, 1))
    # Neither a few who answered nor a few who did not may be singled out. Crew who left early can outnumber the list.
    withheld = any(a > o or 0 < part < threshold() for a, o in cells.values() for part in (a, o - a))
    return {"withheld": withheld, "answered": None if withheld else answered, "onboard": None if withheld else onboard,
            "percent": answered * 100 / onboard if onboard and not withheld else None}


def facility_visits(db, ports, months, facility_id=None) -> dict:
    """QR check-ins at the facilities the organization can already see. Never a person, comment or single visit."""
    from app.api.v1.routes_welfare_facility_view import scoped_facilities
    from app.db.models.welfare_visit import WelfareVisit, WelfareVisitReview
    from app.api.v1.routes_supplies import welfare_qr_enabled

    zones, periods = _windows(db, ports, months)
    places = {}
    for port in ports:
        if port.id in periods:
            for facility in scoped_facilities(db, port.id):
                if facility_id in (None, facility.id):
                    places.setdefault(facility.id, {"facility_id": facility.id, "name": facility.canonical_name, "port_id": port.id, "port": port.name})
    cells = defaultdict(list)
    if places:
        rows = (db.query(WelfareVisit, WelfareVisitReview.rating)
                .outerjoin(WelfareVisitReview, WelfareVisitReview.visit_id == WelfareVisit.id)
                .filter(WelfareVisit.facility_id.in_(places),
                        WelfareVisit.checkin_at >= min(p.start for p in periods.values()),
                        WelfareVisit.checkin_at < max(p.end for p in periods.values())))
        for visit, rating in rows:
            month = _month(visit.checkin_at, zones[places[visit.facility_id]["port_id"]])
            if month in months:
                cells[visit.facility_id, month].append((visit, rating))
    now = datetime.now(timezone.utc)
    people = lambda items: {visit.crew_profile_id for visit, _ in items}
    small = {key for key, items in cells.items() if len(people(items)) < threshold()}
    few_finished = {key for key, items in cells.items()
                    if 0 < len({v.crew_profile_id for v, _ in items if v.stay_minutes(now) is not None}) < threshold()}
    few_ratings = {key for key, items in cells.items()
                   if any(0 < len({v.crew_profile_id for v, r in items if r == star}) < threshold() for star in range(1, 6))}

    def report(keep):
        keys = [key for key in cells if keep(*key)]
        items = [item for key in keys for item in cells[key]]
        # An empty group reads the same as a protected one.
        if not items or small.intersection(keys):
            return {"withheld": True, **dict.fromkeys(("check_ins", "completed", "visitors", "repeat_visits", "average_minutes",
                                                       "median_minutes", "ratings", "average_rating", "distribution"))}
        minutes = [stay for v, _ in items if (stay := v.stay_minutes(now)) is not None]
        completed = len(minutes)
        if few_finished.intersection(keys):
            minutes = []
        ratings = [] if few_ratings.intersection(keys) else [r for _, r in items if r is not None]
        return {"withheld": False, "check_ins": len(items), "completed": completed, "visitors": len(people(items)),
                "repeat_visits": len(items) - len(people(items)),
                "average_minutes": sum(minutes) / len(minutes) if minutes else None,
                "median_minutes": median(minutes) if minutes else None,
                "ratings": len(ratings) or None, "average_rating": sum(ratings) / len(ratings) if ratings else None,
                "distribution": [ratings.count(star) for star in range(1, 6)] if ratings else None}

    return {"months": months, "total": report(lambda facility, month: True),
            "trend": [{"month": m, **report(lambda facility, month, m=m: month == m)} for m in months],
            "ports": [{"id": p.id, "name": p.name, "qr_attendance": welfare_qr_enabled(db, p.id),
                       **report(lambda facility, month, p=p: places[facility]["port_id"] == p.id)} for p in ports if p.id in periods],
            "facilities": [{**place, **report(lambda facility, month, i=i: facility == i)} for i, place in places.items()],
            "ports_without_time_zone": [port.name for port in ports if port.id not in periods]}
