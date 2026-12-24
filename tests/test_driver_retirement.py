"""F09-05 / F08-09 / PD-09 (M08-12, M08-29, M08-30): retiring a driver keeps the
row, ID and trip history, is refused while the driver has unfinished work, and
stops login, sessions, resets and new assignments. Isolated: in-memory SQLite."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

import app.db.base  # noqa: F401
from app.api.v1 import routes_auth, routes_drivers
from app.db.models.booking_review import BookingReview
from app.db.models.agency_transfer import AgencyTransfer
from app.db.models.aggregator_profile import AggregatorProfile
from app.db.models.auth_session import AuthSession
from app.db.models.cab_booking import BookingStatus, CabBooking, VehicleType
from app.db.models.driver import RETIRED, Driver, driver_on_duty
from app.db.models.login_event import LoginEvent
from app.db.models.password_reset import PasswordReset
from app.db.models.port import Port
from app.db.models.port_geography import PortGeography
from app.db.models.port_rule import PortRule
from app.db.models.user import User
from app.db.session import get_db
from app.services.auth import get_password_hash
from app.services.booking_service import assign_driver_to_booking

PROVIDER_PASSWORD = "provider-fixture-pass"
DRIVER_PASSWORD = "driver-own-secret"


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr("app.services.attempt_limits.ATTEMPT_COOLDOWN", timedelta(0))
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    # Port tables: the driver detail resolves its operating port's day (TZ-08).
    for model in (User, Port, PortRule, PortGeography, AggregatorProfile, Driver, AuthSession, LoginEvent, PasswordReset, CabBooking, BookingReview, AgencyTransfer):
        model.__table__.create(engine)
    with Session(engine) as db:
        for n in (1, 2):
            user = User(email=f"p{n}@example.com", hashed_password=get_password_hash(PROVIDER_PASSWORD), role="aggregator")
            db.add(user)
            db.flush()
            db.add(AggregatorProfile(user_id=user.id, company_name=f"P{n}", operating_port_id=1))
        db.add(Driver(id=10, aggregator_id=1, name="D", email="d@example.test", phone="0", vehicle_number="D-1",
                      vehicle_type="ac", hashed_password=get_password_hash(DRIVER_PASSWORD), is_temp_password=0,
                      rating=4.5))
        db.commit()

    app = FastAPI()
    app.include_router(routes_auth.router, prefix="/auth")
    app.include_router(routes_drivers.router, prefix="/drivers")

    def database():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_db] = database
    with TestClient(app) as client:
        yield client, engine
    engine.dispose()


def provider(client, n=1):
    r = client.post("/auth/login", json={"email": f"p{n}@example.com", "password": PROVIDER_PASSWORD})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["access_token"]}


def driver_login(client):
    return client.post("/drivers/login", json={"email": "d@example.test", "password": DRIVER_PASSWORD})


def add_booking(db, ref, status, driver_id=10):
    db.add(CabBooking(booking_id=ref, crew_id=1, status=status, provider_id=1, aggregator_id=1,
                      driver_id=driver_id, assigned_driver_id=driver_id,
                      pickup_address="Port", pickup_lat=0, pickup_lng=0, drop_address="City",
                      drop_lat=0, drop_lng=0, vehicle_type=VehicleType.AC, vehicle_name="Cab",
                      estimated_price=100, distance_km=1))


def driver_row(engine):
    with Session(engine) as db:
        return db.get(Driver, 10)


def test_retirement_preserves_history_and_denies_access(env):
    client, engine = env
    with Session(engine) as db:
        add_booking(db, "old-1", BookingStatus.COMPLETED)
        add_booking(db, "old-2", BookingStatus.COMPLETED)
        db.commit()
    session = driver_login(client).json()
    headers = {"Authorization": "Bearer " + session["access_token"]}

    r = client.delete("/drivers/10", headers=provider(client))
    assert r.status_code == 200 and r.json()["status"] == RETIRED

    # Row, ID, rating and both historical trip links survive.
    driver = driver_row(engine)
    assert (driver.id, driver.status, driver.rating) == (10, RETIRED, 4.5)
    with Session(engine) as db:
        trips = db.query(CabBooking).filter(CabBooking.assigned_driver_id == 10, CabBooking.driver_id == 10).count()
    assert trips == 2
    assert client.get("/drivers/10", headers=provider(client)).json()["status"] == RETIRED

    # Old session, refresh, new login and provider reset are all refused.
    assert client.get("/drivers/profile", headers=headers).status_code == 401
    assert client.post("/drivers/refresh", json={"refresh_token": session["refresh_token"]}).status_code == 401
    assert driver_login(client).status_code == 403
    assert client.post("/drivers/10/reset-password", headers=provider(client)).status_code == 409

    # Repeating the legacy DELETE never removes the row.
    assert client.delete("/drivers/10", headers=provider(client)).status_code == 200
    assert driver_row(engine) is not None


@pytest.mark.parametrize("status", [BookingStatus.DRIVER_ASSIGNED, BookingStatus.ON_TRIP, BookingStatus.ARRIVED])
def test_active_cab_trip_blocks_retirement_until_completed(env, status):
    client, engine = env
    with Session(engine) as db:
        add_booking(db, "live", status)
        add_booking(db, "old", BookingStatus.COMPLETED)
        db.commit()

    r = client.delete("/drivers/10", headers=provider(client))
    assert r.status_code == 409 and "Complete or reassign" in r.json()["detail"]
    assert driver_row(engine).status == "Available"
    assert driver_login(client).status_code == 200  # can still finish the trip

    with Session(engine) as db:
        db.query(CabBooking).filter(CabBooking.booking_id == "live").update({"status": BookingStatus.COMPLETED})
        db.commit()
    assert client.delete("/drivers/10", headers=provider(client)).status_code == 200
    with Session(engine) as db:
        assert db.query(CabBooking).filter(CabBooking.assigned_driver_id == 10).count() == 2


def test_active_agency_transfer_blocks_retirement(env):
    client, engine = env
    with Session(engine) as db:
        db.add(AgencyTransfer(agency_id=1, vessel_call_id=1, provider_id=1, assignment_ids=[1],
                              movement_type="SIGN_ON", pickup="Port", destination="Hotel",
                              travel_at=datetime.now(timezone.utc), status="ON_TRIP", driver_id=10,
                              created_by_user_id=1))
        db.commit()
    assert client.delete("/drivers/10", headers=provider(client)).status_code == 409
    with Session(engine) as db:
        db.query(AgencyTransfer).update({"status": "COMPLETED"})
        db.commit()
    assert client.delete("/drivers/10", headers=provider(client)).status_code == 200


def test_foreign_provider_cannot_retire_or_delete(env):
    client, engine = env
    assert client.delete("/drivers/10", headers=provider(client, 2)).status_code == 404
    assert driver_row(engine).status == "Available"


def test_retired_driver_is_not_on_duty_or_assignable(env):
    _, engine = env
    with Session(engine) as db:
        add_booking(db, "new", BookingStatus.PROVIDER_ACCEPTED, driver_id=None)
        db.get(Driver, 10).status = RETIRED
        db.commit()
        profile = db.get(AggregatorProfile, 1)
        assert not driver_on_duty(db.get(Driver, 10))

        booking = db.query(CabBooking).filter_by(booking_id="new").one()
        user = SimpleNamespace(role="aggregator", aggregator_profile=profile)
        with pytest.raises(HTTPException) as error:
            assign_driver_to_booking(db, booking, user, 10)
        assert error.value.status_code == 400


def test_inactive_provider_cannot_assign_new_work(env):
    _, engine = env
    with Session(engine) as db:
        add_booking(db, "new", BookingStatus.PROVIDER_ACCEPTED, driver_id=None)
        profile = db.get(AggregatorProfile, 1)
        profile.status = "Inactive"
        db.commit()
        booking = db.query(CabBooking).filter_by(booking_id="new").one()
        user = SimpleNamespace(role="aggregator", aggregator_profile=profile)
        with pytest.raises(HTTPException) as error:
            assign_driver_to_booking(db, booking, user, 10)
        assert error.value.status_code == 403
        assert db.query(CabBooking).filter_by(booking_id="new").one().assigned_driver_id is None


def test_driver_day_matches_list_and_detail_at_dubai_midnight(env, monkeypatch):
    """TZ-T10. Both views use the provider calendar, including the first instant."""
    from context_fixtures import registered_port
    from app.services import port_time

    client, engine = env
    bounds = port_time.port_day_bounds
    monkeypatch.setattr(port_time, "port_day_bounds",
                        lambda port, zone: bounds(port, zone, "2027-01-19"))
    midnight = datetime(2027, 1, 18, 20, tzinfo=timezone.utc)
    with Session(engine) as db:
        port = registered_port(db, name="Dubai", timezone="Asia/Dubai")
        db.get(AggregatorProfile, 1).operating_port_id = port.id
        for ref, delta in [("before", -1), ("midnight", 0), ("tomorrow", 86400)]:
            add_booking(db, ref, BookingStatus.COMPLETED)
            db.query(CabBooking).filter_by(booking_id=ref).one().created_at = midnight + timedelta(seconds=delta)
        db.commit()

    headers = provider(client)
    for path in ("/drivers/10", "/drivers/"):
        response = client.get(path, headers=headers)
        assert response.status_code == 200, response.text
        driver = response.json()[0] if path.endswith("/") else response.json()
        assert driver["id"] == 10
        assert (driver["total_rides"], driver["today_rides"], driver["today_rides_timezone"]) == (3, 1, "Asia/Dubai")
    driver_headers = {"Authorization": "Bearer " + driver_login(client).json()["access_token"]}
    own = client.get("/drivers/profile", headers=driver_headers).json()
    assert (own["id"], own["today_rides"], own["today_rides_timezone"]) == (10, 1, "Asia/Dubai")
    # Move just the boundary booking back a second to prove which ride was counted.
    with Session(engine) as db:
        db.query(CabBooking).filter_by(booking_id="midnight").one().created_at = midnight - timedelta(seconds=1)
        db.commit()
    assert client.get("/drivers/profile", headers=driver_headers).json()["today_rides"] == 0
    assert client.get("/drivers/10", headers=headers).json()["today_rides"] == 0
    other = provider(client, 2)
    assert client.get("/drivers/10", headers=other).status_code == 404
    assert client.get("/drivers/", headers=other).json() == []
