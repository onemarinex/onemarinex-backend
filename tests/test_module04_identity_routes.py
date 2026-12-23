"""Module 04 identity fixes exercised through the mounted HTTP routes.

G01 (M04-08, HP-T11): manual add and bulk confirm after a sign-on adopt that
exact assignment instead of returning 409. G06/HP-05: signup links a manifest
row only on canonical passport+nationality agreement. HP-06: no last-wins
roster key. HP-07/08/16 (HP-T09, HP-T17, HP-T18): an opaque reference returns
its exact assignment and call, agency-scoped, with no legacy hpid. HP-02
(HP-T14): booking tracking serializes the opaque reference. HP-15: the HPID
overwrite scripts refuse to run.

PostgreSQL via DATABASE_URL; every test rolls back its outer transaction.
"""

import subprocess
import sys
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import app.db.base  # noqa: F401 - register all models
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api.v1 import routes_agents, routes_superadmin, routes_vessels
from app.api.v1.routes_auth import get_current_user
from app.db.models.agent_profile import AgentProfile
from app.db.models.cab_booking import BookingStatus, CabBooking, VehicleType
from app.db.models.crew_assignment import CrewAssignment
from app.db.models.crew_profile import CrewProfile
from app.db.models.user import User
from app.db.models.vessel import Vessel
from app.db.models.vessel_call import VesselCall
from app.db.models.vessel_crew import VesselCrew
from app.db.session import engine, get_db
from app.services.assignment_ref import generate_assignment_ref

BACKEND = Path(__file__).resolve().parents[1]


def _uniq(prefix):
    return f"{prefix}{uuid.uuid4().hex[:8].upper()}"


class _RouteBase(unittest.TestCase):
    def setUp(self):
        self.connection = engine.connect()
        self.transaction = self.connection.begin()
        self.db = Session(bind=self.connection, join_transaction_mode="create_savepoint")
        from tests.context_fixtures import registered_port
        self.port = registered_port(self.db, name="Visakhapatnam")
        self.agent, self.agency = self._agent("Alpha Shipping")
        self.vessel = self._vessel(self.agent)
        self.user = self.agent

        api = FastAPI()
        api.include_router(routes_vessels.router, prefix="/api/v1/vessels")
        api.include_router(routes_agents.router, prefix="/api/v1/agents")
        api.include_router(routes_superadmin.router, prefix="/api/v1/superadmin")
        api.dependency_overrides[get_db] = lambda: self.db
        api.dependency_overrides[get_current_user] = lambda: self.user
        self.client = TestClient(api)

    def tearDown(self):
        self.db.close()
        self.transaction.rollback()
        self.connection.close()

    def _agent(self, agency_name):
        user = User(email=f"{_uniq('agent')}@example.com", hashed_password="x", role="agent")
        self.db.add(user)
        self.db.flush()
        profile = AgentProfile(user_id=user.id, agency_name=agency_name,
                               location="Visakhapatnam", assigned_port=self.port.code)
        self.db.add(profile)
        self.db.flush()
        self.db.refresh(user)
        return user, profile

    def _vessel(self, agent):
        now = datetime.now(timezone.utc)
        vessel = Vessel(agent_id=agent.id, name=_uniq("MV M04 "), imo_number=_uniq("IMO"),
                        vessel_type="Bulk Carrier", agency_name="Alpha Shipping",
                        eta=now - timedelta(hours=1), etd=now + timedelta(days=2), status="Active")
        self.db.add(vessel)
        self.db.flush()
        return vessel

    def _crew_profile(self, passport, nationality="IN"):
        user = User(email=f"{_uniq('crew')}@example.com", hashed_password="x", role="crew")
        self.db.add(user)
        self.db.flush()
        profile = CrewProfile(user_id=user.id, full_name="Joining Crew", rank="oiler",
                              nationality=nationality, passport_number=passport,
                              hpid=f"HP-{passport}-{nationality or 'XX'}-{_uniq('V')}")
        self.db.add(profile)
        self.db.flush()
        return profile

    def _sign_on(self, passport, nationality="Indian"):
        from app.services.historical_context import active_vessel_call
        active_vessel_call(self.db, self.vessel)
        response = self.client.post("/api/v1/agents/crew/sign-on", json={
            "vessel_id": self.vessel.id, "crew_name": "Joining Crew",
            "passport_number": passport, "nationality": nationality, "rank": "oiler",
            "confirmed": True,
        })
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def _open_assignments(self, passport):
        return self.db.query(CrewAssignment).filter(
            CrewAssignment.passport_number == passport,
            CrewAssignment.ended_at.is_(None),
        ).all()


