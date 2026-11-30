"""Trip lifecycle guards in the shared booking service (F07-11, F07-16, F08-02, F08-03, F09-06).

SQLite in-memory only; synthetic rows; WhatsApp notifiers stubbed.
"""
import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.db.base  # noqa: F401
from app.db.base import Base
from app.db.models.aggregator_profile import AggregatorProfile
from app.db.models.booking_timeline import BookingTimeline, TimelineEventType
from app.db.models.booking_provider_rejection import BookingProviderRejection
from app.db.models.cab_booking import BookingStatus, CabBooking, RideType, VehicleType
from app.db.models.crew_profile import CrewProfile
from app.db.models.driver import Driver
from app.db.models.port import Port
from app.db.models.user import User
from app.services import booking_service
from app.services.booking_service import (
    accept_booking,
    complete_trip,
    decline_booking,
    serialize_booking,
    start_trip,
)


@pytest.fixture
def db(monkeypatch):
    import app.services.whatsapp as whatsapp
    for name in ("notify_trip_rejection", "notify_submit_review", "notify_driver_arrival"):
        monkeypatch.setattr(whatsapp, name, lambda *a, **k: True)
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def _provider(db, port, name, *, status="Active", port_id=None):
    user = User(email=f"{name}@example.test", hashed_password="x", role="aggregator")
    db.add(user)
    db.flush()
    profile = AggregatorProfile(user_id=user.id, company_name=name, provider_type="aggregator",
                                operating_port_id=port_id or port.id, status=status)
    db.add(profile)
    db.flush()
    db.add(Driver(aggregator_id=profile.id, name=f"{name} driver", phone="+910000", hpid=f"D-{name}",
                  vehicle_number=f"PL-{name}", vehicle_type="ac", status="Available"))
    db.flush()
    user.aggregator_profile = profile
    return user, profile


@pytest.fixture
def world(db):
    port = Port(name="Port of Testharbour", code="port_testharbour")
    other_port = Port(name="Port of Elsewhere", code="port_elsewhere")
    db.add_all([port, other_port])
    db.flush()
    owner = User(email="owner@example.test", hashed_password="x", role="crew")
    stranger = User(email="stranger@example.test", hashed_password="x", role="crew")
    db.add_all([owner, stranger])
    db.flush()
    crew = CrewProfile(user_id=owner.id, full_name="Owner", rank="Officer", nationality="IN", ride_otp="4821")
    db.add(crew)
    db.flush()
    a_user, a = _provider(db, port, "alpha")
    b_user, b = _provider(db, port, "beta")
    far_user, _ = _provider(db, port, "far", port_id=other_port.id)
    booking = CabBooking(booking_id="CAB-TEST1", crew_id=crew.id, status=BookingStatus.PENDING_PROVIDER_RESPONSE,
                         pickup_address="Gate", pickup_lat=0, pickup_lng=0, drop_address="City", drop_lat=0,
                         drop_lng=0, vehicle_type=VehicleType.AC, vehicle_name="Cab AC", estimated_price=250,
                         distance_km=5, port=port.name, ride_type=RideType.GUARANTEED_COORDINATED_RIDE, otp="9911")
    db.add(booking)
    db.flush()
    db.add(BookingTimeline(booking_id=booking.id, event_type=TimelineEventType.PROVIDER_NOTIFIED.value,
                           event_metadata={"eligible_provider_ids": [a.id, b.id]}))
    db.commit()
    return SimpleNamespace(port=port, owner=owner, stranger=stranger, crew=crew, a_user=a_user, a=a,
                           b_user=b_user, b=b, far_user=far_user, booking=booking)


# ---- 1. owner-only OTP --------------------------------------------------

def test_serialized_booking_shows_otp_only_to_owner(world):
    booking = world.booking
    assert serialize_booking(booking, viewer=world.owner)["otp"] == "9911"
    assert "otp" not in serialize_booking(booking)
    assert "otp" not in serialize_booking(booking, viewer=world.stranger)
    assert "otp" not in serialize_booking(booking, viewer=world.a_user)


def _assigned(db, w):
    driver = db.query(Driver).filter(Driver.aggregator_id == w.a.id).one()
    b = w.booking
    b.status = BookingStatus.DRIVER_ACCEPTED
    b.provider_id = b.aggregator_id = w.a.id
    b.driver_id = b.assigned_driver_id = driver.id
    db.commit()
    return driver


def test_start_requires_owner_otp_on_shared_service(db, world):
    driver = _assigned(db, world)
    with pytest.raises(HTTPException) as error:
        start_trip(db, world.booking, driver, "0000")
    assert error.value.status_code == 400
    db.refresh(world.booking)
    assert world.booking.status == BookingStatus.DRIVER_ACCEPTED
    assert world.booking.otp_failed_attempts == 1
    world.booking.otp_last_attempt_at = None
    db.commit()
    assert start_trip(db, world.booking, driver, "4821").status == BookingStatus.ON_TRIP


