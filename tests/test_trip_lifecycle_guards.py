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


def test_driver_arrival_records_one_attributed_timeline_event(db, world):
    from app.api.v1 import routes_drivers
    from app.services.timeline_service import get_booking_timeline

    driver = _assigned(db, world)
    asyncio.run(routes_drivers.driver_arrived(world.booking.id, db=db, driver=driver))
    asyncio.run(routes_drivers.driver_arrived(world.booking.id, db=db, driver=driver))
    events = [event for event in get_booking_timeline(db, world.booking.id) if event['event_type'] == 'DRIVER_ARRIVED']
    assert len(events) == 1
    assert (events[0]['actor_type'], events[0]['actor_id'], events[0]['event_label']) == ('driver', driver.id, 'Driver Arrived')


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
    # The arrival event also carries its time, so a driver given the trip back can arrive again.
    assert [(r.event.rsplit(":", 1)[0] if r.event.count(":") == 2 else r.event, r.template, r.recipient_kind, r.recipient_id)
            for r in rows] == [
        ("all_providers_rejected", "crew_trip_rejection", "crew", world.crew.id),
        (f"driver_arrived:{driver.id}", "crew_driver_arrival", "crew", world.crew.id),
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


def _return_link(db, world):
    from datetime import datetime, timedelta, timezone
    from app.services.magic_link_service import create_or_refresh_magic_link
    booking = world.booking
    booking.status = BookingStatus.ON_TRIP
    booking.trip_started_at = booking.started_at = datetime.now(timezone.utc) - timedelta(hours=6)
    booking.quote_snapshot = {"trip_type": "package_trip", "quoted_price": 2000,
                              "included_minutes": 300, "extra_hour_rate": 300}
    link = create_or_refresh_magic_link(db, booking, world.a.id)
    link.otp_verified_at = datetime.now(timezone.utc)
    db.commit()
    return link


def test_first_return_persists_projection_and_fare_in_one_commit(db, world, monkeypatch):
    from app.api.v1.routes_bookings import MarkReachedIn, mark_magic_link_stop_reached
    link = _return_link(db, world)
    observations = []
    original = db.commit
    def commit():
        observations.append((world.booking.final_return_at, world.booking.final_fare))
        original()
    monkeypatch.setattr(db, "commit", commit)
    mark_magic_link_stop_reached(link.token, "trip_end", MarkReachedIn(latitude=17.69, longitude=83.29), db)
    assert observations
    assert all(at is not None and fare is not None for at, fare in observations)
    assert world.booking.final_return_at is not None
    first = world.booking.final_return_at
    mark_magic_link_stop_reached(link.token, "trip_end", MarkReachedIn(latitude=18, longitude=84), db)
    assert world.booking.final_return_at == first


def test_assignment_retry_never_extends_expired_original_link(db, world):
    from datetime import datetime, timedelta, timezone
    from app.services.magic_link_service import create_or_refresh_magic_link
    link = _return_link(db, world)
    expiry = datetime.now(timezone.utc) - timedelta(hours=1)
    link.expires_at = expiry
    db.commit()
    create_or_refresh_magic_link(db, world.booking, world.a.id)
    assert link.expires_at.replace(tzinfo=timezone.utc) == expiry


def test_unverified_bearer_contains_only_generic_verification_fields(db, world):
    from app.services.magic_link_service import serialize_magic_link_bearer_payload
    link = _return_link(db, world)
    link.otp_verified_at = None
    result = serialize_magic_link_bearer_payload(link)
    assert set(result) == {"otp_verified", "status", "branding", "description", "instruction",
                           "port_timezone", "pickup_stop"}
    assert result["status"] == "verification_required"


def test_recovery_reissues_fresh_scope_and_audits_current_assignment(db, world):
    from app.api.v1.routes_bookings import MagicLinkReissueIn, reissue_booking_magic_link
    from app.db.models.driver_magic_link import DriverMagicLink
    from app.services.magic_link_service import get_magic_link_by_token
    link = _return_link(db, world)
    driver = world.a.drivers[0]
    world.booking.provider_id = world.booking.aggregator_id = world.a.id
    world.booking.driver_id = world.booking.assigned_driver_id = driver.id
    old_token = link.token
    db.commit()
    body = MagicLinkReissueIn(reason="Driver lost access to the link", expected_driver_id=driver.id)
    result = reissue_booking_magic_link(world.booking.booking_id, body, db, world.a_user)
    assert result["magic_link"]["token"] != old_token
    assert db.query(DriverMagicLink).one().otp_verified_at is None
    audit = db.query(BookingTimeline).filter_by(event_type="MAGIC_LINK_REISSUED").one()
    assert audit.actor_id == world.a_user.id
    assert audit.event_metadata["reason"] == body.reason
    with pytest.raises(HTTPException):
        get_magic_link_by_token(db, old_token)
    with pytest.raises(HTTPException) as stale:
        reissue_booking_magic_link(world.booking.booking_id,
            body.model_copy(update={"expected_driver_id": driver.id + 999}), db, world.a_user)
    assert stale.value.status_code == 409


def test_central_recovery_is_only_for_inactive_provider_ongoing_continuity(db, world):
    from app.api.v1.routes_bookings import MagicLinkReissueIn, reissue_booking_magic_link
    link = _return_link(db, world)
    driver = world.a.drivers[0]
    world.booking.provider_id = world.booking.aggregator_id = world.a.id
    world.booking.driver_id = world.booking.assigned_driver_id = driver.id
    admin = User(email="central@example.test", hashed_password="x", role="superadmin")
    db.add(admin)
    db.commit()
    body = MagicLinkReissueIn(reason="Provider suspended during current trip", expected_driver_id=driver.id)
    with pytest.raises(HTTPException) as active_provider:
        reissue_booking_magic_link(world.booking.booking_id, body, db, admin)
    assert active_provider.value.status_code == 403
    world.a.status = "Inactive"
    db.commit()
    result = reissue_booking_magic_link(world.booking.booking_id, body, db, admin)
    assert result["magic_link"]["token"] == link.token
    assert db.query(BookingTimeline).filter_by(event_type="MAGIC_LINK_REISSUED").count() == 1
    world.booking.status = BookingStatus.COMPLETED
    db.commit()
    with pytest.raises(HTTPException):
        reissue_booking_magic_link(world.booking.booking_id, body, db, admin)


def test_last_original_provider_withdrawal_closes_without_fabricating_decline(db, world):
    from app.services.booking_service import reconcile_withdrawn_provider_offers
    from app.services.booking_owner_guard import require_no_unfinished_booking
    decline_booking(db, world.booking.booking_id, world.a_user)
    world.b.status = "Suspended"
    db.flush()
    reconcile_withdrawn_provider_offers(db, world.b.id, world.stranger.id)
    db.commit()
    assert world.booking.status == BookingStatus.SERVICE_UNAVAILABLE
    assert db.query(BookingProviderRejection).filter_by(booking_id=world.booking.id).count() == 1
    require_no_unfinished_booking(db, world.crew.id)
    assert db.query(BookingTimeline).filter_by(event_type="SERVICE_UNAVAILABLE").count() == 1
    reconcile_withdrawn_provider_offers(db, world.b.id, world.stranger.id)
    db.commit()
    assert db.query(BookingTimeline).filter_by(event_type="SERVICE_UNAVAILABLE").count() == 1


def test_provider_withdrawal_keeps_pending_when_original_recipient_can_serve(db, world):
    from app.services.booking_service import reconcile_withdrawn_provider_offers
    world.b.status = "Suspended"
    db.flush()
    reconcile_withdrawn_provider_offers(db, world.b.id, world.stranger.id)
    db.commit()
    assert world.booking.status == BookingStatus.PENDING_PROVIDER_RESPONSE


def test_fare_failure_cannot_commit_a_half_recorded_return(db, world, monkeypatch):
    from app.api.v1.routes_bookings import MarkReachedIn, mark_magic_link_stop_reached
    from app.db.models.driver_magic_link import DriverMagicLinkReachEvent
    link = _return_link(db, world)
    token, booking_id = link.token, world.booking.id
    def broken(*args):
        raise RuntimeError("fare failed")
    monkeypatch.setattr(booking_service, "finalize_fare", broken)
    with pytest.raises(RuntimeError):
        mark_magic_link_stop_reached(token, "trip_end", MarkReachedIn(latitude=17.69, longitude=83.29), db)
    db.rollback()
    db.expire_all()
    assert db.query(DriverMagicLinkReachEvent).count() == 0
    booking = db.get(CabBooking, booking_id)
    assert booking.final_return_at is None
    assert booking.final_fare is None


def test_withdrawn_offer_notices_are_skipped_before_any_provider_call(db, world, monkeypatch):
    from app.services import booking_notices
    from app.db.models.booking_notice import BookingNotice
    world.booking.status = BookingStatus.SERVICE_UNAVAILABLE
    for kind, recipient, template in [
        ("provider", world.a.id, "provider_transfer_trip_request"),
        ("crew", world.crew.id, "crew_transfer_trip_state"),
    ]:
        booking_notices.add_notice(db, world.booking.id, template, kind, recipient, template, [])
    db.commit()
    def forbidden(*args):
        raise AssertionError("A withdrawn offer must not send a pending notice")
    monkeypatch.setattr(booking_notices, "_sender", forbidden)
    booking_notices.deliver(db, booking_id=world.booking.id)
    assert {row.status for row in db.query(BookingNotice).all()} == {"SKIPPED"}


def test_service_unavailable_trip_is_excluded_from_ashore_unknown_counts(db, world):
    from app.services.crew_ashore import crew_ashore_breakdown
    world.booking.status = BookingStatus.SERVICE_UNAVAILABLE
    db.commit()
    breakdown = crew_ashore_breakdown(db, [world.crew.id])
    assert breakdown.unknown_bookings == 0
    assert breakdown.unknown_seats == 0
