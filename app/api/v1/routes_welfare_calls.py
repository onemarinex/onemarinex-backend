"""Scoped observed-call counts from existing operational records."""
from datetime import date, datetime, timedelta
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.v1.routes_auth import get_current_user
from app.db.models.user import User
from app.db.models.vessel_call import VesselCall
from app.db.models.welfare_profile import REPORT_GENERATED, WelfareProfileAudit
from app.db.session import get_db
from app.services.port_time import strict_port_timezone
from app.services.report_time import local_period
from app.services.shore_leave_figures import period_calls, summarise
from app.services.welfare_access import approved_ports, current_welfare_member, may_access_welfare_aggregate
from app.services.welfare_activity import activity, facility_visits, month_list, scoped_calls, survey_coverage
from app.services.welfare_call_records import LIMITATIONS, SOURCE, query_recorded_calls

router = APIRouter()
MONTH = r"^20\d\d-(0[1-9]|1[0-2])$"
# The approved module, data category and level behind each analytical section, in dashboard order.
SECTION_GRANTS = {
    0: [("overview", "calls", "port")],
    1: [("operations", "calls", "port")],
    2: [("facilities", "facility_registry", "facility")],
    3: [("utilization", "facility_visits", "facility"), ("experience", "survey", "port")],
    4: [("participation", "survey", "port")],
}


def _ports_for(db, user, organization_id, grant, port_id=None, export=False):
    """The approved ports a request covers, or 403: one named port, or every port in the scope."""
    _, _, scope = current_welfare_member(db, organization_id=organization_id, user_id=user.id)
    ports = [port for port in approved_ports(db, organization_id, scope) if port_id in (None, port.id)]
    module, category, level = grant
    if not may_access_welfare_aggregate(db, user_id=user.id, organization_id=organization_id, module=module,
            data_category=category, aggregate_level=level, port_ids={port.id for port in ports}, export=export, lock=True):
        raise HTTPException(403, "This is not part of your organization's approved access.",
                            headers={"Cache-Control": "private, no-store"})
    return ports


