"""VC-44, 45, 64, 69-72, 88: ownership, tampering and frozen terms after booking.

Reuses the real-call PostgreSQL fixture from test_call_cab_quotes (simulated dispatch).
"""
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.v1 import routes_agents, routes_crew as api, routes_drivers, routes_payments
from app.db.models.cab_booking import CabBooking
from app.db.models.crew_assignment import CrewAssignment
from app.db.models.crew_profile import CrewProfile
from app.db.models.user import User
from app.services.booking_service import finalize_fare, serialize_booking
from test_call_cab_quotes import env, options, request  # noqa: F401 - pytest fixture
import test_shore_leave_status_card as fixture


def _book(e, cls, trip="coordinated_transfer"):
    e.call.vessel_classification = cls
    body = request(e, trip)
    result = api.book_cab(body, db=e.db, current_user=e.user)
    return body, e.db.query(CabBooking).filter_by(booking_id=result.booking_id).one()


def test_vc44_other_crew_assignment_rejected(env):
    e = env
    e.call.vessel_classification = "COASTAL"
    other_user = User(email=fixture._uniq("crew2") + "@example.com", hashed_password="x", role="crew")
    e.db.add(other_user)
    e.db.flush()
    other = CrewProfile(user_id=other_user.id, full_name="Other", rank="able_seaman",
                        nationality="GB", hpid=fixture._uniq("HP"))
    e.db.add(other)
    e.db.flush()
    foreign = CrewAssignment(vessel_call_id=e.call.id, crew_profile_id=other.id, crew_name="Other",
                             hpid=other.hpid, shore_pass_eligible=True, started_at=fixture.NOW)
    e.db.add(foreign)
    e.db.flush()
    with pytest.raises(HTTPException) as exc:
        options(e, crew_assignment_id=foreign.id)
    assert exc.value.status_code in (403, 404, 409)
    body = request(e, "coordinated_transfer")
    body.crew_assignment_id = foreign.id
    body.idempotency_key = "vc44-foreign-assignment"
    with pytest.raises(HTTPException) as exc:
        api.book_cab(body, db=e.db, current_user=e.user)
    assert exc.value.status_code in (403, 404, 409)
    assert e.db.query(CabBooking).filter_by(crew_id=e.case.profile.id).count() == 0


def test_vc45_client_cannot_choose_cheaper_class(env):
    e = env
    # The request schemas have no classification input at all.
    assert "vessel_classification" not in api.CabBookingCreateIn.model_fields
    # A Coastal quote replayed against a Foreign-Going call is refused, not honoured.
    e.call.vessel_classification = "COASTAL"
    coastal = request(e, "coordinated_transfer")
    assert coastal.estimated_price == 2000
    e.call.vessel_classification = "FOREIGN_GOING"
    e.db.flush()
    coastal.idempotency_key = "vc45-replayed-coastal-quote"
    with pytest.raises(HTTPException) as exc:
        api.book_cab(coastal, db=e.db, current_user=e.user)
    assert exc.value.status_code == 409
    assert e.db.query(CabBooking).filter_by(crew_id=e.case.profile.id).count() == 0
    assert [o.estimated_price for o in options(e)] == [4500]


def test_vc64_recorded_final_fare_is_never_recomputed(env):
    e = env
    _, booked = _book(e, "FOREIGN_GOING", "package_trip")
    booked.arrived_at = booked.trip_started_at = fixture.NOW
    booked.final_return_at = fixture.NOW + timedelta(hours=5)  # every caller records the first return
    finalize_fare(booked, booked.final_return_at)
    assert float(booked.final_fare) == 5100
    finalize_fare(booked, fixture.NOW + timedelta(hours=9))
    assert float(booked.final_fare) == 5100


@pytest.mark.parametrize("cls,price", [("COASTAL", 2000), ("FOREIGN_GOING", 4500)])
def test_vc69_to_72_downstream_views_use_frozen_terms(env, cls, price):
    e = env
    _, booked = _book(e, cls)
    # Later class correction and a repricing must not touch the stored booking.
    e.call.vessel_classification = "FOREIGN_GOING" if cls == "COASTAL" else "COASTAL"
    e.rules["coordinated_transfer", cls].base_fare = 9999
    e.db.flush()
    e.db.expire(booked)

    agg = serialize_booking(booked, viewer=SimpleNamespace(role="aggregator"))
    assert agg["estimated_price"] == price and agg["vessel_classification"] == cls
    assert agg["provider_tariff"] + agg["commission_amount"] == pytest.approx(price)

    driver = routes_drivers._driver_ride(booked)
    assert float(driver["estimated_price"]) == price
    assert not {"provider_tariff", "commission_amount", "quote_snapshot"} & set(driver)

    crew = serialize_booking(booked, viewer=e.user)
    assert crew["estimated_price"] == price and "commission_amount" not in crew

    agent = SimpleNamespace(id=e.case.agent_user.id, role="agent")
    rows = routes_agents.get_agent_bookings(db=e.db, current_user=agent)
    rows = rows if isinstance(rows, list) else rows.get("bookings", rows.get("items", []))
    mine = [r for r in rows if r.get("booking_id") == booked.booking_id]
    assert mine and mine[0]["estimated_price"] == price


def test_vc88_payments_stay_disabled():
    deps = [d.dependency for d in routes_payments.router.dependencies]
    assert routes_payments._checkout_unavailable in deps
    with pytest.raises(HTTPException) as exc:
        routes_payments._checkout_unavailable()
    assert exc.value.status_code == 503
