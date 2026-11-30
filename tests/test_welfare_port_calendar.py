"""Calendar-day filters use each reviewed port's clock before querying source rows."""
from datetime import date, datetime, timezone

import pytest
from fastapi import HTTPException, Response

from test_welfare_access import db  # noqa: F401
from app.api.v1.routes_welfare import _calendar_periods, selected_rows
from app.api.v1.routes_welfare_calls import observed_calls
from app.db.models.port_rule import PortRule
from app.db.models.user import User
from app.db.models.vessel_call import VesselCall
from app.db.models.welfare_feedback import WelfareFeedback


def instant(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


def test_local_days_have_independent_port_boundaries(db):
    WelfareFeedback.__table__.create(db.bind)
    db.add(PortRule(port_name='Other', timezone='Asia/Dubai'))
    for identifier, port, at in [(1, 1, '2026-01-09T20:00:00Z'), (2, 2, '2026-01-09T20:00:00Z'),
                                 (3, 1, '2026-01-10T19:00:00Z'), (4, 2, '2026-01-10T19:00:00Z')]:
        db.add(WelfareFeedback(id=identifier, user_id=1, port_id=port, experience_at=instant(at), answers={}))
    db.flush()
    args = (db, instant('2026-01-10T00:00:00Z'), instant('2026-01-11T00:00:00Z'))
    rows = selected_rows(*args, local_start_date=date(2026, 1, 10), local_end_date=date(2026, 1, 11)).all()
    assert {row.id for row in rows} == {1, 2, 4}
    # Existing absolute-instant clients keep their explicit semantics.
    assert {row.id for row in selected_rows(*args).all()} == {3, 4}


@pytest.mark.parametrize('first,stop,hours', [('2026-03-08', '2026-03-09', 23), ('2026-11-01', '2026-11-02', 25)])
def test_dst_days_are_not_assumed_to_have_twenty_four_hours(db, first, stop, hours):
    db.add(PortRule(port_name='Example', timezone='America/New_York')); db.flush()
    periods = _calendar_periods(db, date.fromisoformat(first), date.fromisoformat(stop), 1)
    assert (periods[1].end-periods[1].start).total_seconds() == hours*3600


def test_recorded_call_count_uses_port_midnight_and_preserves_scope(db):
    VesselCall.__table__.create(db.bind)
    db.add(VesselCall(vessel_name='Recorded', port_id=1, created_at=instant('2026-01-09T20:00:00Z'), started_at=instant('2026-01-09T20:00:00Z')))
    db.flush()
    args = dict(organization_id=1, response=Response(), start=instant('2026-01-10T00:00:00Z'),
                end=instant('2026-01-11T00:00:00Z'), port_id=1, db=db, user=db.get(User, 1),
                local_start_date=date(2026, 1, 10), local_end_date=date(2026, 1, 11))
    assert observed_calls(**args)['recorded_call_rows'] == 1
    with pytest.raises(HTTPException) as denied:
        observed_calls(**{**args, 'port_id': 2})
    assert denied.value.status_code == 403


def test_missing_or_unpaired_calendar_context_fails_closed(db):
    with pytest.raises(HTTPException):
        _calendar_periods(db, date(2026, 1, 1), None, 1)
    db.add(PortRule(port_name='Example', timezone='Broken/Zone')); db.flush()
    with pytest.raises(HTTPException) as unavailable:
        _calendar_periods(db, date(2026, 1, 1), date(2026, 1, 2), 1)
    assert unavailable.value.status_code == 422
