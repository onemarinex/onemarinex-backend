"""Scoped observed-call counts from existing operational records."""
from datetime import date, datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session

from app.api.v1.routes_auth import get_current_user
from app.db.models.user import User
from app.db.models.vessel_call import VesselCall
from app.db.session import get_db
from app.services.welfare_access import may_access_welfare_aggregate
from app.services.welfare_call_records import LIMITATIONS, SOURCE, query_recorded_calls

router = APIRouter()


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



@router.get("/shore-leave-month")
def shore_leave_month(
    organization_id: int, response: Response, month: str,
    port_id: Optional[int] = Query(None, gt=0),
    db: Session = Depends(get_db), user: User = Depends(get_current_user),
):
    """Closing-call aggregate for one closed port-local month.

    Only explicit crew-aggregate grants authorize this endpoint. It never
    returns names, individual assignments, or journey-level records.
    """
    from datetime import timezone
    from zoneinfo import ZoneInfo
    from app.db.models.welfare_organization import WelfareScopePort
    from app.db.models.port_geography import PortGeography
    from app.db.models.crew_assignment import CrewAssignment
    from app.services.welfare_access import current_welfare_member
    from app.services.welfare_survey_analytics import month_key
    from app.services.welfare_publication import next_month
    from app.services.welfare_disclosure import threshold
    from app.services.port_time import strict_port_timezone
    from app.services.shore_leave_rollup import call_rollup, roster_members_at, sum_rollups

    left = month_key(month)
    right = next_month(left)
    _, _, scope = current_welfare_member(db, organization_id=organization_id, user_id=user.id, lock=True)
    countries = scope.countries if isinstance(scope.countries, list) else []
    allowed = {row[0] for row in db.query(WelfareScopePort.port_id)
        .join(PortGeography, PortGeography.port_id == WelfareScopePort.port_id)
        .filter(WelfareScopePort.organization_id == organization_id,
                PortGeography.country_code.in_(countries)).with_for_update().all()}
    ports = {port_id} if port_id is not None else allowed
    if not ports or not ports <= allowed or not may_access_welfare_aggregate(
        db, user_id=user.id, organization_id=organization_id, module="overview",
        data_category="crew_aggregate", aggregate_level="port", port_ids=ports, lock=True,
    ):
        raise HTTPException(403, "Welfare scope does not permit this crew aggregate.")
    results = []
    all_rows = []
    complete = True
    now = datetime.now(timezone.utc)
    for pid in sorted(ports):
        zone_name = strict_port_timezone(db, port_id=pid)
        if not zone_name:
            raise HTTPException(409, "A reviewed port time zone is required.")
        zone = ZoneInfo(zone_name)
        # month_key supplies a UTC-tagged calendar date. Interpret its wall
        # clock as midnight at the port, then convert to UTC for the query.
        start = left.replace(tzinfo=zone).astimezone(timezone.utc)
        end = right.replace(tzinfo=zone).astimezone(timezone.utc)
        if end > now:
            raise HTTPException(422, "Choose a closed port-local month.")
        calls = db.query(VesselCall).filter(
            VesselCall.port_id == pid, VesselCall.status != "SCHEDULED",
            VesselCall.ended_at >= start, VesselCall.ended_at < end,
        ).all()
        people, metrics = set(), []
        for call in calls:
            rows = db.query(CrewAssignment).filter(CrewAssignment.vessel_call_id == call.id).all()
            # Count only linked profiles toward the disclosure threshold.
            # Unlinked manifest rows cannot establish distinct people across calls.
            for row in rows:
                if row.crew_profile_id and roster_members_at([row], call.ended_at, closing=True):
                    people.add(row.crew_profile_id)
            result = call_rollup(db, call, call.ended_at)
            if result is not None:
                metrics.append(result)
        if len(people) < threshold() or not metrics:
            results.append({"port_id": pid, "status": "insufficient_sample_or_coverage", "metrics": None})
            complete = False
            continue
        total = sum_rollups(metrics)
        if total["crew_onboard"] is None:
            results.append({"port_id": pid, "status": "incomplete_roster", "metrics": None})
            complete = False
            continue
        results.append({"port_id": pid, "status": "available", "metrics": total})
        all_rows.extend(metrics)
    response.headers["Cache-Control"] = "private, no-store"
    return {"month": month, "basis": "Calls closing in the port-local month. Crew is summed per call; passenger seats may repeat.",
            "ports": results, "total": sum_rollups(all_rows) if complete else None,
            "coverage": "Recorded calls and assignments only. Self-selected unmanaged assignments are not independently verified."}