def test_bookings_start_trip_alias_requires_otp(db, world):
    from app.api.v1.routes_bookings import VerifyMagicOtpIn, start_trip_endpoint
    driver = _assigned(db, world)
    with pytest.raises(HTTPException):
        start_trip_endpoint("CAB-TEST1", VerifyMagicOtpIn(otp="1111"), db=db, current_driver=driver)
    world.booking.otp_last_attempt_at = None
    db.commit()
    assert start_trip_endpoint("CAB-TEST1", VerifyMagicOtpIn(otp="9911"), db=db,
                               current_driver=driver)["status"] == BookingStatus.ON_TRIP.value


def test_other_driver_cannot_start(db, world):
    _assigned(db, world)
    other = db.query(Driver).filter(Driver.aggregator_id == world.b.id).one()
    with pytest.raises(HTTPException) as error:
        start_trip(db, world.booking, other, "4821")
    assert error.value.status_code == 403


# ---- 2. provider eligibility / decline ----------------------------------

def test_ineligible_provider_cannot_accept_or_decline(db, world):
    for call in (lambda: accept_booking(db, SimpleNamespace(id=world.booking.id), world.far_user),
                 lambda: decline_booking(db, "CAB-TEST1", world.far_user)):
        with pytest.raises(HTTPException) as error:
            call()
        assert error.value.status_code == 403
    db.refresh(world.booking)
    assert world.booking.status == BookingStatus.PENDING_PROVIDER_RESPONSE
    assert db.query(BookingProviderRejection).count() == 0


def test_inactive_provider_cannot_accept(db, world):
    world.a.status = "Inactive"
    db.commit()
    with pytest.raises(HTTPException) as error:
        accept_booking(db, SimpleNamespace(id=world.booking.id), world.a_user)
    assert error.value.status_code == 403


def test_decline_is_idempotent_and_last_decline_rejects_not_cancels(db, world):
    first = decline_booking(db, "CAB-TEST1", world.a_user)
    assert first["cancelled"] is False
    assert decline_booking(db, "CAB-TEST1", world.a_user)["message"].startswith("Booking already declined")
    assert db.query(BookingProviderRejection).count() == 1
    db.refresh(world.booking)
    assert world.booking.status == BookingStatus.PENDING_PROVIDER_RESPONSE

    # A prior decliner cannot change its mind and accept.
    with pytest.raises(HTTPException) as error:
        accept_booking(db, SimpleNamespace(id=world.booking.id), world.a_user)
    assert error.value.status_code == 409

    last = decline_booking(db, str(world.booking.id), world.b_user)
    assert last["cancelled"] is True
    db.refresh(world.booking)
    assert world.booking.status == BookingStatus.PROVIDER_REJECTED
    # Retried last decline stays idempotent on the terminal booking.
    assert decline_booking(db, "CAB-TEST1", world.b_user)["cancelled"] is True


def test_terminal_rejected_booking_cannot_be_reaccepted(db, world):
    world.booking.status = BookingStatus.PROVIDER_REJECTED
    db.commit()
    with pytest.raises(HTTPException) as error:
        accept_booking(db, SimpleNamespace(id=world.booking.id), world.a_user)
    assert error.value.status_code == 400


def test_decline_after_acceptance_is_refused(db, world):
    accept_booking(db, SimpleNamespace(id=world.booking.id), world.a_user)
    with pytest.raises(HTTPException) as error:
        decline_booking(db, "CAB-TEST1", world.b_user)
    assert error.value.status_code == 403
    with pytest.raises(HTTPException) as error:
        decline_booking(db, "CAB-TEST1", world.a_user)
    assert error.value.status_code == 400


def test_both_decline_endpoints_use_the_shared_service(db, world):
    from app.api.v1.routes_aggregators import decline_ride
    from app.api.v1.routes_bookings import reject_booking_endpoint
    decline_ride("CAB-TEST1", db=db, current_user=world.a_user)
    reject_booking_endpoint("CAB-TEST1", db=db, current_user=world.b_user)
    db.refresh(world.booking)
    assert world.booking.status == BookingStatus.PROVIDER_REJECTED


# ---- 3. driver completion ------------------------------------------------

def test_only_assigned_driver_completes_and_only_from_on_trip(db, world):
    driver = _assigned(db, world)
    with pytest.raises(HTTPException) as error:
        complete_trip(db, world.booking, driver)
    assert error.value.status_code == 400  # not started yet

    world.booking.status = BookingStatus.ON_TRIP
    db.commit()
    other = db.query(Driver).filter(Driver.aggregator_id == world.b.id).one()
    with pytest.raises(HTTPException) as error:
        complete_trip(db, world.booking, other)
    assert error.value.status_code == 403

    with pytest.raises(HTTPException) as error:
        complete_trip(db, world.booking, driver)
    assert error.value.status_code == 422  # PD-07: the port return needs a GPS fix

    done = complete_trip(db, world.booking, driver, latitude=17.69, longitude=83.29)
    assert done.status == BookingStatus.COMPLETED
    assert (done.final_return_latitude, done.final_return_longitude) == (17.69, 83.29)
    # A retry is a no-op and keeps the first return fix.
    again = complete_trip(db, world.booking, driver, latitude=1.0, longitude=1.0)
    assert again.status == BookingStatus.COMPLETED and again.final_return_latitude == 17.69


