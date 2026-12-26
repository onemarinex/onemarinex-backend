"""F07-01/F10-04 frozen quote and first-return fare, F07-07 durable booking
notices, F07-05 cancellation vs. driver/provider writes.

PostgreSQL only (row locks, real routes). Run against a throwaway database;
the race tests commit synthetic rows and delete them afterwards.
"""
import threading
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient

import test_round3_lifecycle_entitlement as round3
from app.db.models.aggregator_profile import AggregatorProfile
from app.db.models.booking_notice import BookingNotice
from app.db.models.cab_booking import BookingStatus, CabBooking, RideType, VehicleType
from app.db.models.crew_profile import CrewProfile
from app.db.models.driver import Driver
from app.db.models.port import Port
from app.db.models.user import User
from app.db.session import SessionLocal, engine
from app.services import booking_notices
from app.services.booking_service import package_final_fare

PG = engine.dialect.name == "postgresql"


def whatsapp_on():
    """F11-03: a notice reaches the sender only when WhatsApp is configured."""
    from contextlib import ExitStack
    from app.core.config import settings
    stack = ExitStack()
    for name, value in (("WHATSAPP_ENABLED", True), ("WHATSAPP_ACCESS_TOKEN", "t"), ("WHATSAPP_PHONE_NUMBER_ID", "p")):
        stack.enter_context(patch.object(settings, name, value))
    return stack
SNAPSHOT = {"trip_type": "package_trip", "quoted_price": 2000, "included_minutes": 300, "extra_hour_rate": 100}


class PackageFareFormula(unittest.TestCase):
    def test_every_started_extra_hour_is_billed_in_full(self):
        start = datetime(2026, 11, 29, 3, 0, tzinfo=timezone.utc)
        cases = {timedelta(minutes=299): 2000, timedelta(minutes=300): 2000,
                 timedelta(minutes=300, seconds=1): 2100, timedelta(minutes=320): 2100,
                 timedelta(minutes=360): 2100, timedelta(minutes=361): 2200,
                 timedelta(minutes=420): 2200, timedelta(minutes=421): 2300}
        for elapsed, expected in cases.items():
            self.assertEqual(package_final_fare(SNAPSHOT, start, start + elapsed), Decimal(expected), elapsed)
        # M10-04 rates: INR 2000 / 300 min / INR 150 per started hour.
        m10 = dict(SNAPSHOT, extra_hour_rate=150)
        self.assertEqual(package_final_fare(m10, start, start + timedelta(minutes=361)), Decimal("2300.00"))

    def test_configured_extra_hour_charge_wins_over_the_per_minute_rate(self):
        from app.api.v1.routes_crew import extra_hour_rate
        rule = SimpleNamespace(price_per_extra_hour=250, price_per_extra_minute=2)
        self.assertEqual(extra_hour_rate(rule), 250.0)
        self.assertEqual(extra_hour_rate(SimpleNamespace(price_per_extra_hour=None, price_per_extra_minute=2)), 120.0)
        self.assertEqual(extra_hour_rate(SimpleNamespace(price_per_extra_hour=None, price_per_extra_minute=None)), 0.0)

    def test_nothing_is_inferred_without_a_package_snapshot(self):
        start = datetime(2026, 11, 29, tzinfo=timezone.utc)
        self.assertIsNone(package_final_fare(None, start, start + timedelta(hours=9)))
        self.assertIsNone(package_final_fare(dict(SNAPSHOT, trip_type="coordinated_transfer"), start, start))
        self.assertIsNone(package_final_fare(SNAPSHOT, None, start))


