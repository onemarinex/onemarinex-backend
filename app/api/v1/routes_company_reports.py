"""Company-scoped previews, immutable report snapshots and PDF/CSV history."""

from typing import Literal, Optional
from datetime import date, datetime, timedelta, timezone
import base64, csv, hashlib, io, json
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import or_, func, and_
from sqlalchemy.orm import Session
from app.db.session import get_db
from app.db.models.company_disclosure import CompanyManagementReport
from app.db.models.company_profile import CompanyProfile
from app.db.models.shipping_company import CompanyAuditEvent, VesselRoleClaim
from app.services.company_claims import claim_intervals_cover
from app.services.company_fleet_identity import claim_matches_vessel, operational_ids, claims_by_vessel
from app.db.models.vessel_call import VesselCall
from app.db.models.port import Port
from app.db.models.welfare_publication import WelfarePublishedResponse
from app.api.v1.routes_auth import get_current_user
from app.api.v1.routes_shipping_company import current_company_member
from app.api.v1.routes_company_intelligence import (
    calls_query,
    call_out,
    call_metrics,
    call_metrics_many,
    selected_call,
    PORTAL_METRIC_VERSION,
    aware,
)
from app.api.v1.routes_welfare import selected_rows, statistics, month_window
from app.services.company_metrics import DICTIONARY_VERSION
from app.services.company_aggregates import Period
from app.services.company_pdf import render_report
from app.services.company_pdf_components import period as display_period
from app.services.company_report_templates import REPORT_TYPES, SECTIONS, report_options, report_catalogue
from app.services.welfare_scope import filter_country
from app.services.welfare_analytics import operational, review_summary
from app.services.port_time import strict_port_timezone
from app.services.report_time import local_period, port_period_clause, stamp, report_zone, clock_rows, validate_local_dates

router = APIRouter()
TYPES = REPORT_TYPES


class ReportIn(BaseModel):
    model_config = {"extra": "forbid"}
    report_type: Literal["EXECUTIVE", "FLEET", "PORT", "CALL", "WELFARE", "SAFETY"]
    start: datetime
    end: datetime
    vessel_id: Optional[int] = None
    port_id: Optional[int] = None
    call_id: Optional[int] = None
    country_code: Optional[str] = Field(default=None, max_length=7)
    configuration: Optional[dict] = None
    local_start_date: Optional[date] = None
    local_end_date: Optional[date] = None

    @model_validator(mode="after")
    def local_calendar_pair(self):
        if (self.local_start_date is None) != (self.local_end_date is None):
            raise ValueError("Provide both local report dates.")
        if self.local_start_date is not None and (self.local_end_date <= self.local_start_date
                or (self.local_end_date-self.local_start_date).days > 1096):
            raise ValueError("Choose a local calendar interval of at most three years, with an exclusive end date.")
        return self


def report_port_periods(db, company_id, body):
    if body.local_start_date is None:
        return body, None, None
    # Reviews can be submitted after a call closes; retain every authorized source port.
    query = calls_query(db, company_id)
    if body.port_id is not None:
        query = query.filter(VesselCall.port_id == body.port_id)
    if body.vessel_id is not None:
        query = query.filter(VesselCall.vessel_id == body.vessel_id)
    if body.call_id is not None:
        selected_call(db, company_id, body.call_id)
        query = query.filter(VesselCall.id == body.call_id)
    query = filter_country(query, VesselCall.port_id, body.country_code)
    ports = list(query.with_entities(VesselCall.port_id, VesselCall.port_name).distinct())
    if not ports and body.port_id is not None:
        ports = [(body.port_id, None)]
    if not ports:
        raise HTTPException(422, "Select a port with a recorded timezone for local-calendar reporting.")
    windows, clocks = {}, {}
    for port_id, port_name in ports:
        zone = strict_port_timezone(db, port_id=port_id)
        if port_id is None or zone is None:
            raise HTTPException(422, "A port in this report has no reviewed timezone. Record its timezone before local-calendar reporting.")
        windows[port_id] = local_period(body.local_start_date, body.local_end_date, zone)
        clocks[port_id] = {"port_id": port_id, "port_name": db.get(Port, port_id).name, "timezone": zone}
    body = body.model_copy(update={"start": min(window.start for window in windows.values()),
                                   "end": max(window.end for window in windows.values())})
    return body, windows, list(clocks.values())