def test_arrival_cannot_rewrite_a_completed_trip(db, world):
    from app.api.v1 import routes_drivers
    driver = _assigned(db, world)
    world.booking.status = BookingStatus.COMPLETED
    db.commit()
    with pytest.raises(HTTPException) as error:
        asyncio.run(routes_drivers.driver_arrived(world.booking.id, db=db, driver=driver))
    assert error.value.status_code == 400
    db.refresh(world.booking)
    assert world.booking.status == BookingStatus.COMPLETED


def test_booking_service_has_no_second_reject_path():
    assert not hasattr(booking_service, "reject_booking")


def test_new_vehicle_match_does_not_expand_an_existing_offer(db, world):
    _, newcomer = _provider(db, world.port, "newcomer")
    assert not booking_service.is_provider_eligible_for_booking(db, world.booking, newcomer)
    assert not decline_booking(db, "CAB-TEST1", world.a_user)["cancelled"]
    assert decline_booking(db, "CAB-TEST1", world.b_user)["cancelled"]


def test_unmatched_vehicle_has_no_broadcast_fallback(db, world):
    assert booking_service.get_eligible_providers_for_ride(
        db, world.booking.ride_type, world.port.name, "bus", "Tour Bus",
    ) == []


# ---- F11-03: lifecycle WhatsApp sends are durable notices ---------------

def test_lifecycle_sends_commit_as_notices_with_the_state_change(db, world):
    from app.api.v1 import routes_drivers
    from app.db.models.booking_notice import BookingNotice

    decline_booking(db, "CAB-TEST1", world.a_user)
    decline_booking(db, "CAB-TEST1", world.b_user)
    driver = _assigned(db, world)
    world.booking.status = BookingStatus.DRIVER_ACCEPTED
    db.commit()
    asyncio.run(routes_drivers.driver_arrived(world.booking.id, db=db, driver=driver))
    world.booking.status = BookingStatus.ON_TRIP
    db.commit()
    complete_trip(db, world.booking, driver, latitude=17.69, longitude=83.29)
    complete_trip(db, world.booking, driver, latitude=17.69, longitude=83.29)  # retry adds nothing
    rows = db.query(BookingNotice).filter_by(booking_id=world.booking.id).order_by(BookingNotice.id).all()
    assert [(r.event, r.template, r.recipient_kind, r.recipient_id) for r in rows] == [
        ("all_providers_rejected", "crew_trip_rejection", "crew", world.crew.id),
        ("driver_arrived", "crew_driver_arrival", "crew", world.crew.id),
        ("trip_completed", "crew_review_request", "crew", world.crew.id),
    ]
    # WhatsApp is not configured in tests: never reached the provider, so retried.
    assert {r.status for r in rows} == {"FAILED"} and all(r.attempts >= 1 for r in rows)


def test_notice_outcomes_separate_refused_from_ambiguous(db, world, monkeypatch):
    from app.core.config import settings
    from app.db.models.booking_notice import BookingNotice
    from app.services import booking_notices

    for name, value in (("WHATSAPP_ENABLED", True), ("WHATSAPP_ACCESS_TOKEN", "t"), ("WHATSAPP_PHONE_NUMBER_ID", "p")):
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(booking_notices, "_phone", lambda db, notice: "+919999999999")
    for event in ("refused", "ambiguous", "raised", "accepted"):
        booking_notices.add_notice(db, world.booking.id, event, "crew", world.crew.id, event, [])
    db.commit()

    def sender(template):
        def send(phone, *params, on_rejected=None):
            if template == "refused":
                on_rejected()  # 4xx: the provider definitively did not take it
                return False
            if template == "raised":
                raise TimeoutError
            return template == "accepted"
        return send
    monkeypatch.setattr(booking_notices, "_sender", sender)
    calls = []
    for _ in range(5):
        booking_notices.deliver(db, booking_id=world.booking.id)
        calls.append({r.event: (r.status, r.attempts) for r in db.query(BookingNotice).all()})
    assert calls[-1] == {
        "refused": ("FAILED", booking_notices.MAX_ATTEMPTS),  # retried, then left for review
        "ambiguous": ("UNKNOWN", 1),  # never resent blindly
        "raised": ("UNKNOWN", 1),
        "accepted": ("SENT", 1),
    }


def test_notice_without_recipient_is_skipped(db, world):
    from app.db.models.booking_notice import BookingNotice
    from app.services import booking_notices

    booking_notices.add_notice(db, world.booking.id, "x", "crew", None, "crew_trip_rejection", [])
    db.commit()
    assert db.query(BookingNotice).count() == 0
