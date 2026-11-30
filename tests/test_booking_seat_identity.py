import pytest
from pydantic import ValidationError

from app.api.v1.routes_crew import CabBookingCreateIn


def booking(**overrides):
    payload = dict(pickup_address="Gate", pickup_lat=0, pickup_lng=0,
                   drop_address="City", drop_lat=0, drop_lng=0, vehicle_type="ac",
                   vehicle_name="Sedan", estimated_price=100, distance_km=1,
                   ride_type="flexible_ride")
    return CabBookingCreateIn(**(payload | overrides))


def test_unnamed_seats_do_not_create_named_participants():
    assert booking(num_passengers=5, crew_member_ids=None).num_passengers == 5
    assert booking(crew_member_ids=[]).crew_member_ids == []
    with pytest.raises(ValidationError):
        booking(num_passengers=2, crew_member_ids=["another-crew"])
    with pytest.raises(ValidationError):
        booking(num_passengers=0)
