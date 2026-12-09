"""TZ-T12 binds known UTC storage and explicitly unknown provenance to owner reads."""
from datetime import datetime, timezone

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

import app.db.base
from app.db.base import Base
from app.db.session import get_db
from app.api.v1.routes_auth import get_current_user
from app.api.v1 import routes_bookings, routes_crew
from app.db.models.user import User
from app.db.models.crew_profile import CrewProfile
from app.db.models.cab_booking import CabBooking, BookingStatus, VehicleType


@pytest.fixture
def context():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([User(id=1, email="owner@example.invalid", role="crew", hashed_password="x"),
                    User(id=2, email="other@example.invalid", role="crew", hashed_password="x")])
        db.flush()
        db.add_all([CrewProfile(id=1, user_id=1, full_name="Owner", rank="AB", nationality="IN"),
                    CrewProfile(id=2, user_id=2, full_name="Other", rank="AB", nationality="IN")])
        db.flush()
        for index, snapshot in enumerate((
            {"port_timezone": "Asia/Kolkata"}, {"port_timezone": None},
            {"port_timezone": "Asia/Kolkata", "timestamp_provenance": {"created_at": "UNKNOWN"}},
        ), 1):
            db.add(CabBooking(id=index, booking_id=f"QA-K{index}", crew_id=1, vehicle_name="Sedan",
                vehicle_type=VehicleType.AC, status=BookingStatus.PROVIDER_ACCEPTED, estimated_price=100,
                distance_km=1, num_passengers=1, pickup_address="Gate", pickup_lat=0, pickup_lng=0,
                drop_address="Town", drop_lat=0, drop_lng=0, quote_snapshot=snapshot,
                created_at=datetime(2027, 1, 19, 8), scheduled_time=datetime(2027, 1, 19, 9)))
        db.commit()
        app = FastAPI()
        app.include_router(routes_bookings.router, prefix="/api/v1/bookings")
        app.include_router(routes_crew.router, prefix="/api/v1/crew")
        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[get_current_user] = lambda: db.get(User, 1)
        with TestClient(app) as client:
            yield db, client, app, engine
    engine.dispose()


def test_native_owner_reads_never_reinterpret_unknown_source_or_write(context):
    db, client, app, engine = context
    before = db.execute(text("SELECT id,created_at,quote_snapshot FROM cab_bookings ORDER BY id")).all()
    statements = []
    def capture(_connection, _cursor, statement, _parameters, _context, _many):
        statements.append(statement.lstrip().upper())
    event.listen(engine, "before_cursor_execute", capture)
    try:
        known = client.get("/api/v1/bookings/QA-K1")
        assert known.status_code == 200
        value = datetime.fromisoformat(known.json()["created_at"].replace("Z", "+00:00"))
        assert value == datetime(2027, 1, 19, 8, tzinfo=timezone.utc)
        assert known.json()["port_timezone"] == "Asia/Kolkata"
        no_zone = client.get("/api/v1/bookings/QA-K2").json()
        assert no_zone["created_at"] == known.json()["created_at"] and no_zone["port_timezone"] is None
        unknown = client.get("/api/v1/bookings/QA-K3").json()
        assert unknown["created_at"] is None
        assert unknown["timestamp_review_required"] == ["created_at"]
        assert unknown["scheduled_time"] is not None  # Only the explicitly marked field is withheld.
        detail = client.get("/api/v1/crew/cab/bookings/QA-K3").json()
        assert detail["created_at"] is None and detail["timestamp_review_required"] == ["created_at"]
        history = client.get("/api/v1/crew/cab/history").json()
        unknown_history = next(row for row in history if row["booking_id"] == "QA-K3")
        assert unknown_history["created_at"] is None and unknown_history["timestamp_review_required"] == ["created_at"]
        assert not any(sql.startswith(("INSERT", "UPDATE", "DELETE")) for sql in statements)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert db.execute(text("SELECT id,created_at,quote_snapshot FROM cab_bookings ORDER BY id")).all() == before
    app.dependency_overrides[get_current_user] = lambda: db.get(User, 2)
    assert client.get("/api/v1/bookings/QA-K3").status_code == 403