@router.get("/activity")
def port_activity(organization_id: int, response: Response, section: Literal["overview", "operations"] = "overview",
                  end_month: str = Query(..., pattern=MONTH), months: int = Query(1, ge=1, le=12),
                  port_id: Optional[int] = Query(None, gt=0), db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Shared shore-leave figures for the approved ports: in total, per month and per port."""
    ports = _ports_for(db, user, organization_id, (section, "calls", "port"), port_id)
    response.headers["Cache-Control"] = "private, no-store"
    return activity(db, ports, month_list(end_month, months))


@router.get("/port-calls")
def port_calls(organization_id: int, response: Response, end_month: str = Query(..., pattern=MONTH),
               months: int = Query(1, ge=1, le=12), port_id: Optional[int] = Query(None, gt=0),
               db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """The vessel calls behind the activity totals. A separate call-level grant is required; no crew or journeys."""
    ports = _ports_for(db, user, organization_id, ("operations", "calls", "call"), port_id)
    rows, zones = scoped_calls(db, ports, month_list(end_month, months))
    names = {port.id: port.name for port in ports}
    response.headers["Cache-Control"] = "private, no-store"
    return [{"id": call.id, "vessel": call.vessel_name, "imo": call.imo_number, "port": names[call.port_id], "month": month,
             "state": "Departed" if call.ended_at else "Alongside", "arrival": call.started_at, "departure": call.ended_at,
             "timezone": zones[call.port_id]} for call, month in rows]


@router.get("/survey-coverage")
def coverage(organization_id: int, response: Response, end_month: str = Query(..., pattern=MONTH),
             months: int = Query(1, ge=1, le=12), port_id: Optional[int] = Query(None, gt=0),
             db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    ports = _ports_for(db, user, organization_id, ("participation", "survey", "port"), port_id)
    response.headers["Cache-Control"] = "private, no-store"
    return survey_coverage(db, ports, month_list(end_month, months))


@router.get("/facility-visits")
def visits(organization_id: int, response: Response, end_month: str = Query(..., pattern=MONTH),
           months: int = Query(1, ge=1, le=12), port_id: Optional[int] = Query(None, gt=0),
           facility_id: Optional[int] = Query(None, gt=0),
           db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    ports = _ports_for(db, user, organization_id, ("utilization", "facility_visits", "facility"), port_id)
    response.headers["Cache-Control"] = "private, no-store"
    return facility_visits(db, ports, month_list(end_month, months), facility_id)


class ReportIn(BaseModel):
    template: str = Field(min_length=1, max_length=120)
    detail: Literal["Summary", "Detailed"] = "Summary"
    format: Literal["pdf", "html", "xlsx"]
    sections: list[Literal[0, 1, 2, 3, 4]] = Field(min_length=1, max_length=5)
    end_month: str = Field(pattern=MONTH)
    months: int = Field(1, ge=1, le=12)
    port_id: Optional[int] = Field(None, gt=0)


@router.post("/reports")
def generate_report(organization_id: int, body: ReportIn, response: Response, db: Session = Depends(get_db),
                    user: User = Depends(get_current_user)):
    """The data for one report, only with the export right and only for approved sections. Each one is recorded."""
    from app.api.v1.routes_welfare_facility_view import public_facility, scoped_facilities
    from app.services.welfare_survey_analytics import scoped_survey_payload

    months, data, sections = month_list(body.end_month, body.months), {}, sorted(set(body.sections))
    after = (date.fromisoformat(f"{body.end_month}-01") + timedelta(days=31)).strftime("%Y-%m")
    for section in sections:
        denied = None
        for grant in SECTION_GRANTS[section]:
            try:
                ports = _ports_for(db, user, organization_id, grant, body.port_id, export=True)
            except HTTPException as refused:
                denied = refused
                continue
            module = grant[0]
            if module in ("overview", "operations"):
                data[module] = activity(db, ports, months)
            elif module == "facilities":
                data[module] = [{**public_facility(db, row, port.id), "port": port.name}
                                for port in ports for row in scoped_facilities(db, port.id).all()]
            elif module == "utilization":
                data[module] = facility_visits(db, ports, months)
            else:
                data[module] = scoped_survey_payload(db, organization_id=organization_id, user_id=user.id, module=module,
                    start_month=months[0], end_month=after, port_ids=[port.id for port in ports], export=True)
                if module == "participation":
                    data["survey_coverage"] = survey_coverage(db, ports, months)
        if denied and not any(grant[0] in data for grant in SECTION_GRANTS[section]):
            raise denied
    row = WelfareProfileAudit(organization_id=organization_id, actor_id=user.id, action=REPORT_GENERATED, previous={},
                              current={**body.model_dump(), "sections": sections})
    db.add(row)
    db.commit()
    response.headers["Cache-Control"] = "private, no-store"
    return {"id": row.id, "generated_at": row.created_at, "months": months, "sections": sections, "data": data}


@router.get("/reports")
def report_history(organization_id: int, response: Response, offset: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=100),
                   db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Who built which report. The files are not kept; the same report can be built again."""
    _, membership, scope = current_welfare_member(db, organization_id=organization_id, user_id=user.id)
    response.headers["Cache-Control"] = "private, no-store"
    if not scope.export_allowed or membership.role == "VIEWER":
        raise HTTPException(403, "Reports are not part of your approved access.", headers={"Cache-Control": "private, no-store"})
    query = db.query(WelfareProfileAudit, User).join(User, User.id == WelfareProfileAudit.actor_id).filter(
        WelfareProfileAudit.organization_id == organization_id, WelfareProfileAudit.action == REPORT_GENERATED)
    return {"total": query.count(), "items": [{"id": row.id, "generated_at": row.created_at,
        "generated_by": actor.name or actor.email, **row.current}
        for row, actor in query.order_by(WelfareProfileAudit.id.desc()).offset(offset).limit(limit)]}


@router.get("/observed-calls")
def observed_calls(organization_id: int, response: Response, start: datetime, end: datetime,
                   port_id: int = Query(..., gt=0), db: Session = Depends(get_db),
                   user: User = Depends(get_current_user), local_start_date: Optional[date] = None, local_end_date: Optional[date] = None):
    """Count source rows created within the period, not physical arrivals."""
    if not may_access_welfare_aggregate(db, user_id=user.id, organization_id=organization_id,
            module="overview", data_category="calls", aggregate_level="port", port_ids={port_id}, lock=True):
        raise HTTPException(status_code=403, detail="Welfare scope does not permit this port and metric.")
    count = query_recorded_calls(db, {port_id}, start, end, local_start_date=local_start_date, local_end_date=local_end_date).count()
    response.headers["Cache-Control"] = "private, no-store"
    return {
        "port_id": port_id, "start": start, "end": end,
        "recorded_call_rows": count if count else None,
        "coverage": "unknown", "source": SOURCE, "limitations": LIMITATIONS,
    }


@router.get("/shore-leave")
def shore_leave(organization_id: int, response: Response, port_id: int = Query(..., gt=0),
                month: str = Query(..., pattern=r"^20\d\d-(0[1-9]|1[0-2])$"), db: Session = Depends(get_db),
                user: User = Depends(get_current_user)):
    """The figures company and Super Admin screens show, for one approved port and port-local month."""
    if not may_access_welfare_aggregate(db, user_id=user.id, organization_id=organization_id,
            module="overview", data_category="calls", aggregate_level="port", port_ids={port_id}, lock=True):
        raise HTTPException(403, "Welfare scope does not permit this port and metric.",
                            headers={"Cache-Control": "private, no-store"})
    zone = strict_port_timezone(db, port_id=port_id)
    if not zone:
        raise HTTPException(422, "The port time zone is unavailable.")
    first = date.fromisoformat(f"{month}-01")
    window = local_period(first, (first + timedelta(days=31)).replace(day=1), zone)
    calls, live = period_calls(db.query(VesselCall).filter(VesselCall.port_id == port_id), window.start, window.end)
    response.headers["Cache-Control"] = "private, no-store"
    return {**summarise(db, calls.all(), screened=True), "live": live}


@router.get("/recorded-calls")
def recorded_calls(organization_id: int, response: Response, start: datetime, end: datetime,
                   port_id: int = Query(..., gt=0), offset: int = Query(0, ge=0),
                   limit: int = Query(25, ge=1, le=100), db: Session = Depends(get_db),
                   user: User = Depends(get_current_user), local_start_date: Optional[date] = None, local_end_date: Optional[date] = None):
    """A separate call-level grant is required; no crew or journey records are exposed."""
    if not may_access_welfare_aggregate(db, user_id=user.id, organization_id=organization_id,
            module="operations", data_category="calls", aggregate_level="call", port_ids={port_id}, lock=True):
        raise HTTPException(403, "Welfare scope does not permit call-level records at this port.",
                            headers={"Cache-Control": "private, no-store"})
    query = query_recorded_calls(db, {port_id}, start, end, local_start_date=local_start_date, local_end_date=local_end_date)
    total = query.count()
    rows = query.order_by(VesselCall.created_at.desc(), VesselCall.id.desc()).offset(offset).limit(limit).all()
    response.headers["Cache-Control"] = "private, no-store"
    return {"items": [{"record_id": row.id, "vessel_name": row.vessel_name, "imo_number": row.imo_number,
                       "created_at": row.created_at, "record_opened_at": row.started_at,
                       "record_closed_at": row.ended_at, "record_status": row.status,
                       "planned_arrival": row.eta, "planned_departure": row.etd} for row in rows],
            "total": total, "offset": offset, "limit": limit, "port_id": port_id,
            "start": start, "end": end, "coverage": "unknown", "source": SOURCE,
            "limitations": LIMITATIONS}
