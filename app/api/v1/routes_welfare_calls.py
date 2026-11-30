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
