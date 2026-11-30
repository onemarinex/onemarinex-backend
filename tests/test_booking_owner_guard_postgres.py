"""Owner lock regression against the designated disposable local PostgreSQL fixture."""
import os
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from threading import Event
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

import app.db.base  # noqa: F401
from app.db.models.booking_timeline import BookingTimeline
from app.db.models.cab_booking import BookingStatus, CabBooking, VehicleType
from app.db.models.crew_profile import CrewProfile
from app.services.booking_owner_guard import lock_booking_owner, require_no_unfinished_booking


def test_owner_lock_serializes_distinct_new_requests():
    url = os.environ.get("WELFARE_INVITATION_POSTGRES_URL")
    if not url:
        pytest.skip("Designated disposable PostgreSQL fixture is not configured")
    parsed = make_url(url)
    if (parsed.get_backend_name(), parsed.host, parsed.port, parsed.database, parsed.username) != (
        "postgresql", "127.0.0.1", 55957, "company_ops_fixture", "fixture"
    ):
        pytest.fail("Refusing to run outside the designated disposable local fixture")
    schema = f"test_booking_owner_{uuid4().hex}"
    control = create_engine(url)
    with control.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema} -clock_timeout=5000 -cstatement_timeout=10000"})
    try:
        # Only referenced tables are created in this isolated schema; no external data is used.
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY)"))
            connection.execute(text("CREATE TABLE vessels (id INTEGER PRIMARY KEY)"))
            connection.execute(text("CREATE TABLE vessel_calls (id INTEGER PRIMARY KEY)"))
            connection.execute(text("CREATE TABLE crew_assignments (id INTEGER PRIMARY KEY)"))
            connection.execute(text("CREATE TABLE agent_profiles (id INTEGER PRIMARY KEY)"))
            connection.execute(text("CREATE TABLE ports (id INTEGER PRIMARY KEY)"))
            connection.execute(text("CREATE TABLE aggregator_profiles (id INTEGER PRIMARY KEY)"))
            connection.execute(text("CREATE TABLE drivers (id INTEGER PRIMARY KEY)"))
        for model in (CrewProfile, CabBooking, BookingTimeline):
            model.__table__.create(engine)
        with engine.begin() as connection:
            connection.execute(text("INSERT INTO users (id) VALUES (1)"))
        with Session(engine) as db:
            db.add(CrewProfile(id=1, user_id=1, full_name="Crew", rank="Officer", nationality="IN"))
            db.commit()
        locked, release, started = Event(), Event(), Event()

        def create_first():
            with Session(engine) as db:
                lock_booking_owner(db, 1)
                require_no_unfinished_booking(db, 1)
                locked.set()
                assert release.wait(5)
                db.add(CabBooking(booking_id="first", crew_id=1, status=BookingStatus.ON_TRIP,
                                  pickup_address="Port", pickup_lat=0, pickup_lng=0,
                                  drop_address="City", drop_lat=0, drop_lng=0,
                                  vehicle_type=VehicleType.AC, vehicle_name="Cab", estimated_price=100, distance_km=1))
                db.commit()

        def create_second():
            with Session(engine) as db:
                started.set()
                lock_booking_owner(db, 1)
                try:
                    require_no_unfinished_booking(db, 1)
                except HTTPException as error:
                    return error.status_code
                return 200

        with ThreadPoolExecutor(max_workers=2) as workers:
            first = workers.submit(create_first)
            assert locked.wait(5)
            second = workers.submit(create_second)
            assert started.wait(5)
            try:
                with pytest.raises(TimeoutError):
                    second.result(timeout=0.2)
            finally:
                release.set()
            first.result(timeout=5)
            assert second.result(timeout=5) == 409
    finally:
        engine.dispose()
        with control.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        control.dispose()
