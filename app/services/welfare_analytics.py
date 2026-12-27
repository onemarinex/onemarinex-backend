"""Operational participation and service reviews. No welfare score is inferred."""

from datetime import timezone
from sqlalchemy import func
from fastapi import HTTPException
from app.db.models.cab_booking import CabBooking, BookingStatus
from app.db.models.booking_review import BookingReview
from app.db.models.vessel_call import VesselCall
from app.services.event_origin import resolved_origin
from app.services.company_aggregates import tenure_scoped
from app.services.welfare_scope import filter_country
from app.services.report_time import port_period_clause
from app.services.welfare_disclosure import threshold, month_window, eligible_rows, screened_text, status


def aware(dt):
    return dt.replace(tzinfo=timezone.utc) if dt and dt.tzinfo is None else dt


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
    from app.services.shore_leave_figures import _average, collect_journeys, period_calls, summarise
    # A report on one chosen call covers that call whenever it left.
    departed, live = (call_query, False) if call_id is not None else period_calls(call_query, start, end, per_port_periods)
    by_call = {**summarise(db, departed.all(), company_id), "live": live}
    calls = {call.id: call for call in call_query.filter(
        port_period_clause(VesselCall.port_id, VesselCall.started_at, start, end, per_port_periods, VesselCall.ended_at))}
    recorded = len(calls)

    def inside(call_id, moment):
        window = per_port_periods.get(calls[call_id].port_id) if per_port_periods is not None else None
        left, right = (window.start, window.end) if window else (start, end)
        return moment is not None and left <= moment < right

    # Starts and returns each count in the period they happened, whichever month the other fell in.
    journeys = collect_journeys(db, calls.values(), company_id)
    started = [j for j in journeys if inside(j.call_id, j.started_at)]
    finished = [j for j in journeys if inside(j.call_id, j.returned_at)]
    average = _average(finished, "full", screened=bool(company_id))
    # Distinct people are known only when every journey carried one passenger with a crew profile.
    people = frozenset().union(*(j.people for j in started if j.seats))
    distinct = len(people) if all(j.seats == 1 for j in started if j.seats) and all(isinstance(person, int) for person in people) else None
    activity = {}
    for j in started:
        if j.seats:
            row = activity.setdefault(j.call_id, {"participation": 0, "rides": 0})
            row["participation"] += j.seats
            row["rides"] += 1
    ordered = sorted(activity, key=lambda key: (aware(calls[key].started_at), key), reverse=True)
    duration = status(average["minutes"], suppressed=average["withheld"])
    return {
        "metric_states": {"average_time_ashore_minutes": duration, "average_journey_time_ashore_minutes": duration,
            "welfare_service_bookings": "unavailable", "distinct_crew": status(distinct)},
        "recorded_calls": recorded,
        # By port call. Every other figure here is by the date the event happened.
        "shore_leave": by_call,
        "calls_with_shore_leave_share": len(activity) * 100 / recorded if recorded else None,
        "crew_participation": sum(j.seats for j in started),
        "distinct_crew": distinct,
        "completed_journeys": len(finished),
        "participation_unit": "Passenger seats on started journeys, cabs and agency crew transfers. Repeat passengers can count again.",
        "calls_with_shore_leave": len(activity),
        "average_journey_time_ashore_minutes": average["minutes"],
        "average_time_ashore_minutes": average["minutes"],
        "completed_ashore_journeys": average["journeys"],
        "duration_sample_passengers": average["passengers"],
        "duration_coverage": "Pickup reached to Return to Port, one sample for each completed journey, in the period of the return. Withheld from companies when it covers too few people.",
        "facilities_visited": sum(len(j.facilities) for j in started),
        "welfare_service_bookings": None,
        "service_coverage": "No approved service-category mapping is recorded. Reached facilities are not completed service orders.",
        "calls": [{"call_id": key, "vessel_id": calls[key].vessel_id, "port_id": calls[key].port_id,
                   "vessel_name": calls[key].vessel_name, "port_name": calls[key].port_name, **activity[key]}
                  for key in ordered[call_offset:call_offset + call_limit]],
        "calls_total": len(activity),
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
