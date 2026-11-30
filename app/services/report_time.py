"""Port-local report presentation and half-open calendar windows."""
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import and_, false, or_

from app.services.company_aggregates import Period


def local_period(start_date, end_date, timezone_name):
    zone = ZoneInfo(timezone_name)
    return Period(datetime.combine(start_date, time.min, zone).astimezone(timezone.utc),
                  datetime.combine(end_date, time.min, zone).astimezone(timezone.utc))


def port_period_clause(port_column, occurred_column, start, end, per_port_periods=None, ended_column=None):
    def interval(left, right):
        if ended_column is not None:
            return and_(occurred_column < right, or_(ended_column.is_(None), ended_column > left))
        return and_(occurred_column >= left, occurred_column < right)
    if per_port_periods is None:
        return interval(start, end)
    return or_(*(and_(port_column == port, interval(window.start, window.end))
                 for port, window in per_port_periods.items())) if per_port_periods else false()


def stamp(value, date_only=False, timezone_name=None):
    if not value:
        return "Not recorded"
    try:
        moment = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if moment.tzinfo is None:
            return "Time unavailable"
        if not timezone_name:
            return "Port timezone unavailable"
        local = moment.astimezone(ZoneInfo(timezone_name))
        if date_only:
            return local.strftime("%d %b %Y")
        offset = local.strftime("%z")
        return local.strftime("%d %b %Y %H:%M") + f" ({timezone_name}, {offset[:3]}:{offset[3:]})"
    except (TypeError, ValueError, ZoneInfoNotFoundError):
        return "Port time unavailable"


def report_zone(payload):
    entries = payload.get("port_timezones")
    if entries is None:
        entries = payload.get("calls") or []
    zones = {entry.get("timezone") or entry.get("port_timezone") for entry in entries}
    if zones:
        return next(iter(zones)) if len(zones) == 1 and None not in zones else None
    return payload.get("port_timezone")


def period(payload):
    window = payload.get("period") or {}
    if not window:
        return "Period not provided"
    zone = report_zone(payload)
    if not zone:
        entries = payload.get("port_timezones") or []
        return "Per-port local dates; see port coverage" if len({row.get("timezone") for row in entries}) > 1 else "Port timezone unavailable"
    try:
        end = window.get("end")
        end = end if isinstance(end, datetime) else datetime.fromisoformat(str(end).replace("Z", "+00:00"))
        end -= timedelta(microseconds=1)
    except (TypeError, ValueError):
        end = None
    local_dates = payload.get("local_calendar_period")
    if local_dates:
        start = datetime.fromisoformat(local_dates["start"])
        stop = datetime.fromisoformat(local_dates["end"]) - timedelta(days=1)
        return f"{start:%d %b %Y} - {stop:%d %b %Y} ({zone})"
    return f"{stamp(window.get('start'), True, zone)} - {stamp(end, True, zone)} ({zone})"


def clock_rows(payload):
    entries = payload.get("port_timezones") or [{"timezone": report_zone(payload)}]
    seen, rows = set(), []
    for entry in entries:
        zone = entry.get("timezone")
        if zone in seen:
            continue
        seen.add(zone)
        context = {"period": payload.get("period"), "port_timezone": zone,
                   "local_calendar_period": payload.get("local_calendar_period")}
        rows.append([zone or "Port timezone unavailable", period(context), stamp(payload.get("generated_at"), timezone_name=zone)])
    return rows


def month_windows(payload, start, end, per_port_periods=None):
    """Calendar labels share names; their exact event windows belong to each port."""
    clocks = {row["port_id"]: row.get("timezone") for row in payload.get("port_timezones", [])}
    windows = per_port_periods if per_port_periods is not None else {port: Period(start, end) for port in clocks}
    valid = {port: window for port, window in windows.items() if clocks.get(port)}
    if not valid:
        return
    first = min(window.start.astimezone(ZoneInfo(clocks[port])).date().replace(day=1) for port, window in valid.items())
    last = max((window.end-timedelta(microseconds=1)).astimezone(ZoneInfo(clocks[port])).date().replace(day=1) for port, window in valid.items())
    cursor = first
    while cursor <= last:
        following = cursor.replace(year=cursor.year + (cursor.month == 12), month=cursor.month % 12 + 1)
        selected = {}
        for port, window in valid.items():
            month = local_period(cursor, following, clocks[port])
            left, right = max(month.start, window.start), min(month.end, window.end)
            if left < right:
                selected[port] = Period(left, right)
        if selected:
            yield cursor, following, selected
        cursor = following


def validate_local_dates(start_date, end_date):
    from fastapi import HTTPException
    if (start_date is None) != (end_date is None):
        raise HTTPException(422, "Provide both local calendar dates.")
    if start_date is not None and (end_date <= start_date or (end_date-start_date).days > 1096):
        raise HTTPException(422, "Choose a local calendar interval of at most three years, with an exclusive end date.")
    return start_date is not None