@unittest.skipUnless(PG, "PostgreSQL fixture database required")
class BookingRouteQuoteAndNotices(unittest.TestCase):
    # Borrow the fixture harness without re-running round3's own tests.
    L = round3.LifecycleEntitlement
    setUp, tearDown, vessel, assign, card = L.setUp, L.tearDown, L.vessel, L.assign, L.card
    member, body, booking_stubs = L.member, L.body, L.booking_stubs
    def booked(self, *, deliver=True, sent=True):
        self.member()
        port = self.db.query(Port).filter_by(code="port_test").one()
        provider_user = User(email="provider-" + uuid.uuid4().hex + "@example.test",
                             role="aggregator", hashed_password="x")
        self.db.add(provider_user)
        self.db.flush()
        provider = AggregatorProfile(user_id=provider_user.id, company_name="Fixture provider",
            operating_port_id=port.id, provider_type="partnered_driver", status="Active")
        self.db.add(provider)
        self.db.flush()
        self.db.add(Driver(aggregator_id=provider.id, name="Fixture driver", phone="9000000000",
                          vehicle_number="FIXTURE", vehicle_type="ac", status="Available"))
        self.db.flush()
        body = self.body()
        body.trip_type = "package_trip"
        body.idempotency_key = "quote-" + uuid.uuid4().hex[:12]
        calls = []

        def fare(*args, **kwargs):
            calls.append(kwargs)
            kwargs["quote_out"].update(SNAPSHOT, pricing_rule_id=7, pricing_rule_version=3)
            return 2000.0, 12.0

        with self.booking_stubs(fare=fare) as stack:
            stack.enter_context(patch("app.api.v1.routes_crew.get_eligible_providers_for_ride", return_value=[provider]))
            stack.enter_context(whatsapp_on())
            stack.enter_context(patch("app.services.booking_notices._sender", return_value=lambda *a, **k: sent))
            stack.enter_context(patch("app.services.booking_notices._phone", return_value="+910000000000"))
            if not deliver:
                stack.enter_context(patch("app.services.booking_notices.deliver"))
            out = round3.book_cab(body, db=self.db, current_user=self.crew)
        saved = self.db.query(CabBooking).filter_by(booking_id=out.booking_id).one()
        return saved, calls

    def test_package_is_priced_as_package_and_quote_is_frozen(self):
        saved, calls = self.booked()
        self.assertEqual(calls[0]["trip_type"], "package_trip")
        self.assertEqual(saved.quote_snapshot["pricing_rule_id"], 7)
        self.assertEqual(saved.quote_snapshot["included_minutes"], 300)
        self.assertEqual(float(saved.estimated_price), 2000.0)
        self.assertIsNone(saved.final_fare)

    def test_notices_commit_with_booking_and_are_sent_once(self):
        saved, _ = self.booked()
        rows = self.db.query(BookingNotice).filter_by(booking_id=saved.id).all()
        self.assertEqual({(r.recipient_kind, r.status) for r in rows}, {("crew", "SENT"), ("provider", "SENT")})

    def test_process_lost_after_commit_is_recovered_without_duplicates(self):
        saved, _ = self.booked(deliver=False)  # the in-request send never ran
        rows = self.db.query(BookingNotice).filter_by(booking_id=saved.id).all()
        self.assertEqual({r.status for r in rows}, {"PENDING"})
        sends = []
        with whatsapp_on(), \
                patch("app.services.booking_notices._sender", return_value=lambda *a, **k: sends.append(a) or True), \
                patch("app.services.booking_notices._phone", return_value="+910000000000"):
            self.assertEqual(booking_notices.deliver(self.db, booking_id=saved.id), 2)
            self.assertEqual(booking_notices.deliver(self.db, booking_id=saved.id), 0)
        self.assertEqual(len(sends), 2)

    def test_failed_delivery_is_retried_then_left_for_review(self):
        saved, _ = self.booked(deliver=False)
        with patch("app.services.booking_notices._sender", return_value=lambda *a, **k: False), \
                patch("app.services.booking_notices._phone", return_value=None):
            for _ in range(5):
                booking_notices.deliver(self.db, booking_id=saved.id)
        rows = self.db.query(BookingNotice).filter_by(booking_id=saved.id).all()
        self.assertTrue(all(r.status == "FAILED" and r.attempts == booking_notices.MAX_ATTEMPTS for r in rows))

    def test_ambiguous_provider_outcome_is_not_resent(self):
        saved, _ = self.booked(sent=False)  # sender says no without a definitive refusal
        sends = []
        with whatsapp_on(), \
                patch("app.services.booking_notices._sender", return_value=lambda *a, **k: sends.append(a) or True), \
                patch("app.services.booking_notices._phone", return_value="+910000000000"):
            self.assertEqual(booking_notices.deliver(self.db, booking_id=saved.id), 0)
        self.assertEqual(sends, [])
        rows = self.db.query(BookingNotice).filter_by(booking_id=saved.id).all()
        self.assertEqual({(r.status, r.attempts) for r in rows}, {("UNKNOWN", 1)})

    def test_facility_reach_queues_one_durable_vendor_notice(self):
        from app.db.models.vendors import Vendors
        from app.db.session import get_db
        from app.main import app
        from app.services.magic_link_service import create_or_refresh_magic_link

        saved, _ = self.booked()
        saved.status = BookingStatus.ON_TRIP
        saved.trip_started_at = saved.started_at = datetime.now(timezone.utc)
        venue = "Fixture Cafe " + uuid.uuid4().hex[:8]
        vendor = Vendors(name=venue, port_id=saved.port_id, location_name="x", distance_from_port=1, rating=4, lat=0, lng=0,
                         phone="NA, +91 90000 11111", email="v@example.invalid", category="cafe", status="Active")
        self.db.add(vendor)
        self.db.flush()
        link = create_or_refresh_magic_link(self.db, saved, None)
        link.itinerary_stops = [{"id": "s1", "type": "facility", "name": venue}]
        link.otp_verified_at = datetime.now(timezone.utc)
        self.db.flush()
        sends = []
        app.dependency_overrides[get_db] = lambda: self.db
        try:
            with whatsapp_on(), patch("app.services.booking_notices._sender",
                                      return_value=lambda *a, **k: sends.append(a) or True):
                client = TestClient(app)
                gps = {"latitude": 17.69, "longitude": 83.29}
                for _ in range(2):  # a repeated reach adds no second notice
                    reached = client.post(f"/api/v1/bookings/magic/{link.token}/stops/s1/reached", json=gps)
                    self.assertEqual(reached.status_code, 200, reached.text)
        finally:
            app.dependency_overrides.pop(get_db, None)
        rows = self.db.query(BookingNotice).filter_by(booking_id=saved.id, recipient_kind="vendor").all()
        self.assertEqual([(r.recipient_id, r.template, r.status) for r in rows], [(vendor.id, "facility_reached", "SENT")])
        self.assertEqual(sends, [("+91 90000 11111", saved.booking_id, saved.num_passengers, venue)])

    def test_first_port_return_sets_final_fare_once_through_magic_link_routes(self):
        from app.db.session import get_db
        from app.main import app
        from app.services.magic_link_service import create_or_refresh_magic_link

        saved, _ = self.booked()
        saved.status = BookingStatus.ON_TRIP
        saved.arrived_at = saved.trip_started_at = saved.started_at = datetime.now(timezone.utc) - timedelta(minutes=421)
        self.db.flush()
        link = create_or_refresh_magic_link(self.db, saved, None)
        link.otp_verified_at = datetime.now(timezone.utc)
        self.db.flush()
        app.dependency_overrides[get_db] = lambda: self.db
        try:
            client = TestClient(app)
            before = client.get(f"/api/v1/bookings/magic/{link.token}").json()["fare"]
            self.assertEqual((before["estimated_price"], before["final_fare"]), (2000.0, None))
            gps = {"latitude": 17.69, "longitude": 83.29}
            reached = client.post(f"/api/v1/bookings/magic/{link.token}/stops/trip_end/reached", json=gps)
            self.assertEqual(reached.status_code, 200, reached.text)
            self.assertEqual(reached.json()["fare"]["final_fare"], 2300.0)
            done = client.post(f"/api/v1/bookings/magic/{link.token}/complete-ride", json=gps)
            self.assertEqual(done.status_code, 200, done.text)
            self.assertEqual(done.json()["fare"]["final_fare"], 2300.0)  # completion adds no time
            again = client.post(f"/api/v1/bookings/magic/{link.token}/stops/trip_end/reached", json=gps)
            self.assertEqual(again.status_code, 409)  # completed trip: no second return
            self.assertEqual(client.get(f"/api/v1/bookings/magic/{link.token}").json()["fare"]["final_fare"], 2300.0)
        finally:
            app.dependency_overrides.pop(get_db, None)
        self.db.refresh(saved)
        self.assertEqual((saved.status, saved.final_fare, float(saved.estimated_price)),
                         (BookingStatus.COMPLETED, Decimal("2300.00"), 2000.0))
        from app.services.booking_service import serialize_booking
        self.assertEqual(serialize_booking(saved)["final_fare"], 2300.0)


