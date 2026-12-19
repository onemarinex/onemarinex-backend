import hashlib
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.db.base  # noqa: F401
from app.db.models.booking_timeline import BookingTimeline
from app.db.models.cab_booking import BookingStatus, CabBooking, VehicleType
from app.db.models.crew_profile import CrewProfile
from app.api.v1.routes_crew import CabBookingCreateIn, book_cab
from app.services.booking_service import accept_booking
from app.services.booking_owner_guard import require_no_unfinished_booking


@pytest.mark.parametrize("status,event_type,actor,reason,allowed", [
    (BookingStatus.PENDING_PROVIDER_RESPONSE, None, None, None, False),
    (BookingStatus.DRIVER_ASSIGNED, None, None, None, False),
    (BookingStatus.ON_TRIP, None, None, None, False),
    (BookingStatus.COMPLETED, None, None, None, True),
    (BookingStatus.CANCELLED, "TRIP_CANCELLED", "crew", "cancelled_by_crew", True),
    (BookingStatus.CANCELLED, "TRIP_CANCELLED", "provider", "all_providers_rejected", True),
    (BookingStatus.PROVIDER_REJECTED, "PROVIDER_REJECTED", "provider", "all_providers_rejected", True),
    (BookingStatus.PROVIDER_REJECTED, "PROVIDER_REJECTED", "provider", None, False),
    (BookingStatus.CANCELLED, None, None, None, False),
])
def test_guard_distinguishes_confirmed_terminal_outcomes(status, event_type, actor, reason, allowed):
    engine = create_engine("sqlite:///:memory:")
    CabBooking.__table__.create(engine)
    BookingTimeline.__table__.create(engine)
    with Session(engine) as db:
        booking = CabBooking(booking_id="fixture-1", crew_id=1, status=status,
                             pickup_address="Port", pickup_lat=0, pickup_lng=0,
                             drop_address="City", drop_lat=0, drop_lng=0,
                             vehicle_type=VehicleType.AC, vehicle_name="Cab",
                             estimated_price=100, distance_km=1)
        db.add(booking)
        db.flush()
        if event_type:
            db.add(BookingTimeline(booking_id=booking.id, event_type=event_type,
                                   actor_type=actor, event_metadata={"reason": reason}))
        db.commit()
        if allowed:
            require_no_unfinished_booking(db, 1)
        else:
            with pytest.raises(HTTPException) as error:
                require_no_unfinished_booking(db, 1)
            assert error.value.status_code == 409
        require_no_unfinished_booking(db, 2)
        require_no_unfinished_booking(db, 1, excluding_id=booking.id)
    engine.dispose()


def test_malformed_terminal_evidence_fails_closed():
    engine = create_engine("sqlite:///:memory:")
    CabBooking.__table__.create(engine)
    BookingTimeline.__table__.create(engine)
    with Session(engine) as db:
        booking = CabBooking(booking_id="fixture-1", crew_id=1, status=BookingStatus.CANCELLED,
                             pickup_address="Port", pickup_lat=0, pickup_lng=0,
                             drop_address="City", drop_lat=0, drop_lng=0,
                             vehicle_type=VehicleType.AC, vehicle_name="Cab",
                             estimated_price=100, distance_km=1)
        db.add(booking)
        db.flush()
        db.add(BookingTimeline(booking_id=booking.id, event_type="TRIP_CANCELLED",
                               actor_type="crew", event_metadata=["not a reason"]))
        db.commit()
        with pytest.raises(HTTPException) as error:
            require_no_unfinished_booking(db, 1)
        assert error.value.status_code == 409
    engine.dispose()


def test_same_key_replays_but_a_different_key_cannot_create_another_booking():
    engine = create_engine("sqlite:///:memory:")
    for model in (CrewProfile, CabBooking, BookingTimeline):
        model.__table__.create(engine)
    body = CabBookingCreateIn(pickup_address="Port", pickup_lat=0, pickup_lng=0,
                              drop_address="City", drop_lat=0, drop_lng=0,
                              vehicle_type="ac", vehicle_name="Cab", estimated_price=100,
                              distance_km=1, ride_type="flexible_ride", idempotency_key="request-key-1")
    fingerprint = hashlib.sha256(json.dumps(body.model_dump(mode="json", exclude={"idempotency_key", "quote_reference"}),
                                            sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    with Session(engine) as db:
        db.add(CrewProfile(id=1, user_id=1, full_name="Crew", rank="Officer", nationality="IN"))
        db.add(CabBooking(booking_id="fixture-1", crew_id=1, status=BookingStatus.ON_TRIP,
                          pickup_address="Port", pickup_lat=0, pickup_lng=0, drop_address="City",
                          drop_lat=0, drop_lng=0, vehicle_type=VehicleType.AC, vehicle_name="Cab",
                          estimated_price=100, distance_km=1, otp="1234",
                          client_idempotency_key="request-key-1", request_fingerprint=fingerprint))
        db.commit()
        user = SimpleNamespace(id=1, role="crew")
        assert book_cab(body, db=db, current_user=user).booking_id == "fixture-1"
        body.idempotency_key = "request-key-2"
        with pytest.raises(HTTPException) as error:
            book_cab(body, db=db, current_user=user)
        assert error.value.status_code == 409
        assert db.query(CabBooking).count() == 1
    engine.dispose()


def test_rejected_ride_cannot_be_reactivated_while_owner_has_another_live_ride():
    engine = create_engine("sqlite:///:memory:")
    for model in (CrewProfile, CabBooking, BookingTimeline):
        model.__table__.create(engine)
    with Session(engine) as db:
        db.add(CrewProfile(id=1, user_id=1, full_name="Crew", rank="Officer", nationality="IN"))
        for booking_id, status in [("old", BookingStatus.PROVIDER_REJECTED), ("new", BookingStatus.ON_TRIP)]:
            db.add(CabBooking(booking_id=booking_id, crew_id=1, status=status,
                              pickup_address="Port", pickup_lat=0, pickup_lng=0,
                              drop_address="City", drop_lat=0, drop_lng=0,
                              vehicle_type=VehicleType.AC, vehicle_name="Cab", estimated_price=100, distance_km=1))
        db.commit()
        old = db.query(CabBooking).filter_by(booking_id="old").one()
        provider = SimpleNamespace(role="aggregator", aggregator_profile=SimpleNamespace(id=1))
        with pytest.raises(HTTPException) as error:
            accept_booking(db, SimpleNamespace(id=old.id), provider)
        assert error.value.status_code == 409
        assert old.status == BookingStatus.PROVIDER_REJECTED
    engine.dispose()