def prepare(db, company, body):
    try:
        configuration = report_options(body.report_type, body.configuration)
    except (ValueError, TypeError) as exc:
        raise HTTPException(422, str(exc)) from None
    if (
        body.start.tzinfo is None
        or body.end.tzinfo is None
        or not body.start < body.end
        or (body.end - body.start).days > 1096
    ):
        raise HTTPException(
            422, "Choose a valid time range of at most three years, with time zones."
        )
    if body.report_type == "CALL" and body.call_id is None:
        raise HTTPException(422, "Select the exact port call.")
    if body.call_id is not None and body.report_type != "CALL":
        raise HTTPException(
            422,
            "An exact call filter is available only for the Vessel / Port Call template.",
        )
    body, per_port_periods, port_clocks = report_port_periods(db, company.id, body)
    query = calls_query(db, company.id).filter(
        VesselCall.started_at < min(body.end, datetime.now(timezone.utc)),
        func.coalesce(VesselCall.ended_at, func.now()) > body.start,
        port_period_clause(VesselCall.port_id, VesselCall.started_at, body.start, body.end, per_port_periods, VesselCall.ended_at),
    )
    period_claims = db.query(VesselRoleClaim.id).filter(
        VesselRoleClaim.company_id == company.id,
        claim_matches_vessel(VesselCall.vessel_id),
        VesselRoleClaim.status.in_(("APPROVED", "AUTO_ACCEPTED")),
        VesselRoleClaim.revoked_at.is_(None),
        VesselRoleClaim.effective_start < body.end,
        or_(
            VesselRoleClaim.effective_end.is_(None),
            VesselRoleClaim.effective_end > body.start,
        ),
    )
    if per_port_periods is not None:
        period_claims = period_claims.filter(or_(*(and_(VesselCall.port_id == port,
            VesselRoleClaim.effective_start < window.end,
            or_(VesselRoleClaim.effective_end.is_(None), VesselRoleClaim.effective_end > window.start))
            for port, window in per_port_periods.items())))
    query = query.filter(period_claims.exists())
    if body.vessel_id is not None:
        query = query.filter_by(vessel_id=body.vessel_id)
    if body.port_id is not None:
        query = query.filter_by(port_id=body.port_id)
    if body.call_id is not None:
        selected_call(db, company.id, body.call_id)
        query = query.filter_by(id=body.call_id)
    query = filter_country(query, VesselCall.port_id, body.country_code)
    calls = query.order_by(VesselCall.started_at, VesselCall.id).all()
    if len(calls) > 2000:
        raise HTTPException(422, "Narrow the report scope to at most 2,000 calls.")
    analytics_periods = per_port_periods
    if analytics_periods is None:
        source_ports = calls_query(db, company.id)
        if body.port_id is not None:
            source_ports = source_ports.filter(VesselCall.port_id == body.port_id)
        if body.vessel_id is not None:
            source_ports = source_ports.filter(VesselCall.vessel_id == body.vessel_id)
        if body.call_id is not None:
            source_ports = source_ports.filter(VesselCall.id == body.call_id)
        source_ports = filter_country(source_ports, VesselCall.port_id, body.country_code)
        analytics_periods = {identifier: Period(body.start, body.end) for identifier, in source_ports.with_entities(VesselCall.port_id).distinct()}
    profile = db.get(CompanyProfile, company.id)
    payload = {
        "report_type": body.report_type,
        "data_mode": "LIVE",
        "time_presentation_version": 1,
        "configuration": configuration,
        "title": TYPES[body.report_type],
        "company_id": company.id,
        "company_name": company.legal_name,
        "generated_at": datetime.now(timezone.utc),
        "period": {"start": body.start, "end": body.end},
        "filters": body.model_dump(),
        "metric_version": PORTAL_METRIC_VERSION,
        "source_dictionary_version": DICTIONARY_VERSION,
        "call_ids": [c.id for c in calls],
        "branding": {
            "name": company.legal_name,
            "logo": (
                "data:image/png;base64," + base64.b64encode(profile.logo_png).decode()
                if profile and profile.logo_png
                else None
            ),
        },
        "methodology": "Accepted company role periods and exact call records. Passenger-seat activity is not a distinct-person count. Missing sources are unavailable. No un-escalated safety records are included.",
        "coverage": {"recorded_calls": len(calls), "global_coverage_claim": False},
        "calls": [],
        "source_authorization": [],
    }
    if per_port_periods is not None:
        payload["local_calendar_period"] = {"start": body.local_start_date.isoformat(), "end": body.local_end_date.isoformat()}
        payload["port_timezones"] = port_clocks
        payload["port_periods"] = [{**clock, "start": per_port_periods[clock["port_id"]].start,
                                    "end": per_port_periods[clock["port_id"]].end} for clock in port_clocks]
    if "port_timezones" not in payload:
        payload["port_timezones"] = [{"port_id": identifier, "port_name": (db.get(Port, identifier).name if identifier and db.get(Port, identifier) else "Port not recorded"),
            "timezone": strict_port_timezone(db, port_id=identifier) if identifier else None} for identifier in analytics_periods]
    period = Period(body.start, body.end)
    metrics_by_call = {}
    groups = {}
    for call in calls:
        window = per_port_periods[call.port_id] if per_port_periods is not None else period
        groups.setdefault(window, []).append(call)
    for window, scoped_calls in groups.items():
        metrics_by_call.update(call_metrics_many(db, company.id, scoped_calls, window))
    accepted_claims = claims_by_vessel(db, company.id, [c.vessel_id for c in calls])
    for call in calls:
        call_period = per_port_periods[call.port_id] if per_port_periods is not None else period
        cutoff = min(
            aware(call.ended_at) if call.ended_at else datetime.now(timezone.utc),
            call_period.end,
        )
        claims = [claim for claim in accepted_claims.get(call.vessel_id, [])
                  if aware(claim.effective_start) < cutoff and (
                      claim.effective_end is None or aware(claim.effective_end) > max(aware(call.started_at), call_period.start))]
        intervals = [
            {
                "start": max(aware(claim.effective_start), aware(call.started_at), call_period.start),
                "end": (
                    min(aware(claim.effective_end), cutoff)
                    if claim.effective_end
                    else cutoff
                ),
            }
            for claim in claims
        ]
        payload["source_authorization"].append(
            {"vessel_id": call.vessel_id, "intervals": intervals}
        )
        row = call_out(db, company.id, call, metrics=False)
        row["port_timezone"] = strict_port_timezone(db, port_id=call.port_id, port_name=row["port_name"])
        row["timezone"] = row["port_timezone"]
        row["metrics"] = metrics_by_call[call.id]
        payload["calls"].append(row)
    payload["summary"] = {
        "recorded_vessels": len({c.vessel_id for c in calls}),
        "recorded_ports": len({c.port_id for c in calls if c.port_id is not None}),
        "calls_without_port": sum(c.port_id is None for c in calls),
        "recorded_calls": len(calls),
        "booked_rides": sum(
            c["metrics"]["total_booked_rides"] for c in payload["calls"]
        ),
        "started_passenger_seats": sum(
            c["metrics"]["crew_participation"] for c in payload["calls"]
        ),
    }
    payload["executive_summary"] = (
        f"Recorded calls: {len(calls)}. Vessels: {payload['summary']['recorded_vessels']}. "
        f"Ports: {payload['summary']['recorded_ports']}. "
        "Only recorded activity inside accepted company tenure is included. Automatic acceptance is a declaration, not independent verification. Zero activity does not prove no shore leave occurred."
    )
    if body.report_type in ("FLEET", "PORT"):
        key = "vessel" if body.report_type == "FLEET" else "port"
        groups = {}
        for call in payload["calls"]:
            identity = call[key + "_id"]
            group = groups.setdefault(
                identity,
                {
                    "name": call[key + "_name"],
                    "recorded_calls": 0,
                    "booked_rides": 0,
                    "started_passenger_seats": 0,
                },
            )
            group["recorded_calls"] += 1
            group["booked_rides"] += call["metrics"]["total_booked_rides"]
            group["started_passenger_seats"] += call["metrics"]["crew_participation"]
        payload["comparison"] = {
            "dimension": key,
            "rows": sorted(groups.values(), key=lambda r: r["name"] or ""),
        }
    needs_welfare = bool(set(configuration["sections"]) & {"executive_summary", "shore_leave", "crew_experience", "obstacles", "service_ratings"})
    from app.services.company_report_data import publication_for_report

    if needs_welfare:
        # Reviews use their own recorded timestamp and can follow a closed call.
        # Retain the original authorized report-period scope, even when that
        # source call no longer intersects the reporting calendar period.
        source_calls = calls_query(db, company.id)
        if body.port_id is not None:
            source_calls = source_calls.filter(VesselCall.port_id == body.port_id)
        if body.vessel_id is not None:
            source_calls = source_calls.filter(VesselCall.vessel_id == body.vessel_id)
        if body.call_id is not None:
            source_calls = source_calls.filter(VesselCall.id == body.call_id)
        source_calls = filter_country(source_calls, VesselCall.port_id, body.country_code)
        source_vessels = {call.vessel_id for call in source_calls}
        source_claims = db.query(VesselRoleClaim).filter(
            VesselRoleClaim.company_id == company.id,
            VesselRoleClaim.status.in_(("APPROVED", "AUTO_ACCEPTED")),
            VesselRoleClaim.revoked_at.is_(None),
            VesselRoleClaim.effective_start < body.end,
            or_(
                VesselRoleClaim.effective_end.is_(None),
                VesselRoleClaim.effective_end > body.start,
            ),
        )
        for claim in source_claims:
            for vessel_id in set(operational_ids(db, claim)) & source_vessels:
                payload["source_authorization"].append(
                  {
                    "vessel_id": vessel_id,
                    "intervals": [
                        {
                            "start": max(aware(claim.effective_start), body.start),
                            "end": (
                                min(aware(claim.effective_end), body.end)
                                if claim.effective_end
                                else body.end
                            ),
                        }
                    ],
                  }
                )
        payload["operations"] = operational(
            db, body.start, body.end, company.id, body.port_id, body.vessel_id, body.country_code, call_id=body.call_id, per_port_periods=analytics_periods
        )
        payload["operations"]["average_time_ashore_minutes"] = payload["operations"].get("average_journey_time_ashore_minutes")
        payload["operations"]["duration_coverage"] = payload["operations"].get("journey_duration_coverage")
        for display_key in ("calls", "calls_total", "call_offset", "call_limit"):
            payload["operations"].pop(display_key, None)
        payload["service_reviews"] = review_summary(
            db, body.start, body.end, company.id, body.port_id, body.vessel_id, body.country_code, call_id=body.call_id, per_port_periods=analytics_periods
        )
    if needs_welfare:
        surveys = selected_rows(
            db, body.start, body.end, company.id, body.port_id, body.vessel_id, body.country_code,
            local_start_date=body.local_start_date, local_end_date=body.local_end_date
        )
        if body.call_id is not None:
            surveys = surveys.filter(WelfarePublishedResponse.vessel_call_id == body.call_id)
        survey_rows = list(surveys.yield_per(500))
        payload["survey"] = statistics(survey_rows, True, publication_for_report(db, company.id, body))
        from app.services.welfare_publication import published_month_period
        payload["survey"]["port_periods"] = published_month_period(survey_rows)
        payload["survey"]["period_note"] = "Survey figures use frozen closed calendar months at each port, with full-month company tenure. Latest answers use experience month then frozen within-month order. Older, open-month and exact-call survey results are withheld."
    from app.services.company_report_data import enrich

    enrich(db, company, body, payload, calls, per_port_periods=analytics_periods)
    return jsonable_encoder(payload)


