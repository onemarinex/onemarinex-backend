"""The booking fare resolver must find the fare the app was quoted.

Regression: it looked the provider up by ride class in a provider-type map, so it
never found a fare, and since #91 every booking was refused ("No current fare").
"""
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.db.base  # noqa: F401
from app.api.v1 import routes_crew
from app.api.v1.routes_crew import _require_vehicle_capacity, _resolve_server_side_fare, _vehicle_names
from app.db.models.pricing_controls import PricingVehicleCategory


def option(name, code, price):
    return SimpleNamespace(vehicle_name=name, vehicle_code=code, estimated_price=price, pricing_rule_id=1,
                           pricing_rule_version=1, base_fare=price, included_minutes=None,
                           price_per_extra_minute=None, price_per_extra_hour=None)


def resolve(ride_type, vehicle_name, trip_type="coordinated_transfer", coords=(0, 0, 0, 0), hint=0, package_duration_minutes=None):
    calls = []

    def build(db, **kw):
        calls.append(kw)
        return [option("Sedan", "sedan", 2000.0), option("SUV", "suv", 4000.0)]

    ride = SimpleNamespace(id=1, code=trip_type)
    query = SimpleNamespace(filter=lambda *a: SimpleNamespace(first=lambda: ride))
    db = SimpleNamespace(query=lambda *a: query)
    with patch.object(routes_crew, "resolve_port_for_pricing", return_value=SimpleNamespace(id=37)), \
            patch.object(routes_crew, "_build_cab_options_for_provider", side_effect=build), \
            patch.object(routes_crew, "_compute_route_metrics", return_value=(12.0, 30.0)):
        price, distance = _resolve_server_side_fare(
            db, pickup_lat=coords[0], pickup_lng=coords[1], drop_lat=coords[2], drop_lng=coords[3],
            port_value="port_x", booking_ride_type=ride_type, vehicle_type="ac", vehicle_name=vehicle_name,
            trip_type=trip_type, distance_km_hint=hint, package_duration_minutes=package_duration_minutes)
    return price, distance, calls


@pytest.mark.parametrize("ride_type,provider", [("guaranteed_coordinated_ride", "aggregators"),
                                                ("flexible_ride", "partner_drivers")])
def test_the_app_label_finds_the_quoted_fare(ride_type, provider):
    price, _, calls = resolve(ride_type, "Sedan (Guaranteed)")
    assert price == 2000.0
    assert calls[0]["pricing_provider_type"] == provider


def test_suv_label_is_not_priced_as_a_sedan():
    assert resolve("guaranteed_coordinated_ride", "SUV (Guaranteed)")[0] == 4000.0


def test_package_is_priced_for_the_hours_booked():
    _, _, calls = resolve("guaranteed_coordinated_ride", "Sedan 3h Package (Aggregator)", trip_type="package_trip", package_duration_minutes=180)
    assert calls[0]["duration_minutes"] == 180 and calls[0]["estimate_minutes"] == 180


def test_without_coordinates_the_quoted_distance_is_used():
    _, distance, calls = resolve("flexible_ride", "Sedan (Flexible)", hint=7.5)
    assert distance == 7.5 and calls[0]["distance_km"] == 7.5
    _, distance, _ = resolve("flexible_ride", "Sedan (Flexible)", coords=(17.7, 83.3, 17.71, 83.32), hint=7.5)
    assert distance == 12.0  # real coordinates win over the client's figure


def test_unknown_vehicle_still_has_no_fare():
    assert resolve("guaranteed_coordinated_ride", "Helicopter (Guaranteed)")[0] is None


def test_vehicle_names():
    assert _vehicle_names("Sedan (Guaranteed)") == ("sedan (guaranteed)", "sedan")
    assert _vehicle_names("Sedan • 4h Package") == ("sedan • 4h package", "sedan")
    assert _vehicle_names("Tempo Traveller 6h Package (Partner)")[-1] == "tempo traveller"
    assert _vehicle_names("Sedan") == ("sedan",)


def test_capacity_check_accepts_the_app_label():
    engine = create_engine("sqlite:///:memory:")
    PricingVehicleCategory.__table__.create(engine)
    with Session(engine) as db:
        db.add(PricingVehicleCategory(port_id=1, code="sedan", name="Sedan", seating_capacity=4, is_active=True))
        db.commit()
        with patch.object(routes_crew, "resolve_port_for_pricing", return_value=SimpleNamespace(id=1)):
            _require_vehicle_capacity(db, "p", "Sedan (Guaranteed)", 4)
            _require_vehicle_capacity(db, "p", "Sedan 3h Package (Aggregator)", 1)
            with pytest.raises(HTTPException):
                _require_vehicle_capacity(db, "p", "Sedan (Guaranteed)", 5)
    engine.dispose()
