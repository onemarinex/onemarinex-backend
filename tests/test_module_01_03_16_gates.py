"""Modules 01/02/03/16 gates: G03, G04, G07, G10, F16-01, departure
boundaries and concurrent master creation.

PostgreSQL tests run inside a rolled-back transaction, except the concurrency
test, which needs two committed sessions and deletes its own rows afterwards.
"""

import threading
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

import app.db.base  # noqa: F401
from app.db.models.agent_profile import AgentProfile
from app.db.models.cab_booking import CabBooking
from app.db.models.crew_sos import CrewSos
from app.db.models.shipping_company import ShippingCompany, VesselRoleClaim
from app.db.models.user import User
from app.db.models.vessel import Vessel
from app.db.models.vessel_call import VesselCall
from app.db.models.vessel_crew import VesselCrew
from app.db.session import engine
from app.services.vessel_lifecycle import call_is_current, current_call_predicate

NOW = datetime.now(timezone.utc)
POSTGRES = engine.dialect.name == "postgresql"


def _uniq(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def _imo():
    """A fresh valid 7-digit IMO (weighted check digit)."""
    while True:
        body = str(uuid.uuid4().int)[:6]
        if body[0] != "0":
            break
    check = sum(int(d) * w for d, w in zip(body, range(7, 1, -1))) % 10
    return body + str(check)


class SignupIssuesNoAgent(unittest.TestCase):
    """G03/D04: the generic signup is not an Agent issuer."""

    def test_agent_role_signup_is_refused_and_writes_nothing(self):
        from app.api.v1 import routes_auth
        from datetime import datetime, timedelta
        from app.db.models.auth_session import AuthSession
        from app.db.models.email_verification import EmailVerification
        from app.db.session import get_db
        from app.services.auth import get_password_hash

        memory = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        for table in (User.__table__, AgentProfile.__table__, AuthSession.__table__, EmailVerification.__table__):
            table.create(memory)
        with Session(memory) as db:
            for name in ("agent-self", "vendor-self"):
                db.add(EmailVerification(email=f"{name}@example.com", code_hash=get_password_hash("123456"),
                                         expires_at=datetime.utcnow() + timedelta(minutes=10)))
            db.commit()
        api = FastAPI()
        api.include_router(routes_auth.router, prefix="/auth")

        def database():
            with Session(memory) as db:
                yield db

        api.dependency_overrides[get_db] = database
        with TestClient(api) as client:
            refused = client.post("/auth/signup", json={
                "email": "agent-self@example.com", "password": "fixture-password", "role": "agent", "otp": "123456"})
            allowed = client.post("/auth/signup", json={
                "email": "vendor-self@example.com", "password": "fixture-password", "role": "vendor", "otp": "123456"})
        self.assertEqual(refused.status_code, 422)
        self.assertEqual(allowed.status_code, 201)
        with Session(memory) as db:
            self.assertEqual(db.query(User).filter_by(email="agent-self@example.com").count(), 0)
            self.assertEqual(db.query(AuthSession).count(), 1)
        memory.dispose()


@unittest.skipUnless(POSTGRES, "PostgreSQL only")
class _Rolled(unittest.TestCase):
    def setUp(self):
        self.connection = engine.connect()
        self.trans = self.connection.begin()
        self.db = Session(bind=self.connection, join_transaction_mode="create_savepoint")
        from tests.context_fixtures import registered_port
        self.scope_port = registered_port(self.db, name="Test")
        self.admin = self.user("superadmin")
        self.agent = self.user("agent")
        self.other = self.user("agent")
        self.profile = self.agency(self.agent)
        self.other_profile = self.agency(self.other)

    def tearDown(self):
        self.db.close()
        self.trans.rollback()
        self.connection.close()

    def user(self, role):
        u = User(email=_uniq(role) + "@example.com", hashed_password="x", role=role)
        self.db.add(u)
        self.db.flush()
        return u

    def agency(self, user):
        p = AgentProfile(user_id=user.id, agency_name=_uniq("Agency"), location="Port", assigned_port="port_test")
        self.db.add(p)
        self.db.flush()
        return p

    def vessel_with_call(self, *, started=None, etd=None, status="ACTIVE"):
        vessel = Vessel(agent_id=self.agent.id, name=_uniq("MV"), imo_number=_imo(), vessel_type="Bulk",
                        status="Active", agency_name=self.profile.agency_name,
                        eta=NOW - timedelta(days=1), etd=etd or NOW + timedelta(days=2))
        self.db.add(vessel)
        self.db.flush()
        call = VesselCall(vessel_id=vessel.id, agency_id=self.profile.id, vessel_name=vessel.name,
                          agency_name=self.profile.agency_name, port_name=self.scope_port.code, port_id=self.scope_port.id, port_timezone="Asia/Kolkata", status=status,
                          eta=vessel.eta, etd=vessel.etd, started_at=started or NOW - timedelta(days=1))
        self.db.add(call)
        self.db.flush()
        return vessel, call


class SuperAdminEditCannotMoveAnOpenCall(_Rolled):
    """G04/D05: routine edit is not the agency correction."""

    def edit(self, vessel, **changes):
        from app.api.v1.routes_superadmin import SuperAdminVesselCreate, update_vessel_superadmin

        body = SuperAdminVesselCreate(name=vessel.name, imo_number=vessel.imo_number, vessel_type="Bulk",
                                      eta=vessel.eta, etd=vessel.etd, **changes)
        return update_vessel_superadmin(vessel.id, body, db=self.db, current_user=self.admin)

    def test_agency_change_on_an_open_call_is_refused(self):
        vessel, call = self.vessel_with_call()
        for changes in ({"agency_name": self.other_profile.agency_name}, {"agent_id": self.other.id}):
            with self.assertRaises(HTTPException) as refused:
                self.edit(vessel, **changes)
            self.assertEqual(refused.exception.status_code, 409)
            self.db.refresh(call)
            self.assertEqual((call.agency_id, call.agency_name), (self.profile.id, self.profile.agency_name))

    def test_explicit_agent_id_must_be_an_agent(self):
        vessel, _ = self.vessel_with_call()
        with self.assertRaises(HTTPException) as refused:
            self.edit(vessel, agent_id=self.admin.id)
        self.assertEqual(refused.exception.status_code, 404)

    def test_same_agency_edit_still_saves(self):
        vessel, call = self.vessel_with_call()
        self.edit(vessel, agency_name=self.profile.agency_name, berth_assignment="B9")
        self.db.refresh(call)
        self.assertEqual(vessel.berth_assignment, "B9")
        self.assertEqual(call.agency_id, self.profile.id)


class FutureOpenCallBlocksReturnWithoutWrites(_Rolled):
    """G07: an unended future-start call is not current, yet must still block
    a return and leave manifest and master dates untouched."""

    def test_return_against_a_future_unended_call_is_409_and_writes_nothing(self):
        from app.api.v1.routes_vessels import VesselIn, create_vessel

        vessel, call = self.vessel_with_call(started=NOW + timedelta(days=1), etd=NOW + timedelta(days=3))
        self.assertFalse(call_is_current(call))
        self.db.add(VesselCrew(vessel_id=vessel.id, name="Crew", rank="AB"))
        self.db.flush()
        before = (vessel.eta, vessel.etd, vessel.name)
        body = VesselIn(name="Renamed", imo_number=vessel.imo_number, vessel_type="Bulk",
                        eta=NOW + timedelta(days=5), etd=NOW + timedelta(days=6))
        with self.assertRaises(HTTPException) as refused:
            create_vessel(body.model_copy(update={"vessel_classification": "COASTAL"}), self.agent, self.db)
        self.assertEqual(refused.exception.status_code, 409)
        self.db.expire_all()
        self.assertEqual(self.db.query(VesselCrew).filter_by(vessel_id=vessel.id).count(), 1)
        self.assertEqual(self.db.query(VesselCall).filter_by(vessel_id=vessel.id).count(), 1)
        fresh = self.db.get(Vessel, vessel.id)
        self.assertEqual((fresh.eta, fresh.etd, fresh.name), before)


class DepartureBoundaries(_Rolled):
    """Python and SQL currentness agree at each ETD boundary (legacy calls)."""

    def test_python_and_sql_agree(self):
        from app.services.vessel_lifecycle import DEPARTING_WINDOW

        at = NOW.replace(microsecond=0)
        cases = {
            "before departing window": (at + DEPARTING_WINDOW + timedelta(seconds=1), True),
            "departing window starts": (at + DEPARTING_WINDOW, True),
            "one second before ETD": (at + timedelta(seconds=1), True),
            "exactly ETD": (at, False),
            "after ETD": (at - timedelta(seconds=1), False),
        }
        for label, (etd, expected) in cases.items():
            with self.subTest(label):
                _, call = self.vessel_with_call(etd=etd)
                in_sql = self.db.query(VesselCall.id).join(Vessel, Vessel.id == VesselCall.vessel_id).filter(
                    VesselCall.id == call.id, current_call_predicate(at)).first() is not None
                self.assertEqual(call_is_current(call, now=at), expected)
                self.assertEqual(in_sql, expected)

    def test_confirmed_arrival_stays_current_after_etd(self):
        _, call = self.vessel_with_call(etd=NOW - timedelta(hours=1), status="ARRIVED")
        self.assertTrue(call_is_current(call, now=NOW))


class OpenOperationsKeepTheCurrentTile(_Rolled):
    """G10: a call past its estimate stays listed for the company while a ride
    is under way or an SOS is open on it."""

    def setUp(self):
        super().setUp()
        self.company = ShippingCompany(legal_name=_uniq("Co"), normalized_name=_uniq("CO"), status="VERIFIED")
        self.db.add(self.company)
        self.db.flush()

    def listed(self, call):
        from app.api.v1.routes_company_intelligence import calls_query

        return calls_query(self.db, self.company.id, active=True).filter(VesselCall.id == call.id).first() is not None

    def departed_call(self):
        vessel, call = self.vessel_with_call(etd=NOW - timedelta(hours=1), started=NOW - timedelta(days=2))
        self.db.add(VesselRoleClaim(company_id=self.company.id, vessel_id=vessel.id, role="ISM_MANAGER",
                                    effective_start=NOW - timedelta(days=30), status="APPROVED"))
        self.db.flush()
        return vessel, call

    def booking(self, vessel, call, status):
        self.db.add(CabBooking(booking_id=_uniq("G10"), vessel_id=vessel.id, vessel_call_id=call.id,
                               pickup_address="Gate", pickup_lat=0, pickup_lng=0, drop_address="City",
                               drop_lat=0, drop_lng=0, vehicle_type="ac", vehicle_name="Sedan",
                               estimated_price=0, distance_km=1, status=status, num_passengers=1))
        self.db.flush()

    def test_elapsed_call_drops_without_open_operations(self):
        vessel, call = self.departed_call()
        self.booking(vessel, call, "completed")
        self.assertFalse(self.listed(call))

    def test_active_ride_keeps_the_call_listed(self):
        vessel, call = self.departed_call()
        self.booking(vessel, call, "on_trip")
        self.assertTrue(self.listed(call))

    def test_open_sos_keeps_the_call_listed_until_closed(self):
        _, call = self.departed_call()
        sos = CrewSos(vessel_call_id=call.id, status="ACKNOWLEDGED")
        self.db.add(sos)
        self.db.flush()
        self.assertTrue(self.listed(call))
        sos.status = "CLOSED"
        self.db.flush()
        self.assertFalse(self.listed(call))


class BootRefusesMissingClaimGuards(_Rolled):
    """F16-01: the startup readiness check reads catalog semantics."""

    def test_missing_or_disabled_guards_are_not_ready(self):
        from app.db.fleet_schema import CONSTRAINT, fleet_guards_ready

        self.assertTrue(fleet_guards_ready(self.db))
        for ddl in (
            f"ALTER TABLE vessel_role_claims DROP CONSTRAINT {CONSTRAINT}",
            "ALTER TABLE vessel_role_claims DISABLE TRIGGER company_fleet_identity_guard",
            f"ALTER TABLE vessel_role_claims DROP CONSTRAINT {CONSTRAINT}, ADD CONSTRAINT {CONSTRAINT} "
            "EXCLUDE USING gist (vessel_id WITH =, role WITH =, tstzrange(effective_start, effective_end, '[]') WITH &&) "
            "WHERE (status IN ('APPROVED','AUTO_ACCEPTED') AND revoked_at IS NULL)",
        ):
            with self.subTest(ddl[:60]):
                point = self.db.begin_nested()
                self.db.execute(text(ddl))
                self.assertFalse(fleet_guards_ready(self.db))
                point.rollback()
        self.assertTrue(fleet_guards_ready(self.db))

    def test_startup_raises_when_guards_are_not_ready(self):
        import inspect as source
        import app.main as main

        body = source.getsource(main.on_startup)
        self.assertIn("if not fleet_guards_ready(connection):", body)
        self.assertIn("raise RuntimeError", body)


@unittest.skipUnless(POSTGRES, "PostgreSQL only")
class ConcurrentMasterCreation(unittest.TestCase):
    """Two agents submit the same new IMO at once: one master, one call."""

    def test_two_committed_sessions_produce_one_master_and_one_call(self):
        from app.api.v1.routes_vessels import VesselIn, create_vessel

        number = _imo()
        users = []
        with Session(engine) as db:
            from tests.context_fixtures import registered_port
            port = registered_port(db, name=_uniq("Concurrent Port"))
            port_id, port_code = port.id, port.code
            for _ in range(2):
                u = User(email=_uniq("agent") + "@example.com", hashed_password="x", role="agent")
                db.add(u)
                db.flush()
                db.add(AgentProfile(user_id=u.id, agency_name=_uniq("Agency"), location="Port", assigned_port=port_code))
                users.append(u.id)
            db.commit()
        results, barrier = [], threading.Barrier(2)

        def submit(user_id):
            with Session(engine) as db:
                actor = db.get(User, user_id)
                body = VesselIn(name="Concurrent", imo_number=number, vessel_type="Bulk",
                                eta=NOW + timedelta(days=1), etd=NOW + timedelta(days=3))
                barrier.wait()
                try:
                    results.append(create_vessel(body.model_copy(update={"vessel_classification": "COASTAL"}), actor, db).id)
                except HTTPException as exc:
                    results.append(exc.status_code)

        threads = [threading.Thread(target=submit, args=(u,)) for u in users]
        try:
            for t in threads:
                t.start()
            for t in threads:
                t.join(30)
            with Session(engine) as db:
                masters = db.query(Vessel).filter(Vessel.imo_number == number).all()
                self.assertEqual(len(masters), 1)
                self.assertEqual(db.query(VesselCall).filter_by(vessel_id=masters[0].id).count(), 1)
                self.assertEqual(sorted(results, key=str), sorted([masters[0].id, 409], key=str))
        finally:
            with Session(engine) as db:  # test-created rows only
                ids = [v for (v,) in db.query(Vessel.id).filter(Vessel.imo_number == number)]
                if ids:
                    db.query(VesselCall).filter(VesselCall.vessel_id.in_(ids)).delete(synchronize_session=False)
                    db.query(Vessel).filter(Vessel.id.in_(ids)).delete(synchronize_session=False)
                db.query(AgentProfile).filter(AgentProfile.user_id.in_(users)).delete(synchronize_session=False)
                db.query(User).filter(User.id.in_(users)).delete(synchronize_session=False)
                from app.db.models.port import Port
                from app.db.models.port_rule import PortRule
                db.query(PortRule).filter_by(port_name=port_code).delete(synchronize_session=False)
                db.query(Port).filter_by(id=port_id).delete(synchronize_session=False)
                db.commit()