@router.get("/types")
def types(context=Depends(current_company_member)):
    return report_catalogue()


@router.get("/options")
def options(db: Session = Depends(get_db), context=Depends(current_company_member)):
    from app.api.v1.routes_welfare import scope_options

    return {"types": report_catalogue(), "sections": [{"code": key, "label": label} for key, label in SECTIONS.items()],
            "scope": scope_options(db, context[0].id)}


@router.get("/calls")
def call_options(country_code: Optional[str] = None, port_id: Optional[int] = None,
                 vessel_id: Optional[int] = None, start: Optional[datetime] = None,
                 end: Optional[datetime] = None, search: str = Query("", max_length=120),
                 local_start_date: Optional[date] = None, local_end_date: Optional[date] = None,
                 offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=100),
                 db: Session = Depends(get_db), context=Depends(current_company_member)):
    query = calls_query(db, context[0].id)
    if validate_local_dates(local_start_date, local_end_date):
        left = datetime.combine(local_start_date, datetime.min.time(), timezone.utc)
        right = datetime.combine(local_end_date, datetime.min.time(), timezone.utc)
        body = ReportIn(report_type="FLEET", start=left, end=right, port_id=port_id, vessel_id=vessel_id,
            country_code=country_code, local_start_date=local_start_date, local_end_date=local_end_date)
        body, windows, _ = report_port_periods(db, context[0].id, body)
        start, end = body.start, body.end
        query = query.filter(port_period_clause(VesselCall.port_id, VesselCall.started_at, start, end, windows, VesselCall.ended_at))
    if (start is None) != (end is None):
        raise HTTPException(422, "Supply both reporting period boundaries.")
    if start is not None:
        if start.tzinfo is None or end.tzinfo is None or not start < end or (end-start).days > 1096:
            raise HTTPException(422, "Choose a valid reporting period of at most three years, with time zones.")
        query = query.filter(VesselCall.started_at < end, func.coalesce(VesselCall.ended_at, func.now()) > start)
    if port_id is not None:
        query = query.filter(VesselCall.port_id == port_id)
    if vessel_id is not None:
        query = query.filter(VesselCall.vessel_id == vessel_id)
    query = filter_country(query, VesselCall.port_id, country_code)
    if search.strip():
        term = "%" + search.strip().replace("%", "\\%").replace("_", "\\_") + "%"
        query = query.filter(or_(VesselCall.vessel_name.ilike(term, escape="\\"),
                                 VesselCall.imo_number.ilike(term, escape="\\"),
                                 VesselCall.port_name.ilike(term, escape="\\")))
    return {"items": [{"id": call.id, "vessel_id": call.vessel_id, "vessel_name": call.vessel_name,
                       "imo_number": call.imo_number, "port_id": call.port_id, "port_name": call.port_name,
                       "started_at": call.started_at, "ended_at": call.ended_at}
                      for call in query.order_by(VesselCall.started_at.desc(), VesselCall.id.desc()).offset(offset).limit(limit)],
            "total": query.count(), "offset": offset, "limit": limit}


