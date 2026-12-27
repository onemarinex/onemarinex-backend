"""Operational participation and service reviews. No welfare score is inferred."""

from datetime import timezone
from sqlalchemy import or_, func, case
from fastapi import HTTPException
from sqlalchemy.orm import selectinload
from app.db.models.cab_booking import CabBooking, BookingStatus
from app.db.models.booking_review import BookingReview
from app.db.models.driver_magic_link import DriverMagicLink
from app.db.models.vessel_call import VesselCall
from app.services.event_origin import resolved_origin
from app.services.company_aggregates import tenure_scoped
from app.services.company_access import covering_claim
from app.services.welfare_scope import filter_country
from app.services.report_time import port_period_clause
from app.services.welfare_disclosure import threshold, month_window, eligible_rows, screened_text, status


def aware(dt):
    return dt.replace(tzinfo=timezone.utc) if dt and dt.tzinfo is None else dt


def merged_minutes(intervals):
    total = 0
    left = right = None
    for start, end in sorted(intervals):
        if right is not None and start <= right:
            right = max(right, end)
        else:
            if right is not None:
                total += (right - left).total_seconds()
            left, right = start, end
    if right is not None:
        total += (right - left).total_seconds()
    return total / 60


def operational_query(db,start,end,company_id=None,port_id=None,vessel_id=None,country_code=None,call_id=None,per_port_periods=None):
    if company_id and per_port_periods is None:
        start, end = month_window(start, end)
    query = (
        db.query(CabBooking)
        .join(VesselCall, VesselCall.id == CabBooking.vessel_call_id)
        .filter(
            resolved_origin(CabBooking),
            CabBooking.status != BookingStatus.CANCELLED,
            port_period_clause(VesselCall.port_id, CabBooking.trip_started_at, start, end, per_port_periods),
        )
    )
    if port_id:
        query = query.filter(VesselCall.port_id == port_id)
    if vessel_id:
        query = query.filter(CabBooking.vessel_id == vessel_id)
    if call_id is not None:
        query = query.filter(CabBooking.vessel_call_id == call_id)
    if company_id:
        query = tenure_scoped(
            db,
            query,
            company_id=company_id,
            vessel_column=CabBooking.vessel_id,
            occurred_column=CabBooking.trip_started_at,
            include_declared=True,
        )
    query = filter_country(query, VesselCall.port_id, country_code)
    return query


