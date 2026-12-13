"""X04-10 generic directory matches category visibility and never records a visit."""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

import app.db.base  # noqa: F401
from app.api.v1.routes_auth import get_current_user
from app.api.v1.routes_facilities import router
from app.db.models.port import Port
from app.db.models.port_geography import PortGeography
from app.db.models.port_rule import PortRule
from app.db.models.vendors import Vendors
from app.db.session import get_db


@pytest.fixture
def directory():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    for model in (Port, PortGeography, PortRule, Vendors):
        model.__table__.create(engine)
    with Session(engine) as db:
        db.add_all([Port(id=1, name="Mumbai", code="mumbai", is_active=True, crew_visible=True),
                    Port(id=2, name="Kochi", code="kochi", is_active=True, crew_visible=True),
                    Port(id=3, name="Chennai", code="chennai", is_active=True, crew_visible=False),
                    Port(id=4, name="Kandla", code="kandla", is_active=False, crew_visible=True)])
        for identifier, category, status, port in (
            (1, "massage", "Active", 1), (2, "wellness", "Active", 1),
            (3, "shopping", "Active", 1), (4, "utility", "Active", 1),
            (5, "massage", "Pending", 1), (6, "utility", "Inactive", 1),
            (7, "restaurant", "Active", 1), (8, "utility", "Active", 2),
            (9, "massage", "Active", 3),
        ):
            db.add(Vendors(id=identifier, name=f"Venue {identifier}", category=category,
                status=status, port_id=port, location_name="Port", distance_from_port=1,
                rating=4, lat=1, lng=1, phone="1", email="fixture@example.invalid",
                other_information={"open_time": "01:00", "close_time": "04:00"}))
        db.commit()
        # A GET must work even when the database forbids any write, including visits/scans.
        db.execute(text("PRAGMA query_only=ON"))
        app = FastAPI()
        app.include_router(router, prefix="/api/v1/facilities")
        app.dependency_overrides[get_db] = lambda: db
        actor = SimpleNamespace(id=1, role="crew")
        app.dependency_overrides[get_current_user] = lambda: actor
        with TestClient(app) as client:
            yield client, actor
    engine.dispose()


def test_generic_route_lists_active_supported_categories_and_preserves_detail(directory):
    client, _ = directory
    response = client.get("/api/v1/facilities/?port_id=1")
    assert response.status_code == 200
    rows = response.json()
    assert {row["id"] for row in rows} == {1, 2, 3, 4}
    assert {row["port_timezone"] for row in rows} == {"Asia/Kolkata"}
    assert all(row["open_time"] == "01:00" for row in rows)
    assert client.get("/api/v1/facilities/1").status_code == 200
    for identifier in (5, 6, 7, 9):
        assert client.get(f"/api/v1/facilities/{identifier}").status_code == 404


def test_generic_route_rejects_missing_hidden_unknown_and_inactive_port_context(directory):
    client, _ = directory
    for suffix, expected in (("", 422), ("?port_id=3", 409), ("?port_id=4", 409), ("?port_id=999", 404)):
        assert client.get("/api/v1/facilities/" + suffix).status_code == expected


def test_generic_staff_listing_keeps_optional_port_filter(directory):
    client, actor = directory
    actor.role = "superadmin"
    assert {row["id"] for row in client.get("/api/v1/facilities/").json()} == {1, 2, 3, 4, 8, 9}
    assert [row["id"] for row in client.get("/api/v1/facilities/?port_id=2").json()] == [8]