@router.post("/preview")
def preview(
    body: ReportIn,
    db: Session = Depends(get_db),
    context=Depends(current_company_member),
):
    return prepare(db, context[0], body)


@router.post("", status_code=201)
def generate(
    body: ReportIn,
    db: Session = Depends(get_db),
    context=Depends(current_company_member),
    actor=Depends(get_current_user),
):
    payload = prepare(db, context[0], body)
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    row = CompanyManagementReport(
        company_id=context[0].id,
        report_type=body.report_type,
        payload=payload,
        payload_sha256=digest,
        created_by_user_id=actor.id,
    )
    db.add(row)
    db.flush()
    db.add(
        CompanyAuditEvent(
            company_id=context[0].id,
            actor_user_id=actor.id,
            target_type="company_report",
            target_id=row.id,
            action="report_generated",
            after_state={"sha256": digest},
        )
    )
    db.commit()
    return {
        "id": row.id,
        "created_at": row.created_at,
        "payload_sha256": digest,
        "payload": payload,
    }


@router.get("")
def history(
    offset: int = Query(0, ge=0),
    limit: int = Query(25, ge=1, le=100),
    db: Session = Depends(get_db),
    context=Depends(current_company_member),
):
    q = db.query(CompanyManagementReport).filter_by(company_id=context[0].id)
    return {
        "items": [
            {
                "id": r.id,
                "title": TYPES[r.report_type],
                "created_at": r.created_at,
                "period": r.payload["period"],
                "local_calendar_period": r.payload.get("local_calendar_period"),
                "port_timezones": r.payload.get("port_timezones", []),
                "port_timezone": r.payload.get("port_timezone"),
            }
            for r in q.order_by(CompanyManagementReport.id.desc())
            .offset(offset)
            .limit(limit)
            .all()
        ],
        "total": q.count(),
        "offset": offset,
        "limit": limit,
    }


