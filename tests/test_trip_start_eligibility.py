"""F09-05/F09-12/F09-11: a suspended provider cannot begin new work on any start
path (driver app, cab magic link, agency transfer link), while an already
started trip may still complete. The magic link and the app share one start
write and one per-trip OTP attempt budget. Postgres; always rolled back."""
import asyncio
import hashlib
import secrets
import unittest
import uuid
from datetime import datetime, timedelta, timezone

import app.db.base  # noqa: F401
from fastapi import HTTPException, Response
from sqlalchemy.orm import Session

from app.api.v1 import routes_agency_transfers as transfers
from app.api.v1.routes_bookings import VerifyMagicOtpIn, verify_magic_link_otp
from app.api.v1.routes_drivers import StartRideIn, start_ride
from app.db.models.agency_transfer import AgencyTransfer, AgencyTransferEvent
from app.db.models.agent_profile import AgentProfile
from app.db.models.aggregator_profile import AggregatorProfile
from app.db.models.booking_timeline import BookingTimeline
from app.db.models.cab_booking import BookingStatus, CabBooking, VehicleType
from app.db.models.crew_profile import CrewProfile
from app.db.models.driver import Driver
from app.db.models.driver_magic_link import DriverMagicLink
from app.db.models.port import Port
from app.db.models.user import User
from app.db.models.vessel_call import VesselCall
from app.db.session import engine


