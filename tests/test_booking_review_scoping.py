"""Completed trip reviews belong to the owner and are immutable per target."""

import unittest
import uuid
from types import SimpleNamespace

import app.db.base  # noqa: F401 — registers every model on Base
from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.api.v1.routes_crew import get_booking_reviews, submit_booking_review
from app.db.models.aggregator_profile import AggregatorProfile
from app.db.models.agent_profile import AgentProfile
from app.db.models.driver_magic_link import DriverMagicLink, DriverMagicLinkReachEvent
from app.db.models.driver import Driver
from app.db.models.booking_invitation import BookingInvitation
from app.db.models.booking_review import BookingReview
from app.db.models.cab_booking import BookingStatus, CabBooking, VehicleType
from app.db.models.crew_profile import CrewProfile
from app.db.models.user import User
from app.db.session import engine
from app.services.driver_reviews import with_review_counts
from app.db.models.vessel import Vessel
from tests.context_fixtures import immutable_call


def _uniq(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


class BookingReviewScopingTests(unittest.TestCase):
    def setUp(self):
        self.connection = engine.connect()
        self.trans = self.connection.begin()
        self.db = Session(bind=self.connection)

        from app.db.models.port import Port
        port = Port(name=_uniq("Review Port"), code=_uniq("review_port"), is_active=True)
        self.db.add(port)
        self.db.flush()
        self.port_id = port.id

        self.owner, self.owner_profile = self.make_crew()
        self.guest, self.guest_profile = self.make_crew()
        self.stranger, self.stranger_profile = self.make_crew()

        self.booking = CabBooking(
            booking_id=_uniq("CAB"), crew_id=self.owner_profile.id,
            pickup_address="Gate", pickup_lat=0, pickup_lng=0,
            drop_address="City", drop_lat=0, drop_lng=0,
            vehicle_type=VehicleType.AC, vehicle_name="Sedan", estimated_price=100,
            distance_km=5, status=BookingStatus.COMPLETED,
        )
        self.db.add(self.booking)
        self.db.flush()

        self.link = DriverMagicLink(booking_id=self.booking.id, token=_uniq("link"), itinerary_stops=[
            {"id": "stop-2", "type": "facility", "name": "Recorded cafe"},
            {"id": "stop-3", "type": "facility", "name": "Unreached"},
            {"id": "trip_end", "type": "trip_end", "name": "Port"},
        ])
        self.db.add(self.link)
        self.db.flush()
        for stop in ["stop-2", "trip_end"]:
            self.db.add(DriverMagicLinkReachEvent(magic_link_id=self.link.id, stop_id=stop,
                        stop_name=stop, latitude=1, longitude=1))

        self.db.add(BookingInvitation(
            booking_id=self.booking.id,
            invited_crew_id=self.guest_profile.id,
            invited_by_id=self.owner_profile.id,
            status="active",
        ))
        self.db.add(BookingReview(
            booking_id=self.booking.id, crew_id=self.owner_profile.id,
            review_type="facility_stop", facility_stop_id="stop-1",
            facility_name="Cafe", rating=5, review_text="Good",
        ))
        self.db.flush()

    def tearDown(self):
        self.db.close()
        self.trans.rollback()
        self.connection.close()

    def make_crew(self):
        user = User(email=_uniq("crew") + "@example.com", hashed_password="x", role="crew")
        self.db.add(user)
        self.db.flush()
        profile = CrewProfile(user_id=user.id, full_name="Crew Member", rank="able_seaman",
                              nationality="IN", hpid=_uniq("HP"))
        self.db.add(profile)
        self.db.flush()
        return SimpleNamespace(id=user.id, role="crew"), profile

    def read(self, actor):
        return get_booking_reviews(
            booking_id=self.booking.booking_id, db=self.db, current_user=actor
        )

    def write(self, actor, stop_id="stop-2"):
        return submit_booking_review(
            booking_id=self.booking.booking_id,
            body=SimpleNamespace(
                review_type="facility_stop", rating=4, review_text="Fine",
                facility_stop_id=stop_id, facility_name="Shop", driver_id=None,
            ),
            db=self.db, current_user=actor,
        )

    # --- reading ---

    def test_the_owner_reads_their_own_reviews(self):
        self.assertEqual(len(self.read(self.owner)), 1)

    def test_invitation_does_not_grant_review_access(self):
        for operation in (self.read, self.write):
            with self.assertRaises(HTTPException) as error:
                operation(self.guest)
            self.assertEqual(error.exception.status_code, 404)

    def test_an_uninvolved_crew_member_is_told_nothing(self):
        with self.assertRaises(HTTPException) as error:
            self.read(self.stranger)
        self.assertEqual(error.exception.status_code, 404)
        # Not 403 — that would confirm the booking exists.
        self.assertEqual(error.exception.detail, "Booking not found")

    def test_a_withdrawn_invitation_stops_working(self):
        invitation = self.db.query(BookingInvitation).filter(
            BookingInvitation.booking_id == self.booking.id
        ).one()
        invitation.status = "cancelled"
        self.db.flush()
        with self.assertRaises(HTTPException) as error:
            self.read(self.guest)
        self.assertEqual(error.exception.status_code, 404)

    def test_an_agent_from_another_agency_is_told_nothing(self):
        user = User(email=_uniq("agent") + "@example.com", hashed_password="x", role="agent")
        self.db.add(user)
        self.db.flush()
        self.db.add(AgentProfile(user_id=user.id, agency_name="Rival", location="Visakhapatnam"))
        self.db.flush()
        with self.assertRaises(HTTPException) as error:
            self.read(SimpleNamespace(id=user.id, role="agent"))
        self.assertEqual(error.exception.status_code, 404)

    def test_the_booking_s_own_agency_cannot_browse_crew_reviews(self):
        user = User(email=_uniq("agent") + "@example.com", hashed_password="x", role="agent")
        self.db.add(user)
        self.db.flush()
        profile = AgentProfile(user_id=user.id, agency_name="Theirs", location="Visakhapatnam")
        self.db.add(profile)
        self.db.flush()
        vessel = Vessel(
            name=_uniq("MV"),
            imo_number=_uniq("IMO"),
            vessel_type="Bulk Carrier",
            agent_id=user.id,
        )
        self.db.add(vessel)
        self.db.flush()
        self.booking.vessel_id = vessel.id
        self.booking.vessel_call_id = immutable_call(self.db, vessel, profile.id).id
        self.booking.agency_id = profile.id
        self.db.flush()
        with self.assertRaises(HTTPException) as error:
            self.read(SimpleNamespace(id=user.id, role="agent"))
        self.assertEqual(error.exception.status_code, 404)

    def test_an_aggregator_that_is_not_the_provider_is_told_nothing(self):
        user = User(email=_uniq("agg") + "@example.com", hashed_password="x", role="aggregator")
        self.db.add(user)
        self.db.flush()
        self.db.add(AggregatorProfile(user_id=user.id, company_name="Other Cabs",
                                          operating_port_id=self.port_id))
        self.db.flush()
        with self.assertRaises(HTTPException) as error:
            self.read(SimpleNamespace(id=user.id, role="aggregator"))
        self.assertEqual(error.exception.status_code, 404)

    def test_superadmin_may_read(self):
        actor = SimpleNamespace(id=self.owner.id, role="superadmin")
        self.assertEqual(len(self.read(actor)), 1)

    # --- writing ---

    def test_the_owner_may_review_their_trip(self):
        result = self.write(self.owner)
        self.assertEqual(result["rating"], 4)
        self.assertEqual(result["facility_name"], "Recorded cafe")
        with self.assertRaises(HTTPException) as error:
            self.write(self.owner)
        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(len(self.read(self.owner)), 2)

    def test_port_gate_and_unreached_facility_are_excluded(self):
        for stop_id in ("trip_end", "stop-3", "missing"):
            with self.assertRaises(HTTPException) as error:
                self.write(self.owner, stop_id)
            self.assertEqual(error.exception.status_code, 400)
        self.assertEqual(len(self.read(self.owner)), 1)

    def test_driver_review_uses_assigned_driver_and_is_immutable(self):
        provider_user = User(email=_uniq("agg") + "@example.com", hashed_password="x", role="aggregator")
        self.db.add(provider_user)
        self.db.flush()
        provider = AggregatorProfile(user_id=provider_user.id, company_name="Review provider", operating_port_id=self.port_id)
        self.db.add(provider)
        self.db.flush()
        driver = Driver(aggregator_id=provider.id, name="Assigned", phone="0000000000", vehicle_number="TEST")
        self.db.add(driver)
        self.db.flush()
        self.booking.assigned_driver_id = driver.id
        self.db.flush()
        body = SimpleNamespace(review_type="driver", driver_id=driver.id + 10, facility_stop_id=None, rating=3, review_text="First")
        def submit():
            return submit_booking_review(self.booking.booking_id, body, self.db, self.owner)
        with self.assertRaises(HTTPException) as error:
            submit()
        self.assertEqual(error.exception.status_code, 400)
        body.driver_id = driver.id
        self.assertEqual(submit()["rating"], 3)
        body.rating = 5
        with self.assertRaises(HTTPException) as error:
            submit()
        self.assertEqual(error.exception.status_code, 409)
        self.db.refresh(driver)
        self.assertEqual(driver.rating, 3)
        unrated = Driver(aggregator_id=provider.id, name="Unrated", phone="0000000001", vehicle_number="TEST2")
        self.db.add(unrated)
        self.db.flush()
        with_review_counts(self.db, [driver, unrated])
        self.assertEqual((driver.review_count, unrated.review_count, unrated.rating), (1, 0, 5.0))

    def test_an_uninvolved_crew_member_cannot_review_someone_else_s_trip(self):
        with self.assertRaises(HTTPException) as error:
            self.write(self.stranger)
        self.assertEqual(error.exception.status_code, 404)
        self.assertEqual(
            self.db.query(BookingReview).filter(
                BookingReview.crew_id == self.stranger_profile.id
            ).count(), 0,
        )


if __name__ == "__main__":
    unittest.main()
