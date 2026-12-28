"""Owner's magic link specification, 26 Dec 2026: six services on both vessel classes, through the driver links."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, Response
from fastapi.testclient import TestClient

from app.api.v1 import routes_agency_transfers as transfers, routes_crew as api
from app.db.models.agency_transfer import AgencyTransfer
from app.db.models.aggregator_profile import AggregatorProfile
from app.db.models.cab_booking import BookingStatus, CabBooking
from app.db.models.driver import Driver
from app.db.models.user import User
from app.db.models.welfare_facility import WelfareFacility, WelfareFacilityPortLink
from app.db.session import get_db
from app.main import app
from app.services import shore_leave_figures as figures
from app.services.magic_link_service import create_or_refresh_magic_link, rotate_magic_link
from test_book_a_cab import cab, fixture  # noqa: F401 - pytest fixtures
from test_call_cab_quotes import env, request as quote  # noqa: F401
from test_crew_management_workflows import context  # noqa: F401
from test_manual_testing_defects import world  # noqa: F401

OUT = ["immigration_out_reached", "immigration_out_completed"]
IN = ["immigration_in_reached", "immigration_in_completed"]
GPS = {"latitude": 17.69, "longitude": 83.29}
CLASSES = ["COASTAL", "FOREIGN_GOING"]


def facility(db, port_id, user_id):
    row = WelfareFacility(canonical_name="Seafarers Centre", facility_type="SEAFARERS_CENTRE",
                          publication_state="PUBLISHED", created_by_user_id=user_id, updated_by_user_id=user_id)
    db.add(row)
    db.flush()
    db.add(WelfareFacilityPortLink(facility_id=row.id, port_id=port_id))
    db.flush()
    return row


@pytest.fixture
def ride(cab, monkeypatch):
    """Book one crew service, give it a driver, and drive it through its public link."""
    e = cab
    monkeypatch.setattr(e.db, "commit", e.db.flush)
    monkeypatch.setattr("app.services.attempt_limits.ATTEMPT_COOLDOWN", timedelta(0))
    app.dependency_overrides[get_db] = lambda: e.db
    client = TestClient(app)

    def start(trip, cls, *, back=False):
        e.call.vessel_classification = cls
        e.case.profile.nationality = "IN"
        e.case.profile.ride_otp = "4821"
        body = quote(e, trip)
        body.scheduled_time = fixture.NOW + timedelta(hours=1)
        if back:
            body.planned_return = "23:59"  # later than any pickup today, whatever time the tests run
        booked = e.db.query(CabBooking).filter_by(
            booking_id=api.book_cab(body, db=e.db, current_user=e.user).booking_id).one()
        owner = User(email="driver-owner@example.test", hashed_password="x", role="aggregator")
        e.db.add(owner)
        e.db.flush()
        provider = AggregatorProfile(user_id=owner.id, company_name="Cabs", provider_type="aggregator",
                                     operating_port_id=e.port.id, status="Active")
        e.db.add(provider)
        e.db.flush()
        driver = Driver(aggregator_id=provider.id, name="Driver", phone="+910000000000", hpid="D-CHECK",
                        vehicle_number="CHECK-1", vehicle_type="ac", status="Available")
        e.db.add(driver)
        e.db.flush()
        booked.provider_id = booked.aggregator_id = provider.id
        booked.driver_id = booked.assigned_driver_id = driver.id
        booked.status = BookingStatus.DRIVER_ASSIGNED
        e.db.flush()
        link = create_or_refresh_magic_link(e.db, booked, None)
        e.db.flush()

        def post(path, **data):
            return client.post(f"/api/v1/bookings/magic/{link.token}/{path}", **data)

        def get():
            return client.get(f"/api/v1/bookings/magic/{link.token}").json()

        return SimpleNamespace(e=e, booked=booked, link=link, post=post, get=get,
                               reach=lambda stop: post(f"stops/{stop}/reached", json=GPS))

    try:
        yield start
    finally:
        app.dependency_overrides.pop(get_db, None)


def ids(trip):
    return [stop["id"] for stop in trip.get()["itinerary"]]


@pytest.mark.parametrize("cls", CLASSES)
@pytest.mark.parametrize("service,back,expected", [
    ("book_a_cab", False, OUT + IN), ("package_trip", False, OUT + IN),
    ("coordinated_transfer", False, None), ("coordinated_transfer", True, OUT + IN)])
def test_crew_services(ride, cls, service, back, expected):
    trip = ride(service, cls, back=back)
    hourly = service != "coordinated_transfer"
    # On hourly services the OTP waits for the pickup; the pickup never waits for the OTP.
    if hourly:
        assert trip.post("verify-otp", json={"otp": "4821"}).status_code == 409
    assert trip.reach("pickup").status_code == 200
    arrived = trip.booked.arrived_at
    ashore = lambda: sum(j.ashore for j in figures._bookings(trip.e.db, {trip.e.call.id: trip.e.call}, None))
    assert ashore() == 0  # the cab is waiting; nobody has started
    assert trip.reach("trip_end").status_code in (401, 403, 409)
    assert trip.post("verify-otp", json={"otp": "4821"}).status_code == 200
    assert ashore() == trip.booked.num_passengers
    trip.reach("pickup")
    assert trip.booked.arrived_at == arrived

    marks = [s for s in ids(trip) if s.startswith("immigration")]
    if cls == "COASTAL":
        assert marks == []
    elif expected:
        assert marks == expected
    else:
        assert marks in (OUT, OUT + IN)  # one way, unless the booking form recorded a planned return
        assert (marks == OUT + IN) == bool(trip.booked.planned_return_time)

    # Add Stop needs a name and a real Yes or No.
    for bad in ({"name": "Mall"}, {"name": "Mall", "is_welfare_facility": "yes"}, {"name": " ", "is_welfare_facility": False}):
        assert trip.post("stops", json=bad).status_code == 422
    known = facility(trip.e.db, trip.e.port.id, trip.e.user.id)
    if marks:
        assert trip.reach(OUT[1]).status_code == 409  # completed before reached
    assert trip.post("stops", json={"name": "seafarers centre", "is_welfare_facility": True}).status_code == 200
    # A name never makes a stop an immigration step.
    assert trip.post("stops", json={"name": "Immigration office", "is_welfare_facility": False}).status_code == 200
    added = [s for s in trip.get()["itinerary"] if s["is_welfare_facility"] is not None]
    assert [(s["type"], s["is_welfare_facility"]) for s in added] == [("facility", True), ("waypoint", False)]
    assert next(s for s in trip.link.itinerary_stops if s["id"] == added[0]["id"])["facility_id"] == known.id
    if marks:
        assert trip.reach(added[0]["id"]).status_code == 409
        for stop in OUT:
            assert trip.reach(stop).status_code == 200
    first = {s["id"]: s["reached_at"] for s in trip.get()["itinerary"]}
    for stop in marks[:2] + [added[0]["id"], added[1]["id"]]:
        assert trip.reach(stop).status_code == 200  # a retry is accepted
    assert all(s["reached_at"] == first[s["id"]] for s in trip.get()["itinerary"] if first[s["id"]])
    events = [r.stop_id for r in trip.link.reach_events]
    assert len(events) == len(set(events))

    toll = trip.post("expenses", data={"kind": "TOLL", "amount": "120", "client_key": "key-toll-1"})
    assert toll.status_code == (200 if hourly else 409), toll.text
    assert (trip.get()["fare"]["breakdown"] is not None) == hourly
    if marks[2:]:
        assert trip.reach("trip_end").status_code == 409 and trip.post("complete-ride", json=GPS).status_code == 409
        for stop in IN:
            assert trip.reach(stop).status_code == 200
        assert trip.post("stops", json={"name": "Late", "is_welfare_facility": False}).status_code == 409
    assert trip.post("complete-ride", json=GPS).status_code == 200
    e = trip.e
    # One test transaction has one database clock, so space the recorded times as real requests would.
    e.db.refresh(trip.link)
    arrived = trip.booked.arrived_at = datetime.now(timezone.utc) - timedelta(hours=4)
    trip.booked.trip_started_at = arrived + timedelta(minutes=1)
    for n, event in enumerate(sorted(trip.link.reach_events, key=lambda r: r.id)):
        event.reached_at = arrived + timedelta(minutes=10 * n)
    trip.booked.final_return_at = arrived + timedelta(hours=3)
    e.db.flush()
    row = figures.summarise(e.db, [e.call])
    assert (row["facility_visits"], row["unique_facilities"], row["journeys"]) == (1, 1, 1)
    assert (row["full_duration"]["journeys"], row["meaningful_duration"]["journeys"]) == (1, int(cls == "COASTAL" or len(marks) == 4))


def test_a_new_driver_starts_again_and_an_unknown_class_is_reported(ride):
    trip = ride("book_a_cab", "FOREIGN_GOING")
    trip.reach("pickup")
    rotate_magic_link(trip.e.db, trip.booked, new_driver=True)
    assert trip.booked.arrived_at is None and trip.reach("pickup").status_code == 200
    trip.e.call.vessel_classification = None
    trip.e.db.flush()
    assert trip.post("verify-otp", json={"otp": "4821"}).status_code == 200
    page = trip.get()
    assert page["vessel_class_missing"] and not [s for s in page["itinerary"] if s["type"] == "immigration"]
    # The checkpoints were fixed at the start, so correcting the class never blocks a running trip.
    trip.e.call.vessel_classification = "FOREIGN_GOING"
    trip.e.db.flush()
    assert not trip.get()["vessel_class_missing"] and trip.reach("trip_end").status_code == 200


def test_a_trip_already_running_at_release_is_never_asked_for_checkpoints(ride):
    trip = ride("package_trip", "FOREIGN_GOING")
    trip.booked.status = BookingStatus.ON_TRIP
    trip.booked.trip_started_at = trip.booked.started_at = datetime.now(timezone.utc) - timedelta(hours=1)
    trip.link.itinerary_stops = [s for s in trip.link.itinerary_stops if s["type"] != "immigration"]
    trip.link.otp_verified_at = datetime.now(timezone.utc)
    trip.e.db.flush()
    assert not [s for s in ids(trip) if s.startswith("immigration")]
    assert trip.reach("trip_end").status_code == 200
    # No pickup time was recorded, so the fare waits for a person instead of being guessed.
    assert trip.booked.final_fare is None and trip.get()["fare"]["breakdown"]["review_required"]


def agency_trip(world, kind, cls, direction=None):
    world.call.vessel_classification = cls
    member = world.incoming() if kind == "SIGN_ON" else world.add()
    world.db.commit()
    assignment = member["assignment_id"] if isinstance(member, dict) else member.assignment_id
    row = transfers.create(transfers.TransferIn(vessel_call_id=world.call.id, provider_id=world.provider.id,
        assignment_ids=[assignment], movement_type=kind, trip_direction=direction, pickup="Gate", destination="Clinic",
        travel_at=datetime.now(timezone.utc) + timedelta(hours=1)), db=world.db, actor=world.agent)
    transfers.action(row["id"], transfers.ActionIn(action="accept"), db=world.db, actor=world.provider_user)
    token = transfers.action(row["id"], transfers.ActionIn(action="assign", driver_id=world.driver.id),
                             db=world.db, actor=world.provider_user)["driver_token"]
    return lambda **body: transfers.public_action(transfers.DriverAction(**body), Response(), token, world.db)


@pytest.mark.parametrize("cls", CLASSES)
@pytest.mark.parametrize("kind,direction,expected", [
    ("SIGN_ON", None, IN), ("SIGN_OFF", None, OUT),
    ("TRANSFER", "OUTBOUND", OUT), ("TRANSFER", "INBOUND", IN), ("TRANSFER", "RETURN", OUT + IN)])
def test_agency_services(world, cls, kind, direction, expected):
    drive = agency_trip(world, kind, cls, direction)
    page = drive(action="start")
    ashore = lambda: sum(j.ashore for j in figures._transfers(world.db, {world.call.id: world.call}, None))
    assert ashore() == int(kind == "TRANSFER")  # joining and leaving crew are not on shore leave
    marks = [s["id"] for s in page["itinerary"] if s["type"] == "immigration"]
    assert marks == (expected if cls == "FOREIGN_GOING" else [])
    assert "fare" not in page and "expenses" not in page
    with pytest.raises(HTTPException) as unanswered:
        drive(action="add_stop", name="Clinic stop")
    assert unanswered.value.status_code == 422
    for stop in [m for m in marks if m in OUT]:
        drive(action="reach_stop", stop_id=stop)
    for name, answer in (("Seafarers Centre", True), ("Immigration office", False)):
        page = drive(action="add_stop", name=name, is_welfare_facility=answer)
    for stop in [s for s in page["itinerary"] if s["type"] == "stop"]:
        first = drive(action="reach_stop", stop_id=stop["id"])
        assert drive(action="reach_stop", stop_id=stop["id"])["itinerary"] == first["itinerary"]
    for stop in [m for m in marks if m in IN]:
        with pytest.raises(HTTPException) as early:
            drive(action="complete")
        assert early.value.status_code == 409
        drive(action="reach_stop", stop_id=stop)
    done = drive(action="complete")
    assert done["status"] == "COMPLETED" and ashore() == 0
    assert [s["is_welfare_facility"] for s in done["itinerary"] if s["type"] == "stop"] == [True, False]

    # SQLite keeps whole seconds, so give the trip a real length.
    trip = world.db.query(AgencyTransfer).one()
    trip.started_at -= timedelta(hours=1)
    world.db.commit()
    row = figures.summarise(world.db, [world.call])
    counted = kind == "TRANSFER"
    assert row["facility_visits"] == int(counted)
    assert row["passenger_journeys"] == int(counted and direction != "INBOUND")
    assert row["full_duration"]["journeys"] == int(direction == "RETURN")
    assert row["meaningful_duration"]["journeys"] == int(direction == "RETURN")


def test_agency_direction_is_required_only_for_crew_transfers(world):
    base = dict(vessel_call_id=1, provider_id=1, pickup="Gate", destination="Town", travel_at=datetime.now(timezone.utc))
    for wrong in (dict(movement_type="TRANSFER", assignment_ids=[1]),
                  dict(movement_type="SIGN_ON", assignment_ids=[1], trip_direction="INBOUND"),
                  dict(movement_type="TRANSFER", passenger_kind="OTHER", passenger_count=2, trip_direction="RETURN")):
        with pytest.raises(ValueError):
            transfers.TransferIn(**base, **wrong)


def journey(call_id, seats, full=None, meaningful=None, stops=()):
    return figures.Journey(call_id, seats, frozenset(f"{call_id}-{n}" for n in range(seats)), full, meaningful, stops)


def test_figures_add_totals_before_dividing_and_say_what_is_estimated(monkeypatch):
    call = lambda n, agency=1, name="Agency": SimpleNamespace(id=n, agency_id=agency, agency_name=name)
    managed, unmanaged, no_list = call(1), call(2, None, "Other"), call(3)
    rows = [journey(1, 1, 60, 30, (("known", 7),)), journey(1, 3, 180, None, (("known", 7), ("stop", "mall"))),
            journey(2, 33, None), journey(3, 5, 60)]
    monkeypatch.setattr(figures, "_bookings", lambda db, calls, *a: [r for r in rows if r.call_id in calls])
    monkeypatch.setattr(figures, "_transfers", lambda *a: [])
    monkeypatch.setattr("app.services.crew_linkage.onboard_and_eligible", lambda db, c: {1: (20, 10), 3: (0, 0)}[c.id])
    monkeypatch.setattr("app.services.welfare_disclosure.threshold", lambda: 5)
    row = figures.summarise(None, [managed, unmanaged, no_list])
    # 1 + 3 + 33 journeys over 20 + 22 crew. The call with no crew list is on neither side.
    assert (row["utilisation_journeys"], row["crew_onboard"], row["estimated_calls"], row["calls_without_crew_list"]) == (37, 42, 1, 1)
    assert row["utilisation_percent"] is None and row["known_crew_utilisation_percent"] == pytest.approx(37 * 100 / 42)
    assert row["estimated_crew"] == 22
    assert row["full_duration"] == {"minutes": (60 + 180 + 60) / 3, "journeys": 3, "passengers": 9, "withheld": False,
                                    "excluded": {"no_return_recorded": 1}}
    assert row["meaningful_duration"]["minutes"] == 30
    assert (row["facility_visits"], row["unique_facilities"], row["unlinked_facility_visits"]) == (3, 1, 1)
    # Not capped at 100, and a company never sees an average of too few people.
    alone = figures.summarise(None, [unmanaged], company_id=1)
    assert alone["utilisation_percent"] == 150
    assert figures.summarise(None, [managed], company_id=1)["meaningful_duration"]["withheld"]
    assert figures.summarise(None, [no_list])["utilisation_percent"] is None


def test_worked_duration_example():
    """One journey is one sample however full the cab, and Foreign-Going counts only the time between immigration steps."""
    average = figures._average([journey(1, 3, 5 * 60), journey(1, 4, 3 * 60)], "full", None)
    assert average["minutes"] == 4 * 60
    at = lambda hour: datetime(2026, 12, 26, hour, tzinfo=timezone.utc)
    marks = {OUT[1]: at(11), IN[0]: at(14)}
    clock = lambda h, m: at(h).replace(minute=m)
    # The addendum's own example: 10:00, 10:45, 15:15, 16:00 is 6h and 4h 30m.
    assert figures._durations("FOREIGN_GOING", at(10), at(16), {OUT[1]: clock(10, 45), IN[0]: clock(15, 15)}) == (360, 270)
    # Immigration out of order, or outside the trip, is not guessed at.
    assert figures._durations("FOREIGN_GOING", at(10), at(16), {OUT[1]: at(15), IN[0]: at(11)}) == (360, None)
    assert figures._durations("FOREIGN_GOING", at(10), at(16), {OUT[1]: at(9), IN[0]: at(15)}) == (360, None)
    assert figures._durations("FOREIGN_GOING", at(10), at(15), marks) == (300, 180)
    assert figures._durations("COASTAL", at(10), at(15), {}) == (300, 300)
    assert figures._durations("FOREIGN_GOING", at(10), at(15), {OUT[1]: at(11)}) == (300, None)
    assert figures._durations(None, at(10), at(15), {}) == (300, None)
    assert figures._durations("COASTAL", None, at(15), {}) == (None, None)


@pytest.mark.parametrize("seconds,fare", [(0, 4000), (1, 4350), (3600, 4350), (3601, 4700)])
def test_the_hour_after_five_hours_starts_at_the_first_second(ride, seconds, fare):
    from app.services.booking_service import fare_breakdown, finalize_fare
    booked = ride("book_a_cab", "FOREIGN_GOING").booked
    booked.arrived_at = fixture.NOW
    booked.trip_started_at = fixture.NOW + timedelta(minutes=30)
    booked.final_return_at = fixture.NOW + timedelta(hours=5, seconds=seconds)
    finalize_fare(booked, booked.final_return_at)
    assert booked.final_fare == fare and fare_breakdown(booked)["extra_hours"] == (fare - 4000) / 350


def test_the_owners_worked_example(ride):
    """Pickup 10:00, OTP 10:30, port 15:15: 4,350. With toll 120 and parking 80: 4,550. Toll corrected to 100: 4,530."""
    from app.api.v1 import routes_bookings
    from app.db.models.book_a_cab import TripExpense

    trip = ride("book_a_cab", "FOREIGN_GOING")
    e, booked = trip.e, trip.booked
    booked.arrived_at, booked.trip_started_at = fixture.NOW, fixture.NOW + timedelta(minutes=30)
    booked.status = BookingStatus.ON_TRIP
    trip.link.otp_verified_at = booked.trip_started_at
    booked.final_return_at = fixture.NOW + timedelta(hours=5, minutes=15)
    e.db.flush()
    for kind, amount, final in (("TOLL", "120", 4470), ("PARKING", "80", 4550)):
        added = trip.post("expenses", data={"kind": kind, "amount": amount, "client_key": f"example-{kind}"})
        assert added.status_code == 200, added.text
        assert booked.final_fare == final
    toll = e.db.query(TripExpense).filter_by(booking_id=booked.id, kind="TOLL").one()
    admin = SimpleNamespace(id=e.user.id, role="superadmin", email="admin@example.test")
    with pytest.raises(ValueError):
        routes_bookings.ExpenseReviewIn(approved_amount=100, note="    ")
    routes_bookings.review_trip_expense(toll.id, routes_bookings.ExpenseReviewIn(approved_amount=100, note="Receipt shows 100"), e.db, admin)
    assert (booked.final_fare, toll.amount, toll.approved_amount) == (4530, 120, 100)


def test_the_specification_examples():
    """Master welfare specification, 25 Dec 2026, section 26: one mixed call, then the crew on board."""
    at = datetime(2026, 12, 25, 11, tzinfo=timezone.utc)

    def started(people, back):
        return figures.Journey(1, people, frozenset(), None, None, (), 0 if back else people, people, people if back else 0,
                               active=not back, started_at=at)

    journeys = [started(3, True), started(3, True), started(4, True), started(3, True), started(3, True), started(4, False),
                figures.Journey(1, 0, frozenset(), None, None, (), booked=2)]
    row = figures.figures(journeys, {1: (24, 18, False)})
    assert (row["booked_rides"], row["booked_passengers"], row["awaiting_pickup"], row["passenger_journeys"]) == (7, 22, 1, 20)
    assert row["progress"] == {"returned": 16, "ashore": 4, "unclear": 0, "active_trips": 1, "completed_journeys": 5}
    assert row["utilisation_percent"] == pytest.approx(83.3333, abs=1e-4)
    # Two calls outside a partnered agency count 22 each.
    assert figures.figures([], {1: (22, 22, True), 2: (22, 22, True)})["crew_onboard"] == 44