def load(db, company_id, report_id):
    row = (
        db.query(CompanyManagementReport)
        .filter_by(company_id=company_id, id=report_id)
        .first()
    )
    if row is None:
        raise HTTPException(404, "Report not found.")
    actual_digest = hashlib.sha256(
        json.dumps(row.payload, sort_keys=True).encode()
    ).hexdigest()
    if actual_digest != row.payload_sha256:
        raise HTTPException(
            409, "The saved report failed its integrity check. Regenerate it."
        )
    if row.payload.get("time_presentation_version") != 1 or "port_timezones" not in row.payload:
        raise HTTPException(403, "Regenerate this report with recorded port-local timezones.")
    # Frozen report clocks describe the recorded artifact. Registry corrections
    # affect new reports while current relationship checks below still govern access.
    # A snapshot cannot bypass a subsequent relationship revocation.
    call_ids = set(row.payload["call_ids"])
    authorized_calls = {r[0] for r in calls_query(db, company_id).filter(
        VesselCall.id.in_(call_ids)).with_entities(VesselCall.id)}
    if authorized_calls != call_ids:
        raise HTTPException(404, "Port call not found")
    original_scope = row.payload.get("source_authorization")
    if original_scope is None:
        raise HTTPException(403, "Regenerate this report under current access.")
    current_claims = claims_by_vessel(db, company_id, (s["vessel_id"] for s in original_scope))
    for source in original_scope:
        claims = current_claims.get(source["vessel_id"], [])
        for interval in source["intervals"]:
            if not claim_intervals_cover(
                claims,
                datetime.fromisoformat(interval["start"]),
                datetime.fromisoformat(interval["end"]),
            ):
                raise HTTPException(
                    403,
                    "This saved report includes a period outside your current approved access.",
                )
    from app.services.company_report_data import revalidate

    revalidate(db, company_id, row.payload)
    return row


