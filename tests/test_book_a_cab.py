"""Enhancement 11: Book a Cab. Real calls, prices and PostgreSQL rows; dispatch is simulated."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from fastapi import HTTPException

from app.api.v1 import routes_bookings, routes_crew as api, routes_pricing_controls as pricing
from app.db.models.book_a_cab import PortCabService, TripExpense
from app.db.models.booking_notice import BookingNotice
from app.db.models.cab_booking import BookingStatus, CabBooking
from app.db.models.pricing_controls import PricingDuration, PricingRideType, PricingRule
from app.services.booking_service import fare_breakdown, fare_clock_start, finalize_fare, frozen_provider_terms, package_final_fare, serialize_booking
from app.services.magic_link_service import _default_itinerary_stops, create_or_refresh_magic_link, rotate_magic_link, serialize_magic_link_public_payload
from test_call_cab_quotes import env, options, request  # noqa: F401 - pytest fixture
import test_shore_leave_status_card as fixture

availability = api._pickup_availability  # the shared booking fixture stubs it out
SEDAN = {"trip_type": "book_a_cab", "quoted_price": 2000, "included_minutes": 300, "extra_hour_rate": 350}


@pytest.mark.parametrize("minutes,fare", [(180, 2000), (300, 2000), (310, 2350), (360, 2350), (370, 2700), (430, 3050)])
def test_owner_fare_table(minutes, fare):
    start = datetime(2026, 12, 25, 4, tzinfo=timezone.utc)
    assert package_final_fare(SEDAN, start, start + timedelta(minutes=minutes)) == fare


@pytest.mark.parametrize("now,pickup,reason", [
    ("20:59", "20:59", None),
    ("21:00", "21:00", "Bookings closed for today. New cab bookings close two hours before the port closing time."),
    ("23:30", "23:30", "Bookings closed for today. New cab bookings close two hours before the port closing time."),
    ("12:00", "22:00", "Choose a pickup time before 21:00. New cab bookings close two hours before the port closing time."),
])
def test_cutoff_messages(now, pickup, reason):
    at = lambda hhmm: datetime(2026, 12, 25, int(hhmm[:2]), int(hhmm[3:]))
    notice, blocked = api._book_a_cab_cutoff(at(pickup), at(now), "06:00", "23:00")
    assert blocked == reason
    assert notice == ("Port closes at 23:00. New cab bookings close at 21:00, two hours before port closing. "
                      "Please plan your return accordingly.")
    if now == "21:00":  # tomorrow morning can still be booked
        assert api._book_a_cab_cutoff(at("09:00") + timedelta(days=1), at(now), "06:00", "23:00")[1] is None


@pytest.fixture
def cab(env):
    e = env
    ride = e.db.query(PricingRideType).filter_by(code="book_a_cab").first()
    if ride is None:
        ride = PricingRideType(code="book_a_cab", name="Book a Cab", supports_duration=True, pricing_mode="package")
        e.db.add(ride)
        e.db.flush()
    term = PricingDuration(port_id=e.port.id, ride_type_id=ride.id, name="First 5 Hours", duration_minutes=300)
    e.db.add(term)
    e.db.flush()
    for cls, base, extra in [("COASTAL", 2000, 350), ("FOREIGN_GOING", 4000, 350)]:
        rule = PricingRule(port_id=e.port.id, ride_type_id=ride.id, vehicle_category_id=e.vehicle.id,
                           duration_id=term.id, provider_type="partner_drivers", base_fare=base,
                           vessel_classification=cls, price_per_extra_hour=extra)
        e.db.add(rule)
        e.rules["book_a_cab", cls] = rule
    e.db.add(PortCabService(port_id=e.port.id, code="book_a_cab", enabled=True))
    e.call.vessel_classification = "COASTAL"
    e.db.flush()
    return e


def book(e):
    body = request(e, "book_a_cab")
    body.scheduled_time = fixture.NOW + timedelta(hours=1)
    body.drop_address = ""
    result = api.book_cab(body, db=e.db, current_user=e.user)
    return e.db.query(CabBooking).filter_by(booking_id=result.booking_id).one()


def test_booking_freezes_the_tariff_and_returns_to_port(cab):
    booked = book(cab)
    assert (booked.trip_type, booked.estimated_price) == ("book_a_cab", 2000)
    assert booked.drop_address.endswith("Main Gate") and (booked.port_id, booked.vessel_call_id) == (cab.port.id, cab.call.id)
    assert [stop["type"] for stop in _default_itinerary_stops(booked)] == ["pickup", "trip_end"]
    rule = cab.rules["book_a_cab", "COASTAL"]
    rule.base_fare, rule.price_per_extra_hour = 9999, 999
    booked.arrived_at = booked.trip_started_at = fixture.NOW
    finalize_fare(booked, fixture.NOW + timedelta(hours=7, minutes=10))
    assert booked.final_fare == 3050


def test_the_port_wall_clock_is_stored_as_the_real_instant(cab, monkeypatch):
    """The booking form sends 09:00 with no offset. Stored bare it showed as 14:30 to the provider."""
    monkeypatch.setattr(api, "_pickup_availability", availability)
    e, zone = cab, ZoneInfo("Asia/Kolkata")
    wall = (datetime.now(zone) + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0, tzinfo=None)
    body = request(e, "book_a_cab")
    body.scheduled_time, body.drop_address = wall, ""
    booked = e.db.query(CabBooking).filter_by(booking_id=api.book_cab(body, db=e.db, current_user=e.user).booking_id).one()
    e.db.refresh(booked)
    assert booked.scheduled_time == wall.replace(tzinfo=zone)


def test_the_ride_back_ends_at_the_port_and_other_trips_where_they_began():
    trip = lambda kind, direction=None, back=None: CabBooking(
        trip_type=kind, quote_snapshot={"transfer_direction": direction} if direction else None, planned_return_time=back,
        pickup_address="Start", pickup_lat=1, pickup_lng=2, drop_address="Finish", drop_lat=3, drop_lng=4)
    end = lambda booking: next((s["address"], s["lat"], s["lng"]) for s in _default_itinerary_stops(booking) if s["type"] == "trip_end")
    assert end(trip("coordinated_transfer", "return_to_port")) == end(trip("coordinated_transfer")) == ("Finish", 3, 4)
    for port_first in (trip("coordinated_transfer", "from_port", "20:00"), trip("coordinated_transfer", None, "20:00"),
                       trip("package_trip"), trip("book_a_cab")):
        assert end(port_first) == ("Start", 1, 2)


def test_owner_foreign_going_sedan_price():
    """Owner, 26 Dec 2026: 4,000 for the first 5 hours, then 350 for each started hour."""
    sedan, start = {**SEDAN, "quoted_price": 4000}, fixture.NOW
    assert [package_final_fare(sedan, start, start + timedelta(minutes=m)) for m in (300, 301, 361)] == [4000, 4350, 4700]


def test_fare_runs_from_pickup_reached_but_only_after_the_otp(cab):
    booked, back = book(cab), fixture.NOW + timedelta(hours=5, minutes=30)
    booked.arrived_at = fixture.NOW
    finalize_fare(booked, back)
    assert booked.final_fare is None  # no OTP, no journey, no fare
    booked.trip_started_at = fixture.NOW + timedelta(minutes=40)
    booked.final_return_at = back
    finalize_fare(booked, back)
    assert (booked.final_fare, fare_breakdown(booked)["actual_minutes"]) == (2350, 330)
    booked.final_fare = None
    for missing_or_late in (None, booked.trip_started_at + timedelta(hours=1)):
        booked.arrived_at = missing_or_late
        finalize_fare(booked, back)  # never timed from the OTP instead: left for review
        assert booked.final_fare is None and fare_breakdown(booked)["review_required"]
    booked.trip_type, booked.arrived_at = "package_trip", fixture.NOW
    assert fare_clock_start(booked) == fixture.NOW


def test_trip_link_arrival_starts_the_clock_once_and_a_new_driver_starts_again(cab, monkeypatch):
    e, booked = cab, book(cab)
    monkeypatch.setattr(e.db, "commit", e.db.flush)
    monkeypatch.setattr("app.services.booking_notices.deliver", lambda *a, **k: 0)
    link = create_or_refresh_magic_link(e.db, booked, None)
    body = routes_bookings.MarkReachedIn(latitude=17.69, longitude=83.29)
    routes_bookings.mark_magic_link_stop_reached(link.token, "pickup", body, e.db)
    first = booked.arrived_at
    routes_bookings.mark_magic_link_stop_reached(link.token, "pickup", body, e.db)
    assert first and booked.arrived_at == first
    booked.driver_id = None
    rotate_magic_link(e.db, booked)  # a new link for the same driver keeps the arrival
    assert booked.arrived_at == first and len(link.reach_events) == 1
    rotate_magic_link(e.db, booked, new_driver=True)
    assert booked.arrived_at is None and link.reach_events == []
    e.db.query(BookingNotice).filter_by(booking_id=booked.id).delete()
    routes_bookings.mark_magic_link_stop_reached(link.token, "pickup", body, e.db)
    second = booked.arrived_at
    assert second and second != first
    booked.trip_started_at = second + timedelta(minutes=5)
    rotate_magic_link(e.db, booked, new_driver=True)  # a provider change during the trip keeps the clock
    assert booked.arrived_at == second and len(link.reach_events) == 1


def test_a_provider_or_an_older_link_never_shows_a_drop(cab, monkeypatch):
    e, booked = cab, book(cab)
    monkeypatch.setattr(e.db, "commit", e.db.flush)
    monkeypatch.setattr("app.services.booking_notices.deliver", lambda *a, **k: 0)
    drop = {"id": "drop", "name": "Drop", "address": "Town", "type": "drop"}
    link = create_or_refresh_magic_link(e.db, booked, None, itinerary_stops=[
        {"id": "pickup", "name": "Pickup", "address": "Gate", "type": "pickup"}, drop])
    assert "drop" not in [s["id"] for s in link.itinerary_stops]
    # A link saved before this rule, with its Drop already reached.
    link.itinerary_stops = [link.itinerary_stops[0], drop, *link.itinerary_stops[1:]]
    e.db.flush()
    body = routes_bookings.MarkReachedIn(latitude=17.69, longitude=83.29)
    for stop in ("pickup", "drop"):
        if stop == "drop":
            link.otp_verified_at = fixture.NOW
        routes_bookings.mark_magic_link_stop_reached(link.token, stop, body, e.db)
    shown = [s["id"] for s in serialize_magic_link_public_payload(link)["itinerary"]]
    assert "drop" not in shown and shown[0] == "pickup" and shown.count("trip_end") == 1
    assert "drop" not in [s["id"] for s in serialize_booking(booked)["itinerary_stops"]]
    assert {event.stop_id for event in link.reach_events} == {"pickup", "drop"}
    assert "drop" in [s["id"] for s in link.itinerary_stops]


def test_switches_are_independent_and_leave_the_way_home_open(cab, monkeypatch):
    e = cab
    admin = SimpleNamespace(role="superadmin", email="admin@example.com", id=e.user.id)
    assert api.get_cab_services(None, e.db, e.user) == {
        "book_a_cab": True, "coordinated_transfer": True, "package_trip": True}
    pricing.set_cab_service(e.port.id, pricing.CabServiceIn(code="book_a_cab", enabled=False), e.db, admin)
    pricing.set_cab_service(e.port.id, pricing.CabServiceIn(code="coordinated_transfer", enabled=False), e.db, admin)
    assert api.get_cab_services(None, e.db, e.user) == {
        "book_a_cab": False, "coordinated_transfer": False, "package_trip": True}
    monkeypatch.setattr(api, "_pickup_availability", availability)
    with pytest.raises(HTTPException) as refused:
        book(e)
    assert refused.value.detail == "This service is not available at your port."
    assert availability(e.db, e.port.code, None, "coordinated_transfer")["reason"] == refused.value.detail
    assert availability(e.db, e.port.code, None, "coordinated_transfer", "return_to_port")["available"]


def test_expenses_add_up_once_and_super_admin_can_correct_them(cab, monkeypatch):
    e, booked = cab, book(cab)
    commission = frozen_provider_terms(booked.quote_snapshot)["commission_amount"]
    link = SimpleNamespace(booking=booked, otp_verified_at=fixture.NOW)
    monkeypatch.setattr(routes_bookings, "_locked_trip_link", lambda db, token: link)
    monkeypatch.setattr(routes_bookings, "get_magic_link_by_token", lambda db, token: link)
    monkeypatch.setattr(routes_bookings, "serialize_magic_link_bearer_payload", lambda link: fare_breakdown(link.booking))
    add = lambda kind, amount, key, remarks="": routes_bookings.add_magic_link_expense(
        "t", kind, Decimal(amount), key, remarks, None, e.db)
    with pytest.raises(HTTPException) as early:
        add("TOLL", "120", "key-early-1")
    assert early.value.status_code == 409
    booked.status, booked.arrived_at, booked.trip_started_at = BookingStatus.ON_TRIP, fixture.NOW, fixture.NOW
    e.db.flush()
    add("TOLL", "120", "key-toll-1")
    add("TOLL", "120", "key-toll-1")  # a retry of the same tap
    with pytest.raises(HTTPException) as duplicate:
        add("TOLL", "120.00", "key-toll-2")
    assert "already recorded" in duplicate.value.detail
    booked.final_return_at = fixture.NOW + timedelta(hours=7)
    finalize_fare(booked, booked.final_return_at)
    # Recorded after the return but before completion: still charged, the clock is not.
    result = add("PARKING", "80", "key-park-1", "Mall")
    assert (result["minimum_fare"], result["extra_hours"], result["extra_hours_charge"]) == (2000, 2, 700)
    assert (result["toll_charges"], result["parking_charges"], result["final_fare"]) == (120, 80, 2900)
    # Owner, 26 Dec 2026: the provider keeps all of it; commission stays what the quote froze.
    assert frozen_provider_terms(booked.quote_snapshot)["commission_amount"] == commission
    finalize_fare(booked, fixture.NOW + timedelta(hours=12))
    assert booked.final_fare == 2900

    toll = e.db.query(TripExpense).filter_by(booking_id=booked.id, kind="TOLL").one()
    review = routes_bookings.ExpenseReviewIn(approved_amount=0, note="Already in the fare")
    with pytest.raises(HTTPException) as forbidden:
        routes_bookings.review_trip_expense(toll.id, review, e.db, e.user)
    assert forbidden.value.status_code == 403
    admin = SimpleNamespace(role="superadmin", email="admin@example.com", id=e.user.id)
    assert routes_bookings.review_trip_expense(toll.id, review, e.db, admin)["final_fare"] == 2780
    assert toll.amount == 120 and serialize_booking(booked)["final_fare"] == 2780


def test_the_other_services_keep_their_fares(env):
    assert options(env, "package_trip")[0].estimated_price == 900
    assert fare_breakdown(SimpleNamespace(trip_type="package_trip", quote_snapshot={})) is None


def test_super_admin_lists_show_the_final_fare_and_defaults_are_additive(cab, monkeypatch):
    from app.api.v1 import routes_superadmin
    from app.db.models.user import User
    e, booked = cab, book(cab)
    booked.final_fare = 2350
    booked.port_id = e.port.id
    e.db.flush()
    row = lambda: next(r for r in routes_superadmin.track_cab_bookings(
        db=e.db, current_user=User(role="superadmin", email="admin@example.com"), port_id=e.port.id,
        status=None, provider_id=None, provider_type=None, date_from=None, date_to=None)
        if r["booking_id"] == booked.booking_id)
    assert (row()["ride_type_label"], row()["final_fare"]) == ("Book a Cab", 2350)
    booked.trip_type = "package_trip"
    e.db.flush()
    assert row()["ride_type_label"] == serialize_booking(booked)["ride_type_label"] == "Shore Leave Package"
    monkeypatch.setattr(e.db, "commit", e.db.flush)
    before = {r.id for r in e.db.query(PricingRule).filter_by(port_id=e.port.id)}
    terms = e.db.query(PricingDuration).filter_by(port_id=e.port.id).count()
    pricing.ensure_default_catalog(e.db, e.port.id)
    assert {r.id for r in e.db.query(PricingRule).filter_by(port_id=e.port.id)} == before
    assert e.db.query(PricingDuration).filter_by(port_id=e.port.id).count() == terms