def operational(
    db,
    start,
    end,
    company_id=None,
    port_id=None,
    vessel_id=None,
    country_code=None,
    call_offset=0,
    call_limit=25,
    call_id=None,
    per_port_periods=None,
):
    if company_id and per_port_periods is None:
        start, end = month_window(start, end)
    query = operational_query(db,start,end,company_id,port_id,vessel_id,country_code,call_id,per_port_periods)
    call_groups = query.with_entities(
        VesselCall.id.label("call_id"),
        VesselCall.vessel_id,
        VesselCall.port_id,
        VesselCall.vessel_name,
        VesselCall.port_name,
        func.sum(
            case((CabBooking.num_passengers > 0, CabBooking.num_passengers), else_=0)
        ).label("participation"),
        func.count(CabBooking.id).label("rides"),
    ).group_by(
        VesselCall.id,
        VesselCall.vessel_id,
        VesselCall.port_id,
        VesselCall.vessel_name,
        VesselCall.port_name,
        VesselCall.started_at,
    )
    call_total = call_groups.count()
    displayed = (
        call_groups.order_by(VesselCall.started_at.desc(), VesselCall.id.desc())
        .offset(call_offset)
        .limit(call_limit)
        .all()
    )
    query = query.options(
        selectinload(CabBooking.magic_link).selectinload(DriverMagicLink.reach_events)
    )
    seats = 0
    people = set()
    complete_people = True
    # Completion is attributed to completion time, including cross-month journeys.
    completions = db.query(CabBooking).join(VesselCall, VesselCall.id == CabBooking.vessel_call_id).filter(resolved_origin(CabBooking), CabBooking.status != BookingStatus.CANCELLED, port_period_clause(VesselCall.port_id, CabBooking.trip_completed_at, start, end, per_port_periods))
    if company_id:
        completions = tenure_scoped(db, completions, company_id=company_id, vessel_column=CabBooking.vessel_id, occurred_column=CabBooking.trip_completed_at, include_declared=True)
    if port_id:
        completions = completions.filter(VesselCall.port_id == port_id)
    if vessel_id:
        completions = completions.filter(CabBooking.vessel_id == vessel_id)
    if call_id is not None:
        completions = completions.filter(CabBooking.vessel_call_id == call_id)
    completions = filter_country(completions, VesselCall.port_id, country_code)
    completed_journeys = completions.count()
    call_ids = set()
    spans = {}
    journey_intervals = []
    duration_people = set()
    unfinished = set()
    facilities = 0
    for b in query.yield_per(500):
        call = db.get(VesselCall, b.vessel_call_id)
        volume = max(0, b.num_passengers or 0)
        if volume != 1 or not b.crew_id:
            complete_people = False
        else:
            people.add(b.crew_id)
        seats += volume
        call_ids.add(call.id)
        link = b.magic_link
        if not link:
            continue
        types = {
            str(s.get("id")): s.get("type")
            for s in link.itinerary_stops or []
            if isinstance(s, dict)
        }
        event_window = per_port_periods.get(call.port_id) if per_port_periods is not None else None
        event_start, event_end = (event_window.start, event_window.end) if event_window else (start, end)
        events = [
            e
            for e in link.reach_events
            if event_start <= aware(e.reached_at) < event_end
            and (
                not company_id
                or covering_claim(
                    db,
                    company_id=company_id,
                    vessel_id=call.vessel_id,
                    occurred_at=e.reached_at,
                    include_declared=True,
                )
            )
        ]
        facilities += sum(types.get(e.stop_id) == "facility" for e in events)
        pickups = sorted(
            aware(e.reached_at) for e in events if types.get(e.stop_id) == "pickup"
        )
        returns = sorted(
            aware(e.reached_at) for e in events if types.get(e.stop_id) == "trip_end"
        )
        person = (
            ("profile", b.crew_id)
            if b.crew_id
            else ("assignment", b.crew_assignment_id) if b.crew_assignment_id else None
        )
        if not person:
            continue
        if pickups:
            finish = next((t for t in returns if t >= pickups[0]), None)
            if finish:
                spans.setdefault(person, []).append((pickups[0], finish))
                # A ride back to the port on its own is not a whole journey ashore.
                if (b.quote_snapshot or {}).get("transfer_direction") != "return_to_port":
                    journey_intervals.append((finish-pickups[0]).total_seconds()/60)
                    duration_people.add(person)
            else:
                unfinished.add(person)
    minutes = [
        merged_minutes(s) for person, s in spans.items() if person not in unfinished
    ]
    if company_id:
        from app.api.v1.routes_company_intelligence import calls_query

        call_query = calls_query(db, company_id)
    else:
        call_query = db.query(VesselCall)
    if port_id:
        call_query = call_query.filter(VesselCall.port_id == port_id)
    if vessel_id:
        call_query = call_query.filter(VesselCall.vessel_id == vessel_id)
    if call_id is not None:
        call_query = call_query.filter(VesselCall.id == call_id)
    call_query = filter_country(call_query, VesselCall.port_id, country_code)
    from app.services.shore_leave_figures import period_calls, summarise
    # A report on one chosen call covers that call whenever it left.
    finished, live = (call_query, False) if call_id is not None else period_calls(call_query, start, end, per_port_periods)
    by_call = {**summarise(db, finished.all(), company_id), "live": live}
    recorded = call_query.filter(
        port_period_clause(VesselCall.port_id, VesselCall.started_at, start, end, per_port_periods, VesselCall.ended_at),
    ).count()
    private_duration = bool(company_id and 0 < len(minutes) < threshold())
    return {
        "metric_states": {"average_time_ashore_minutes": status(sum(minutes)/len(minutes) if minutes else None, suppressed=private_duration), "average_journey_time_ashore_minutes": status(sum(journey_intervals)/len(journey_intervals) if journey_intervals else None, suppressed=bool(company_id and journey_intervals and len(duration_people)<threshold())), "welfare_service_bookings": "unavailable", "distinct_crew": status(len(people) if complete_people else None)},
        "recorded_calls": recorded,
        # By port call. Every other figure here is by the date the event happened.
        "shore_leave": by_call,
        "calls_with_shore_leave_share": (
            len(call_ids) * 100 / recorded if recorded else None
        ),
        "crew_participation": seats,
        "distinct_crew": len(people) if complete_people else None,
        "completed_journeys": completed_journeys,
        "participation_unit": "Passenger seats on commenced rides. Repeat passengers can count again.",
        "calls_with_shore_leave": len(call_ids),
        "average_journey_time_ashore_minutes": (sum(journey_intervals)/len(journey_intervals) if journey_intervals and (not company_id or len(duration_people)>=threshold()) else None),
        "journey_duration_sample_people": len(duration_people) if not company_id or len(duration_people)>=threshold() else None,
        "completed_ashore_journeys": len(journey_intervals),
        "journey_duration_coverage": "Mean per completed recorded pickup-to-port journey. Requires five distinct linked people for company statistics. Taxi completion does not prove vessel boarding.",
        "average_time_ashore_minutes": (
            sum(minutes) / len(minutes) if minutes and not private_duration else None
        ),
        "duration_sample_people": None if private_duration else len(minutes),
        "duration_coverage": "Recorded complete pickup-to-port intervals for linked people. Overlaps are merged. Unfinished and unlinked intervals are excluded.",
        "facilities_visited": facilities,
        "welfare_service_bookings": None,
        "service_coverage": "No approved service-category mapping is recorded. Reached facilities are not completed service orders.",
        "calls": [dict(r._mapping) for r in displayed],
        "calls_total": call_total,
        "call_offset": call_offset,
        "call_limit": call_limit,
    }