class G01ManifestAfterSignOnTests(_RouteBase):
    def test_manual_add_after_sign_on_adopts_the_same_assignment(self):
        passport = _uniq("G")
        signed_on = self._sign_on(passport)

        response = self.client.post(f"/api/v1/vessels/{self.vessel.id}/crew", json={
            "name": "Joining Crew", "rank": "oiler", "nationality": "IN",
            "passport_number": passport, "shore_pass_eligible": True,
        })

        self.assertEqual(response.status_code, 201, response.text)
        rows = self._open_assignments(passport)
        self.assertEqual([row.id for row in rows], [signed_on["assignment_id"]])
        self.assertEqual(rows[0].public_ref, signed_on["reference"])
        self.assertEqual(rows[0].vessel_crew_id, response.json()["id"])
        self.assertTrue(rows[0].shore_pass_eligible)

        # Retry is idempotent: still one open row and the same reference.
        again = self.client.post(f"/api/v1/vessels/{self.vessel.id}/crew", json={
            "name": "Joining Crew", "rank": "oiler", "nationality": "IN",
            "passport_number": passport,
        })
        self.assertEqual(again.status_code, 201, again.text)
        self.assertEqual([r.public_ref for r in self._open_assignments(passport)],
                         [signed_on["reference"]])

    def test_bulk_confirm_after_sign_on_adopts_the_same_assignment(self):
        passport = _uniq("B")
        signed_on = self._sign_on(passport)

        response = self.client.post(
            f"/api/v1/vessels/{self.vessel.id}/crew/manifest/confirm",
            json={"crew": [{"name": "Joining Crew", "rank": "oiler", "nationality": "Indian",
                            "passport_number": passport, "shore_pass_eligible": True}]},
        )

        self.assertEqual(response.status_code, 200, response.text)
        rows = self._open_assignments(passport)
        self.assertEqual([row.id for row in rows], [signed_on["assignment_id"]])
        self.assertEqual(rows[0].public_ref, signed_on["reference"])
        self.assertIsNotNone(rows[0].vessel_crew_id)

    def test_sign_on_with_a_different_nationality_is_not_adopted(self):
        """Negative control: a foreign composite on the same passport."""
        passport = _uniq("N")
        signed_on = self._sign_on(passport, nationality="Philippines")

        response = self.client.post(f"/api/v1/vessels/{self.vessel.id}/crew", json={
            "name": "Joining Crew", "rank": "oiler", "nationality": "IN",
            "passport_number": passport,
        })

        self.assertEqual(response.status_code, 201, response.text)
        rows = self._open_assignments(passport)
        self.assertEqual(len(rows), 2)
        original = next(row for row in rows if row.id == signed_on["assignment_id"])
        distinct = next(row for row in rows if row.id != signed_on["assignment_id"])
        self.assertIsNone(original.vessel_crew_id)
        self.assertEqual(distinct.vessel_crew_id, response.json()["id"])
        self.assertNotEqual(distinct.public_ref, original.public_ref)
        self.assertEqual({row.nationality for row in rows}, {"IN", "PH"})


class G06SignupLinkTests(_RouteBase):
    def _manifest_row(self, passport, nationality):
        row = VesselCrew(vessel_id=self.vessel.id, name="Someone", rank="oiler",
                         nationality=nationality, passport_number=passport,
                         hp_id=f"HP-{passport}-LEGACY-VIS", status="Pending")
        self.db.add(row)
        self.db.flush()
        return row

    def _signup_sync(self, profile):
        from app.api.v1.routes_crew import sync_crew_manifest_helper
        sync_crew_manifest_helper(profile, self.db)

    def test_row_without_nationality_is_not_linked_by_passport_alone(self):
        passport = _uniq("S")
        row = self._manifest_row(passport, None)
        profile = self._crew_profile(passport)

        self._signup_sync(profile)

        self.db.refresh(row)
        self.assertEqual(row.status, "Pending")
        self.assertFalse(self.db.query(CrewAssignment).filter(
            CrewAssignment.crew_profile_id == profile.id).count())

    def test_row_with_another_nationality_is_not_linked(self):
        passport = _uniq("S")
        row = self._manifest_row(passport, "PH")
        profile = self._crew_profile(passport, "IN")

        self._signup_sync(profile)

        self.db.refresh(row)
        self.assertEqual(row.status, "Pending")

    def test_matching_pair_links_whatever_the_name(self):
        passport = _uniq("S")
        row = self._manifest_row(passport, "Indian")
        profile = self._crew_profile(passport, "IN")

        self._signup_sync(profile)

        self.db.refresh(row)
        self.assertEqual(row.status, "Mapped")
        self.assertEqual(self.db.query(CrewAssignment).filter(
            CrewAssignment.vessel_crew_id == row.id).one().crew_profile_id, profile.id)


class HP06RosterTests(_RouteBase):
    def test_a_shared_identity_key_maps_to_nobody(self):
        from app.services.crew_linkage import vessel_roster

        passport = _uniq("R")
        self.db.add(VesselCrew(vessel_id=self.vessel.id, name="Row", rank="oiler",
                               nationality="IN", passport_number=passport, hp_id=None))
        self._crew_profile(passport, "IN")
        self._crew_profile(passport, "IN")

        roster = vessel_roster(self.db, self.vessel)

        self.assertEqual([m.profile_id for m in roster.members], [None])