def _u(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


@unittest.skipUnless(engine.dialect.name == "postgresql", "needs the Postgres schema")
class TripStartEligibilityTests(unittest.TestCase):
    def setUp(self):
        self.connection = engine.connect()
        self.trans = self.connection.begin()
        self.db = Session(bind=self.connection, join_transaction_mode="create_savepoint")
        db = self.db
        port = Port(name=_u("Port"), code=_u("p"))
        users = [User(email=_u(r) + "@example.com", hashed_password="x", role=r) for r in ("crew", "aggregator", "agent")]
        db.add_all([port, *users])
        db.flush()
        self.crew = CrewProfile(user_id=users[0].id, full_name="Crew", rank="able_seaman", nationality="IN",
                                hpid=_u("HP"), ride_otp="4821")
        self.provider = AggregatorProfile(user_id=users[1].id, company_name=_u("Cabs"), operating_port_id=port.id, status="Active")
        self.agency = AgentProfile(user_id=users[2].id, agency_name="Agency", location="Port")
        db.add_all([self.crew, self.provider, self.agency])
        db.flush()
        self.driver = Driver(aggregator_id=self.provider.id, name="D", phone=_u("+91")[:20], hpid=_u("DRV"),
                             vehicle_number=_u("V")[:64], is_temp_password=0)
        db.add(self.driver)
        db.flush()
        self.agent_user = users[2]
        self.port = port

    def tearDown(self):
        self.db.close()
        self.trans.rollback()
        self.connection.close()

    def booking(self, status=BookingStatus.DRIVER_ASSIGNED):
        b = CabBooking(booking_id=_u("CAB"), crew_id=self.crew.id, driver_id=self.driver.id,
                       pickup_address="Gate", pickup_lat=0, pickup_lng=0, drop_address="City", drop_lat=0, drop_lng=0,
                       vehicle_type=VehicleType.AC, vehicle_name="Sedan", estimated_price=100, distance_km=5,
                       status=status)
        self.db.add(b)
        self.db.flush()
        return b

    def magic_link(self, booking):
        link = DriverMagicLink(booking_id=booking.id, token=secrets.token_urlsafe(32), itinerary_stops=[])
        self.db.add(link)
        self.db.flush()
        return link

    def suspend(self):
        self.provider.status = "Inactive"
        self.db.flush()

    def events(self, booking):
        return self.db.query(BookingTimeline).filter_by(booking_id=booking.id).count()

    def test_driver_app_start_refused_for_suspended_provider_without_spending_an_attempt(self):
        b = self.booking()
        self.suspend()
        with self.assertRaises(HTTPException) as error:
            asyncio.run(start_ride(ride_id=b.id, body=StartRideIn(otp="4821"), db=self.db, current_driver=self.driver))
        self.assertEqual(error.exception.status_code, 403)
        self.db.refresh(b)
        self.assertEqual((b.status, b.otp_failed_attempts or 0, self.events(b)), (BookingStatus.DRIVER_ASSIGNED, 0, 0))

    def test_magic_link_start_refused_for_suspended_provider(self):
        b = self.booking()
        link = self.magic_link(b)
        self.suspend()
        with self.assertRaises(HTTPException) as error:
            verify_magic_link_otp(token=link.token, body=VerifyMagicOtpIn(otp="4821"), db=self.db)
        self.assertEqual(error.exception.status_code, 403)
        self.db.refresh(b)
        self.db.refresh(link)
        self.assertEqual((b.status, link.otp_verified_at, self.events(b)), (BookingStatus.DRIVER_ASSIGNED, None, 0))

    def test_magic_link_start_writes_the_same_start_as_the_app(self):
        b = self.booking()
        link = self.magic_link(b)
        self.assertEqual(verify_magic_link_otp(token=link.token, body=VerifyMagicOtpIn(otp="4821"), db=self.db), {"verified": True})
        self.db.refresh(b)
        self.db.refresh(self.driver)
        self.assertEqual(b.status, BookingStatus.ON_TRIP)
        self.assertIsNotNone(b.started_at)
        self.assertEqual(self.driver.status, "Busy")
        self.assertEqual(self.events(b), 1)

    def test_magic_link_and_app_share_one_attempt_budget(self):
        b = self.booking()
        link = self.magic_link(b)
        for _ in range(4):
            b.otp_last_attempt_at = None
            link.otp_last_attempt_at = None
            self.db.flush()
            with self.assertRaises(HTTPException):
                verify_magic_link_otp(token=link.token, body=VerifyMagicOtpIn(otp="0000"), db=self.db)
        b.otp_last_attempt_at = None
        self.db.flush()
        with self.assertRaises(HTTPException) as error:  # fifth wrong guess, on the other entry point
            asyncio.run(start_ride(ride_id=b.id, body=StartRideIn(otp="0000"), db=self.db, current_driver=self.driver))
        self.assertEqual(error.exception.status_code, 429)

    def transfer(self, status):
        call = VesselCall(agency_id=self.agency.id, port_id=self.port.id, vessel_name="MV Test")
        self.db.add(call)
        self.db.flush()
        token = secrets.token_urlsafe(32)
        t = AgencyTransfer(agency_id=self.agency.id, vessel_call_id=call.id, provider_id=self.provider.id,
                           assignment_ids=[], movement_type="SIGN_ON", pickup="Airport", destination="Port",
                           travel_at=datetime.now(timezone.utc), status=status, driver_id=self.driver.id,
                           driver_token_hash=hashlib.sha256(token.encode()).hexdigest(),
                           driver_link_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
                           created_by_user_id=self.agent_user.id)
        self.db.add(t)
        self.db.flush()
        self.assertEqual(transfers.digest(token), t.driver_token_hash)
        return t, token

    def act(self, token, action):
        return transfers.public_action(body=transfers.DriverAction(action=action), response=Response(), token=token, db=self.db)

    def test_transfer_link_cannot_start_after_suspension_but_a_started_trip_completes(self):
        assigned, assigned_token = self.transfer("DRIVER_ASSIGNED")
        started, started_token = self.transfer("ON_TRIP")
        self.suspend()
        with self.assertRaises(HTTPException) as error:
            self.act(assigned_token, "start")
        self.assertEqual(error.exception.status_code, 403)
        self.db.refresh(assigned)
        self.assertEqual((assigned.status, assigned.started_at), ("DRIVER_ASSIGNED", None))
        self.assertEqual(self.db.query(AgencyTransferEvent).filter_by(transfer_id=assigned.id).count(), 0)

        self.assertEqual(self.act(started_token, "complete")["status"], "COMPLETED")
        self.assertEqual(self.db.query(AgencyTransferEvent).filter_by(transfer_id=started.id).count(), 1)
        with self.assertRaises(HTTPException) as error:
            self.act("x" * 43, "start")
        self.assertEqual(error.exception.status_code, 404)