def rows_for(payload):
    def label(key):
        return key.replace("_", " ").replace(".", " ").capitalize()

    def show(value):
        return "Unavailable" if value is None else str(value)

    rows = [
        ("Company", payload["company_name"]),
        ("Reporting dates (inclusive, port local)", display_period(payload)),
        (
            "Reporting period",
            stamp(payload["period"]["start"], timezone_name=report_zone(payload))
            + " to "
            + stamp(payload["period"]["end"], timezone_name=report_zone(payload))
            + " (end excluded)",
        ),
        ("Metric version", payload["metric_version"]),
        (
            "Data coverage",
            str(payload["coverage"]["recorded_calls"]) + " recorded calls",
        ),
        ("Methodology", payload["methodology"]),
        ("Executive summary", payload.get("executive_summary", "Unavailable")),
    ]
    for zone, dates, generated in clock_rows(payload):
        rows += [("Port timezone", zone), ("Port-local reporting dates", dates), ("Generated at port", generated)]
    rows.extend((label(k), show(v)) for k, v in payload.get("summary", {}).items())
    if "shore_leave_rollup" in payload:
        rows.append(("Shore leave closing-call totals", "Passenger seats may include repeat trips"))
        rows.extend((label(k), show(v)) for k, v in payload["shore_leave_rollup"].items())
    comparison = payload.get("comparison")
    if comparison:
        for row in comparison["rows"]:
            rows.append((label(comparison["dimension"]) + " comparison", row["name"]))
            rows.extend((label(k), show(v)) for k, v in row.items() if k != "name")
    for call in payload["calls"]:
        rows += [
            ("Vessel / port", call["vessel_name"] + " / " + call["port_name"]),
            ("Handling agent", call["agent"]),
            ("ETA", stamp(call["eta"], timezone_name=call.get("port_timezone") or call.get("timezone"))),
            ("ETD", stamp(call["etd"], timezone_name=call.get("port_timezone") or call.get("timezone"))),
            ("Call status", call["status"]),
        ]
        if call["metrics"].get("shore_leave_rollup"):
            rows.extend(("Shore leave " + label(k), show(v))
                        for k, v in call["metrics"]["shore_leave_rollup"].items())
        rows.extend(
            (label(k), stamp(v, timezone_name=call.get("port_timezone") or call.get("timezone")) if k == "as_of" else show(v))
            for k, v in call["metrics"].items() if k != "shore_leave_rollup"
        )
    if "operations" in payload:
        rows.extend(
            (label(k), show(v))
            for k, v in payload["operations"].items()
            if k != "calls"
        )
    if "survey" in payload:
        survey = payload["survey"]
        if survey.get("period"):
            rows.append(("Survey coverage dates (port local)", display_period({"period": survey["period"], "port_timezone": report_zone(payload)})))
        for coverage in survey.get("port_periods", []):
            rows.append(("Survey coverage at port", str(coverage["port_id"]) + ": " + display_period({"period": coverage, "port_timezone": coverage["timezone"]})))
        if survey.get("status") == "no_responses":
            rows.append(("Crew survey", "No responses"))
        elif survey["suppressed"]:
            rows.append(
                ("Crew survey", "Withheld under survey privacy rules.")
            )
        else:
            rows.append(("Survey respondents", survey["respondents"]))
            for key in (
                "obstacles",
                "extra_charge_requested",
                "unable_to_go_ashore",
                "satisfaction",
            ):
                rate = survey.get(key) or {}
                value = (
                    "No responses" if rate.get("status") == "no_responses" else
                    "Withheld under survey privacy rules."
                    if rate.get("suppressed")
                    else (
                        f"{rate['numerator']} / {rate['denominator']} ({rate['percent']}%)"
                        if rate.get("percent") is not None
                        else "Unavailable. No eligible answers."
                    )
                )
                rows.append((label(key), value))
            for barrier in survey["barriers"]:
                rows.append(
                    (
                        "Reported barrier: "
                        + (barrier.get("label") or label(barrier.get("code", "not_recorded"))),
                        barrier["respondents"],
                    )
                )
        rows.append(("Survey coverage", survey["coverage"]))
    for group in payload.get("service_reviews", {}).get("groups", []):
        rows.append(
            (
                label(group["type"]) + " service reviews",
                (
                    "Withheld. Fewer than five reviewers."
                    if group["suppressed"]
                    else f"{group['reviews']} reviews; average {group['average_rating']:.2f} / 5"
                ),
            )
        )
    return rows