class HP07ExactReferenceTests(_RouteBase):
    def setUp(self):
        super().setUp()
        start = datetime.now(timezone.utc) - timedelta(days=30)
        self.old_call = VesselCall(vessel_id=self.vessel.id, agency_id=self.agency.id,
                                   vessel_name=self.vessel.name, port_name="Old Port",
                                   port_id=self.port.id, port_timezone="Asia/Kolkata",
                                   started_at=start, ended_at=start + timedelta(days=2),
                                   status="ARCHIVED")
        self.new_call = VesselCall(vessel_id=self.vessel.id, agency_id=self.agency.id,
                                   vessel_name=self.vessel.name, port_name="New Port",
                                   port_id=self.port.id, port_timezone="Asia/Kolkata")
        self.db.add_all([self.old_call, self.new_call])
        self.db.flush()
        self.old = self._assignment(self.old_call, ended=True)
        self.new = self._assignment(self.new_call)

    def _assignment(self, call, ended=False):
        row = CrewAssignment(vessel_call_id=call.id, crew_name="Hist Crew", rank=None,
                             hpid="HP-P7654321-IN-VIS", public_ref=generate_assignment_ref(),
                             passport_number="P7654321", nationality="IN",
                             ended_at=datetime.now(timezone.utc) if ended else None)
        self.db.add(row)
        self.db.flush()
        return row

    def test_each_reference_returns_its_own_call_and_no_legacy_hpid(self):
        for assignment, port in ((self.old, "Old Port"), (self.new, "New Port")):
            response = self.client.get(
                f"/api/v1/agents/crew/{assignment.public_ref}",
                params={"vessel_id": self.vessel.id},
            )
            self.assertEqual(response.status_code, 200, response.text)
            body = response.json()
            self.assertEqual(body["reference"], assignment.public_ref)
            self.assertEqual(body["current_port"], port)
            self.assertIsNone(body["hpid"])
            self.assertNotIn("P7654321", response.text)

    def test_another_agency_and_a_wrong_vessel_get_404(self):
        rival, _ = self._agent("Rival Shipping")
        self.user = rival
        self.assertEqual(
            self.client.get(f"/api/v1/agents/crew/{self.old.public_ref}").status_code, 404)
        self.user = self.agent
        self.assertEqual(self.client.get(
            f"/api/v1/agents/crew/{self.old.public_ref}",
            params={"vessel_id": self.vessel.id + 999999},
        ).status_code, 404)

    def test_an_unstamped_call_is_not_disclosed(self):
        self.old_call.agency_id = None
        self.db.flush()
        self.assertEqual(
            self.client.get(f"/api/v1/agents/crew/{self.old.public_ref}").status_code, 404)


class HP02TrackingTests(_RouteBase):
    def test_tracking_serializes_the_opaque_reference_not_the_profile_alias(self):
        passport = _uniq("T")
        profile = self._crew_profile(passport)
        call = VesselCall(vessel_id=self.vessel.id, agency_id=self.agency.id,
                          vessel_name=self.vessel.name)
        self.db.add(call)
        self.db.flush()
        assignment = CrewAssignment(vessel_call_id=call.id, crew_profile_id=profile.id,
                                    crew_name="Joining Crew", public_ref=generate_assignment_ref(),
                                    hpid=profile.hpid, passport_number=passport)
        self.db.add(assignment)
        self.db.flush()
        self.db.add(CabBooking(booking_id=_uniq("BK"), crew_id=profile.id,
                               crew_assignment_id=assignment.id, status=BookingStatus.PENDING,
                               pickup_address="Port", pickup_lat=0, pickup_lng=0,
                               drop_address="City", drop_lat=0, drop_lng=0,
                               vehicle_type=VehicleType.AC, vehicle_name="Cab",
                               estimated_price=100, distance_km=1))
        self.db.flush()
        admin = User(email=f"{_uniq('sa')}@example.com", hashed_password="x", role="superadmin")
        self.db.add(admin)
        self.db.flush()
        self.user = admin

        response = self.client.get("/api/v1/superadmin/tracking/cab-bookings")

        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn(assignment.public_ref, response.text)
        self.assertNotIn(profile.hpid, response.text)


class HP15ScriptTests(unittest.TestCase):
    def test_overwrite_scripts_refuse_before_touching_a_database(self):
        for name in ("populate_hpids.py", "repopulate_passport_hpids.py"):
            result = subprocess.run(
                [sys.executable, str(BACKEND / "scripts" / name)],
                capture_output=True, text=True, env={"DATABASE_URL": "postgresql://invalid/none"},
            )
            self.assertEqual(result.returncode, 2, name)
            self.assertIn("Refusing to run", result.stderr)

    def test_port_wipe_script_is_retired(self):
        result = subprocess.run(
            [sys.executable, str(BACKEND / "scripts" / "update_ports.py")],
            capture_output=True, text=True, env={"DATABASE_URL": "postgresql://invalid/none"},
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("retired", result.stderr)


if __name__ == "__main__":
    unittest.main()
