"""Shared source contract for scoped operational records, not physical port arrivals."""
from datetime import datetime, timezone

from fastapi import HTTPException

from app.db.models.vessel_call import VesselCall

SOURCE = "operational vessel-call records by creation time"
LIMITATIONS = [
    "Coverage and feed freshness are not verified.",
    "Test and demonstration records cannot be identified from this source.",
    "Creation time is not an actual arrival or departure.",
    "No records does not establish zero port activity.",
]


def query_recorded_calls(db, port_ids, start, end, *, local_start_date=None, local_end_date=None):
    """Callers authorize the complete port set before querying or exporting."""
    if (not port_ids or any(type(port) is not int or port <= 0 for port in port_ids)
            or start.utcoffset() is None or end.utcoffset() is None):
        raise HTTPException(422, "Use approved ports and a timezone-aware reporting interval.")
    start, end = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
    if start >= end or end > datetime.now(timezone.utc) or (end - start).days > 1096:
        raise HTTPException(422, "Choose a completed reporting interval of at most three years.")
    periods = None
    if local_start_date is not None or local_end_date is not None:
        from datetime import date
        from app.services.port_time import strict_port_timezone
        from app.services.report_time import local_period
        try:
            left = local_start_date if isinstance(local_start_date, date) else date.fromisoformat(local_start_date)
            right = local_end_date if isinstance(local_end_date, date) else date.fromisoformat(local_end_date)
            if not left < right or (right-left).days > 1096:
                raise ValueError()
        except (TypeError, ValueError):
            raise HTTPException(422, "Use paired, valid port calendar dates.") from None
        periods = {}
        for port_id in port_ids:
            zone = strict_port_timezone(db, port_id=port_id)
            if not zone:
                raise HTTPException(422, "The port time zone is unavailable.")
            periods[port_id] = local_period(left, right, zone)
    from app.services.report_time import port_period_clause
    return db.query(VesselCall).filter(VesselCall.port_id.in_(port_ids),
        port_period_clause(VesselCall.port_id, VesselCall.created_at, start, end, periods))
