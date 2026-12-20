"""Crew booking round trips including overnight returns on the port clock."""
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from sqlalchemy import text

from app.api.v1 import routes_bookings, routes_crew as api, routes_drivers
from app.db.models.cab_booking import CabBooking
from app.db.models.port_rule import PortRule
from app.db.planned_return_schema import ensure_planned_return
from test_call_cab_quotes import env, request  # noqa: F401
import test_shore_leave_status_card as fixture


@pytest.mark.parametrize("value", ["00:30", "23:45", "01:00", None])
def test_port_clock_return_round_trip(env, value):
    db = env.db
    body = request(env, "coordinated_transfer")
    body.planned_return = value
    body.scheduled_time = fixture.NOW.replace(hour=23, minute=0)
    db.query(PortRule).filter_by(port_name=env.port.code).one().closing_time = "01:00"
    db.flush()
    with patch.object(api, "_pickup_availability", return_value={"available": True, "pickup_at": body.scheduled_time}):
        saved = api.book_cab(body, db=db, current_user=env.user)
    db.expire_all()
    booked = db.query(CabBooking).filter_by(booking_id=saved.booking_id).one()
    assert saved.planned_return_time == booked.planned_return_time == value
    assert routes_bookings.get_booking(saved.booking_id, db=db, current_user=SimpleNamespace(role="superadmin"))["planned_return_time"] == value
    from app.services.booking_service import serialize_booking
    for viewer in [None, SimpleNamespace(role="agent"), SimpleNamespace(role="aggregator"),
                   SimpleNamespace(role="crew", id=-1)]:
        assert "planned_return_time" not in serialize_booking(booked, viewer=viewer)
    with db.no_autoflush:
        previous = booked.assigned_driver_id, booked.driver_id
        booked.assigned_driver_id, booked.driver_id = 50, 49
        assert routes_drivers._driver_ride(booked, 50)["planned_return_time"] == value
        assert "planned_return_time" not in routes_drivers._driver_ride(booked, 49)
        booked.assigned_driver_id, booked.driver_id = previous
    assert api.get_booking_details(saved.booking_id, db=db, current_user=env.user).planned_return_time == value
    assert api.book_cab(body, db=db, current_user=env.user).planned_return_time == value
    body.planned_return = "00:40"
    with pytest.raises(HTTPException) as exc:
        api.book_cab(body, db=db, current_user=env.user)
    assert exc.value.status_code == 409


@pytest.mark.parametrize("value", ["24:00", "11:00", "17:00:12", "20:01", "invalid"])
def test_bad_order_time_refused(env, value):
    body = request(env, "coordinated_transfer")
    body.planned_return = value
    env.db.query(PortRule).filter_by(port_name=env.port.code).one().closing_time = "20:00"
    env.db.flush()
    with patch.object(api, "_pickup_availability", return_value={"available": True, "pickup_at": fixture.NOW.replace(hour=13)}):
        with pytest.raises(HTTPException) as exc:
            api.book_cab(body, db=env.db, current_user=env.user)
    assert exc.value.status_code == 400
    assert "Planned return" in exc.value.detail
    assert not env.db.query(CabBooking).filter_by(crew_id=env.case.profile.id).first()


def test_legacy_schema_preserves_returns_and_preexisting_nulls():
    from sqlalchemy import create_engine
    with create_engine("sqlite://").begin() as conn:
        conn.execute(text("CREATE TABLE cab_bookings(id INTEGER PRIMARY KEY)"))
        conn.execute(text("INSERT INTO cab_bookings VALUES(1)"))
        ensure_planned_return(conn)
        conn.execute(text("INSERT INTO cab_bookings VALUES(2,'23:59')"))
        ensure_planned_return(conn)
        assert conn.execute(text("SELECT planned_return_time FROM cab_bookings ORDER BY id")).scalars().all() == [None, "23:59"]


def test_postgres_migration_preserves_legacy_returns_on_rollback():
    from app.db.session import engine
    from test_welfare_onboarding_migration import revision

    with engine.begin() as conn:
        conn.execute(text("CREATE TEMPORARY TABLE cab_bookings (id INTEGER PRIMARY KEY) ON COMMIT DROP"))
        conn.execute(text("INSERT INTO pg_temp.cab_bookings VALUES (1)"))
        migration = revision("b9d1e3f5a7c9_planned_return_time.py", conn)
        migration.upgrade()
        conn.execute(text("INSERT INTO pg_temp.cab_bookings VALUES (2, '00:15')"))
        migration.downgrade()
        migration.upgrade()
        assert conn.execute(text(
            "SELECT planned_return_time FROM pg_temp.cab_bookings ORDER BY id"
        )).scalars().all() == [None, "00:15"]
