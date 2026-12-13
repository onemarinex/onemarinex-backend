"""Package terms are numeric selections and retired invites cannot create writes."""
from types import SimpleNamespace
from unittest.mock import MagicMock
import pytest
from fastapi import HTTPException
from app.api.v1 import routes_crew as crew


def test_package_booking_requires_explicit_duration_and_ignores_label(monkeypatch):
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(id=1)
    monkeypatch.setattr(crew, "resolve_port_for_pricing", lambda *args: SimpleNamespace(id=7))
    captured = []
    def options(*args, **kwargs):
        captured.append(kwargs["duration_minutes"])
        return [SimpleNamespace(vehicle_name="Unrelated marketing title", vehicle_code="ac", estimated_price=2000)]
    monkeypatch.setattr(crew, "_build_cab_options_for_provider", options)
    values = dict(pickup_lat=0, pickup_lng=0, drop_lat=0, drop_lng=0,
                  port_value="Mumbai", booking_ride_type="guaranteed_coordinated_ride",
                  vehicle_type="ac", vehicle_name="Unrelated marketing title",
                  trip_type="package_trip", distance_km_hint=5)
    with pytest.raises(HTTPException) as missing:
        crew._resolve_server_side_fare(db, **values)
    assert missing.value.status_code == 422
    price, distance = crew._resolve_server_side_fare(db, package_duration_minutes=300, **values)
    assert (price, distance) == (2000, 5)
    assert captured == [300]


def test_retired_invitation_route_does_not_lookup_or_reactivate_anyone():
    db = MagicMock()
    with pytest.raises(HTTPException) as removed:
        crew.invite_crew_to_booking("LEGACY", crew.CrewInviteIn(email="crew@example.test"),
                                   db, SimpleNamespace(role="crew"))
    assert removed.value.status_code == 410
    db.query.assert_not_called()
    db.add.assert_not_called()
    db.commit.assert_not_called()


def test_package_quote_requires_a_currently_available_provider(monkeypatch):
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = None
    monkeypatch.setattr(crew, "_has_active_provider_for_port", lambda *args: False)
    result = crew._build_cab_options_for_provider(db, port_id=7,
        ride_type_obj=SimpleNamespace(id=1, code="package_trip"),
        pricing_provider_type="aggregators", booking_ride_type="guaranteed_coordinated_ride",
        distance_km=5, duration_minutes=300)
    assert result == []