@router.get("/{report_id}")
def stored(
    report_id: int,
    db: Session = Depends(get_db),
    context=Depends(current_company_member),
    actor=Depends(get_current_user),
):
    row = load(db, context[0].id, report_id)
    db.add(
        CompanyAuditEvent(
            company_id=context[0].id,
            actor_user_id=actor.id,
            target_type="company_report",
            target_id=row.id,
            action="report_viewed",
        )
    )
    db.commit()
    return {"id": row.id, "payload_sha256": row.payload_sha256, "payload": row.payload}


@router.get("/{report_id}/export")
def export(
    report_id: int,
    format: Literal["pdf", "csv"] = "pdf",
    db: Session = Depends(get_db),
    context=Depends(current_company_member),
    actor=Depends(get_current_user),
    inline: bool = False,
):
    row = load(db, context[0].id, report_id)
    try:
        data, media = export_bytes(row.payload, format)
    except Exception:
        # Record only what happened: an attempted export that produced no file.
        db.rollback()
        record_export(db, context[0].id, actor.id, report_id, "report_export_failed", format, inline)
        raise HTTPException(500, "The report export could not be produced. Try again.") from None
    record_export(db, context[0].id, actor.id, row.id, "report_exported", format, inline)
    return Response(
        data,
        media_type=media,
        headers={
            "Content-Disposition": f'{"inline" if inline else "attachment"}; filename="company-report-{row.id}.{format}"',
            "Cache-Control": "no-store",
        },
    )


def record_export(db, company_id, actor_id, report_id, action, format, inline):
    db.add(
        CompanyAuditEvent(
            company_id=company_id,
            actor_user_id=actor_id,
            target_type="company_report",
            target_id=report_id,
            action=action,
            after_state={"format": format, "inline": inline},
        )
    )
    db.commit()


def export_bytes(payload, format):
    if format == "pdf":
        return render_report(payload), "application/pdf"

    def safe(v):
        value = str(v)
        return (
            "'" + value
            if value.lstrip().startswith(("=", "+", "-", "@", "\t", "\r"))
            else value
        )

    text = io.StringIO()
    writer = csv.writer(text)
    writer.writerow(["Field", "Value"])
    writer.writerows((safe(k), safe(v)) for k, v in rows_for(payload))
    return text.getvalue().encode("utf-8-sig"), "text/csv"


@router.get("/{report_id}/preview.pdf")
def pdf_preview(report_id: int, db: Session = Depends(get_db), context=Depends(current_company_member), actor=Depends(get_current_user)):
    # The exact saved snapshot and renderer are shared with the download.
    # Authorization is checked on each request, including a stale open preview.
    return export(report_id, "pdf", db, context, actor, inline=True)


from app.api.v1.routes_company_demo_reports import router as demo_report_router

router.include_router(demo_report_router)
