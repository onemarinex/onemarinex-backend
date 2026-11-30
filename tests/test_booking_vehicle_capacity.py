from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.db.base  # noqa: F401
from app.api.v1.routes_crew import _require_vehicle_capacity
from app.db.models.pricing_controls import PricingVehicleCategory


def test_seats_must_fit_the_active_category_at_the_bookings_port():
    engine = create_engine("sqlite:///:memory:")
    PricingVehicleCategory.__table__.create(engine)
    with Session(engine) as db:
        db.add_all([
            PricingVehicleCategory(port_id=1, code="cab", name="Cab", seating_capacity=4, is_active=True),
            PricingVehicleCategory(port_id=2, code="cab", name="Cab", seating_capacity=8, is_active=True),
            PricingVehicleCategory(port_id=1, code="old", name="Old", seating_capacity=10, is_active=False),
        ])
        db.commit()
        with patch("app.api.v1.routes_crew.resolve_port_for_pricing", return_value=SimpleNamespace(id=1)):
            _require_vehicle_capacity(db, "test-port", "Cab", 4)
            for name, count in [("Cab", 5), ("Old", 1), ("missing", 1)]:
                with pytest.raises(HTTPException) as error:
                    _require_vehicle_capacity(db, "test-port", name, count)
                assert error.value.status_code == 422
    engine.dispose()