@unittest.skipUnless(PG, "PostgreSQL fixture database required")
class CancellationRaces(unittest.TestCase):
    def setUp(self):
        tag = uuid.uuid4().hex[:8]
        with SessionLocal() as db:
            port = Port(name=f"Race port {tag}", code=f"race_{tag}")
            crew_user = User(email=f"race-crew-{tag}@example.test", hashed_password="x", role="crew")
            agg_user = User(email=f"race-agg-{tag}@example.test", hashed_password="x", role="aggregator")
            db.add_all([port, crew_user, agg_user]); db.flush()
            crew = CrewProfile(user_id=crew_user.id, full_name="Race crew", rank="Officer", nationality="IN", ride_otp="4821")
            agg = AggregatorProfile(user_id=agg_user.id, company_name=f"Race {tag}", provider_type="aggregator",
                                    operating_port_id=port.id, status="Active")
            db.add_all([crew, agg]); db.flush()
            driver = Driver(aggregator_id=agg.id, name="Race driver", phone="+91000", hpid=f"D-{tag}",
                            vehicle_number=f"RC-{tag}", vehicle_type="ac", status="Available")
            db.add(driver); db.flush()
            booking = CabBooking(booking_id=f"CAB-R{tag}", crew_id=crew.id, pickup_address="Gate", pickup_lat=0,
                                 pickup_lng=0, drop_address="City", drop_lat=0, drop_lng=0, vehicle_type=VehicleType.AC,
                                 vehicle_name="Cab AC", estimated_price=250, distance_km=5, port=port.name,
                                 ride_type=RideType.GUARANTEED_COORDINATED_RIDE, otp="9911",
                                 provider_id=agg.id, aggregator_id=agg.id, status=BookingStatus.PROVIDER_ACCEPTED)
            db.add(booking); db.commit()
            self.ids = SimpleNamespace(port=port.id, crew_user=crew_user.id, agg_user=agg_user.id, crew=crew.id,
                                       agg=agg.id, driver=driver.id, booking=booking.id, code=booking.booking_id)

    def tearDown(self):
        i = self.ids
        with SessionLocal() as db:
            booking = db.get(CabBooking, i.booking)
            if booking:
                db.delete(booking); db.flush()
            for model, key in ((Driver, i.driver), (AggregatorProfile, i.agg), (CrewProfile, i.crew),
                               (User, i.agg_user), (User, i.crew_user), (Port, i.port)):
                row = db.get(model, key)
                if row:
                    db.delete(row); db.flush()
            db.commit()

    def _in_thread(self, fn):
        result = {}

        def run():
            with SessionLocal() as db:
                try:
                    result["value"] = fn(db)
                except HTTPException as exc:
                    result["error"] = exc
        thread = threading.Thread(target=run)
        thread.start()
        time.sleep(0.5)
        self.assertTrue(thread.is_alive(), "second writer should wait for the row lock")
        return thread, result

    def _status(self):
        with SessionLocal() as db:
            return db.get(CabBooking, self.ids.booking).status

    def _set(self, db, **values):
        from app.services.booking_service import _lock_booking
        booking = _lock_booking(db, SimpleNamespace(id=self.ids.booking))
        for key, value in values.items():
            setattr(booking, key, value)
        return booking

    def test_cancel_waits_for_a_driver_start_and_then_refuses(self):
        from app.api.v1.routes_crew import cancel_booking
        with SessionLocal() as holder:
            self._set(holder, status=BookingStatus.DRIVER_ACCEPTED, driver_id=self.ids.driver,
                      assigned_driver_id=self.ids.driver)
            thread, result = self._in_thread(lambda db: cancel_booking(
                self.ids.code, db=db, current_user=SimpleNamespace(id=self.ids.crew_user, role="crew")))
            booking = holder.get(CabBooking, self.ids.booking)
            booking.status = BookingStatus.ON_TRIP
            booking.trip_started_at = datetime.utcnow()
            holder.commit()
        thread.join(10)
        self.assertEqual(result["error"].status_code, 400)
        self.assertEqual(self._status(), BookingStatus.ON_TRIP)

    def test_driver_assignment_waits_for_cancel_and_does_not_reopen_it(self):
        from app.services.booking_service import assign_driver_to_booking
        with SessionLocal() as holder:
            self._set(holder)

            def assign(db):
                user = db.get(User, self.ids.agg_user)
                user.aggregator_profile = db.get(AggregatorProfile, self.ids.agg)
                return assign_driver_to_booking(db, db.get(CabBooking, self.ids.booking), user, self.ids.driver)
            thread, result = self._in_thread(assign)
            holder.get(CabBooking, self.ids.booking).status = BookingStatus.CANCELLED
            holder.commit()
        thread.join(10)
        self.assertEqual(result["error"].status_code, 400)
        self.assertEqual(self._status(), BookingStatus.CANCELLED)

    def test_driver_accept_waits_for_cancel_and_does_not_reopen_it(self):
        from app.services.booking_service import driver_accept_booking
        with SessionLocal() as holder:
            self._set(holder, status=BookingStatus.DRIVER_ASSIGNED, driver_id=self.ids.driver,
                      assigned_driver_id=self.ids.driver)
            holder.commit()
            self._set(holder)
            thread, result = self._in_thread(lambda db: driver_accept_booking(
                db, db.get(CabBooking, self.ids.booking), db.get(Driver, self.ids.driver)))
            holder.get(CabBooking, self.ids.booking).status = BookingStatus.CANCELLED
            holder.commit()
        thread.join(10)
        self.assertEqual(result["error"].status_code, 400)
        self.assertEqual(self._status(), BookingStatus.CANCELLED)
