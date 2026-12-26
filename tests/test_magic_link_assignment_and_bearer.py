"""F09-08 / F09-10 (M09-09, M09-11, X03-03).

F09-08: the driver binding, its timeline event and the MagicLink commit in one
transaction; a link write failure leaves no half-assigned booking; a
same-driver retry returns the same token and keeps the stored itinerary.

F09-10: before OTP a token holder gets only the pickup; crew, vessel, driver
contact and the rest of the itinerary need the OTP. A started trip keeps its
link past the TTL, within a bound.

Runs against the configured database inside an outer transaction that is
always rolled back; the endpoint's own commits land on a savepoint.
"""
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy.orm import Session

import app.db.base  # noqa: F401
from app.api.v1 import routes_bookings
from app.api.v1.routes_bookings import AssignDriverIn, assign_driver_endpoint
from app.db.models.aggregator_profile import AggregatorProfile
from app.db.models.booking_timeline import BookingTimeline
from app.db.models.cab_booking import BookingStatus, CabBooking
from app.db.models.driver import Driver
from app.db.models.driver_magic_link import DriverMagicLink
from app.db.models.port import Port
from app.db.models.user import User
from app.db.session import engine
from app.services import magic_link_service as mls


def _u(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


@pytest.fixture
def db():
    connection = engine.connect()
    outer = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint")
    try:
        yield session
    finally:
        session.close()
        outer.rollback()
        connection.close()


@pytest.fixture
def world(db, monkeypatch):
    monkeypatch.setattr(routes_bookings, "vehicle_category_matches", lambda *a, **k: True)
    monkeypatch.setattr("app.services.whatsapp.notify_driver_alloted", lambda *a, **k: None)
    port = Port(name=_u("Fixture"), code=_u("port"), canonical_key=_u("port"))
    user = User(email=f"{_u('p')}@example.test", hashed_password="x", role="aggregator")
    db.add_all([port, user])
    db.flush()
    provider = AggregatorProfile(user_id=user.id, company_name="P", operating_port_id=port.id, status="Active")
    db.add(provider)
    db.flush()
    drivers = [
        Driver(aggregator_id=provider.id, name=f"D{n}", phone=f"90000000{n}", vehicle_number=f"V-{n}",
               vehicle_type="ac", status="Available")
        for n in (1, 2)
    ]
    booking = CabBooking(
        booking_id=_u("CAB"), status=BookingStatus.PROVIDER_ACCEPTED, provider_id=provider.id,
        aggregator_id=provider.id, pickup_address="Gate", pickup_lat=0, pickup_lng=0,
        drop_address="City", drop_lat=0, drop_lng=0, vehicle_type="ac", vehicle_name="Sedan",
        estimated_price=100, distance_km=5,
    )
    db.add_all(drivers + [booking])
    db.commit()
    db.refresh(user)
    return SimpleNamespace(user=user, provider=provider, drivers=drivers, booking=booking)


def _assign(db, w, driver, stops=None):
    return assign_driver_endpoint(w.booking.booking_id, AssignDriverIn(driver_id=driver.id, itinerary_stops=stops), db, w.user)


def _link(db, w):
    return db.query(DriverMagicLink).filter_by(booking_id=w.booking.id).first()


# --- F09-08 ---------------------------------------------------------------

def test_link_write_failure_leaves_no_assignment_behind(db, world, monkeypatch):
    def broken(*a, **k):
        raise RuntimeError("link write failed")

    monkeypatch.setattr(routes_bookings, "create_or_refresh_magic_link", broken)
    with pytest.raises(RuntimeError):
        _assign(db, world, world.drivers[0])
    db.rollback()  # what closing the request session does

    booking = db.get(CabBooking, world.booking.id)
    db.refresh(booking)
    assert booking.status == BookingStatus.PROVIDER_ACCEPTED
    assert booking.assigned_driver_id is None
    assert db.query(BookingTimeline).filter_by(booking_id=world.booking.id).count() == 0
    assert _link(db, world) is None


def test_assignment_and_link_commit_together(db, world):
    result = _assign(db, world, world.drivers[0])
    db.rollback()  # drops nothing: both were committed in the endpoint
    link = _link(db, world)
    assert link is not None and result["magic_link"]["token"] == link.token
    booking = db.get(CabBooking, world.booking.id)
    assert booking.assigned_driver_id == world.drivers[0].id


def test_same_driver_retry_is_idempotent_and_keeps_the_itinerary(db, world):
    first = _assign(db, world, world.drivers[0], stops=[{"id": "s1", "name": "Hospital", "type": "facility"}])
    stored = list(_link(db, world).itinerary_stops)
    again = _assign(db, world, world.drivers[0], stops=[{"id": "x", "name": "Somewhere else", "type": "facility"}])
    assert again["message"] == "Driver already assigned"
    assert again["magic_link"]["token"] == first["magic_link"]["token"]
    assert _link(db, world).itinerary_stops == stored
    assert db.query(BookingTimeline).filter_by(booking_id=world.booking.id).count() == 1


def test_retry_resumes_a_link_that_was_never_stored(db, world):
    """A committed assignment from before this fix may have no link; retry creates it."""
    _assign(db, world, world.drivers[0])
    db.delete(_link(db, world))
    db.commit()
    again = _assign(db, world, world.drivers[0])
    assert _link(db, world).token == again["magic_link"]["token"]


def test_assignment_queues_one_durable_crew_notice(db, world, monkeypatch):
    """F11-03: the driver-assigned WhatsApp goes through the notice outbox, once per assignment."""
    import app.services.booking_notices as notices

    queued = []
    monkeypatch.setattr(notices, "add_notice", lambda db, *a: queued.append(a))
    monkeypatch.setattr(notices, "deliver", lambda db, **k: 0)
    _assign(db, world, world.drivers[0])
    _assign(db, world, world.drivers[0])  # same-driver retry: no second notice
    assert [q[1] for q in queued] == ["driver_assigned"]
    assert queued[0][5][:2] == [world.booking.booking_id, world.drivers[0].name]


# --- F09-10 ---------------------------------------------------------------

def _payload_link(db, world, otp_verified):
    world.booking.planned_return_time = "18:20"
    _assign(db, world, world.drivers[0])
    link = _link(db, world)
    if otp_verified:
        link.otp_verified_at = datetime.now(timezone.utc)
        db.flush()
    return link


def test_pre_otp_payload_is_minimal(db, world):
    payload = mls.serialize_magic_link_bearer_payload(_payload_link(db, world, False))
    # Owner decision 25 Dec 2026: the driver marks pickup before the OTP, so only that stop is shown.
    assert set(payload) == {"branding", "description", "instruction", "status", "otp_verified",
                            "port_timezone", "pickup_stop"}
    assert payload["pickup_stop"] is None or set(payload["pickup_stop"]) == {"id", "name", "address", "reached", "reached_at"}
    assert payload["status"] == "verification_required"
    assert payload["otp_verified"] is False


def test_post_otp_payload_is_full_and_never_echoes_the_token(db, world):
    link = _payload_link(db, world, True)
    payload = mls.serialize_magic_link_bearer_payload(link)
    assert {"crew", "driver", "drop", "fare"} <= set(payload)
    assert payload["planned_return_time"] == "18:20"
    assert payload["driver"]["phone"] == world.drivers[0].phone
    assert link.token not in repr(payload)


def _expired(status, started_hours_ago):
    booking = SimpleNamespace(
        status=status,
        trip_started_at=(datetime.now(timezone.utc) - timedelta(hours=started_hours_ago))
        if started_hours_ago is not None else None,
    )
    return SimpleNamespace(
        expires_at=datetime.now(timezone.utc) - timedelta(minutes=1),
        revoked_at=None, created_at=None, booking=booking,
    )


def test_a_started_trip_outlives_the_ttl():
    mls.assert_link_usable(_expired(BookingStatus.ON_TRIP, 2))  # must not raise


@pytest.mark.parametrize("status,started", [
    (BookingStatus.ON_TRIP, mls.MAGIC_LINK_ONGOING_TRIP_MAX_HOURS + 1),  # past the bound
    (BookingStatus.DRIVER_ASSIGNED, None),  # never started
    (BookingStatus.COMPLETED, 1),  # ended
])
def test_grace_is_bounded_and_only_for_started_trips(status, started):
    with pytest.raises(HTTPException) as caught:
        mls.assert_link_usable(_expired(status, started))
    assert caught.value.status_code == 410


def test_revocation_beats_the_ongoing_trip_grace():
    link = _expired(BookingStatus.ON_TRIP, 1)
    link.revoked_at = datetime.now(timezone.utc)
    with pytest.raises(HTTPException) as caught:
        mls.assert_link_usable(link)
    assert "revoked" in caught.value.detail

def test_prestart_replacement_rotates_link_and_retains_terms(db, world):
    _assign(db, world, world.drivers[0])
    old = _link(db, world).token
    _link(db, world).otp_verified_at = datetime.now(timezone.utc)
    db.commit()
    _assign(db, world, world.drivers[1])
    db.refresh(world.booking)
    assert world.booking.assigned_driver_id == world.drivers[1].id
    assert _link(db, world).token != old
    assert _link(db, world).otp_verified_at is None
    assert float(world.booking.estimated_price) == 100
    with pytest.raises(HTTPException) as stale:
        mls.get_magic_link_by_token(db, old)
    assert stale.value.status_code == 404


def test_started_trip_replacement_is_rejected(db, world):
    _assign(db, world, world.drivers[0])
    old = _link(db, world).token
    world.booking.started_at = datetime.now(timezone.utc)
    db.commit()
    with pytest.raises(HTTPException):
        _assign(db, world, world.drivers[1])
    assert _link(db, world).token == old
    assert world.booking.assigned_driver_id == world.drivers[0].id