def reviews_query(
    db,
    start,
    end,
    company_id=None,
    port_id=None,
    vessel_id=None,
    country_code=None,
    review_type=None,
    provider_id=None,
    call_id=None,
    per_port_periods=None,
):
    if company_id and start is not None and per_port_periods is None:
        start, end = month_window(start, end)
    query = (
        db.query(BookingReview)
        .join(CabBooking, CabBooking.id == BookingReview.booking_id)
        .join(VesselCall, VesselCall.id == CabBooking.vessel_call_id)
        .filter(
            resolved_origin(CabBooking),

        )
    )
    if start is not None:
        query = query.filter(port_period_clause(VesselCall.port_id, BookingReview.created_at, start, end, per_port_periods))
    if port_id:
        query = query.filter(VesselCall.port_id == port_id)
    if vessel_id:
        query = query.filter(CabBooking.vessel_id == vessel_id)
    if call_id is not None:
        query = query.filter(CabBooking.vessel_call_id == call_id)
    if company_id:
        query = tenure_scoped(
            db,
            query,
            company_id=company_id,
            vessel_column=CabBooking.vessel_id,
            occurred_column=BookingReview.created_at,
            include_declared=True,
        )
    query = filter_country(query, VesselCall.port_id, country_code)
    if review_type:
        if review_type not in ("driver", "facility_stop"):
            raise HTTPException(422, "Choose driver or facility_stop reviews.")
        query = query.filter(BookingReview.review_type == review_type)
    if provider_id is not None:
        query = query.filter(
            func.coalesce(CabBooking.provider_id, CabBooking.aggregator_id)
            == provider_id
        )
    return query


def review_summary(
    db,
    start,
    end,
    company_id=None,
    port_id=None,
    vessel_id=None,
    country_code=None,
    review_type=None,
    provider_id=None,
    call_id=None,
    per_port_periods=None,
):
    query = reviews_query(
        db,
        start,
        end,
        company_id,
        port_id,
        vessel_id,
        country_code,
        review_type,
        provider_id,
        call_id,
        **({"per_port_periods": per_port_periods} if per_port_periods is not None else {}),
    )
    from app.services.company_review_statistics import summarize_review_rows

    rows = list(query.yield_per(500))
    if company_id:
        rows = company_review_publication(db, rows, company_id)
    return summarize_review_rows(rows, suppress=bool(company_id))


def review_variant(row):
    import json
    b = row.booking
    return json.dumps((b.provider_id or b.aggregator_id, row.review_type, row.facility_name, row.rating, screened_text(row.review_text)))


def review_cell(row):
    from sqlalchemy.orm import object_session
    from zoneinfo import ZoneInfo
    from app.services.port_time import strict_port_timezone
    db = object_session(row)
    booking = row.booking
    call = db.get(VesselCall, booking.vessel_call_id) if booking.vessel_call_id else None
    zone = strict_port_timezone(db, port_id=call.port_id, port_name=call.port_name) if call else None
    return ((aware(row.created_at).astimezone(ZoneInfo(zone)).strftime("%Y-%m") if zone else None),
            call.port_id if call else None, booking.vessel_id)


def safe_review_rows(rows):
    return eligible_rows([row for row in rows if review_cell(row)[0] is not None],
        person=lambda row: row.crew_id, cell=review_cell, variant=review_variant)


def company_review_publication(db, rows, company_id, whole_cells=True):
    cache = db.info.setdefault("welfare_review_publication", {})
    if company_id not in cache:
        universe = reviews_query(db, None, None, company_id).all()
        cells = {}
        for row in universe:
            cells.setdefault(review_cell(row), set()).add(row.id)
        cache[company_id] = ({r.id for r in safe_review_rows(universe)}, cells)
    safe_ids, cells = cache[company_id]
    if whole_cells:
        selected = {row.id for row in rows}
        safe_ids = safe_ids & {identifier for members in cells.values() if members <= selected for identifier in members}
    return [r for r in rows if r.id in safe_ids]
