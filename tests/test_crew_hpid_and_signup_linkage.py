"""F05-07 (M05-08) and F05-09 (M05-10, reusing M04-18) through the mounted routes.

F05-07: signup, profile edit, manifest sync and pass generation issue no legacy
HPID; GET /crew/profile shows only the caller's own assignment public_ref and
null ("HPID Pending") before one exists; an existing legacy alias stays stored
but private; a foreign assignment selection is refused without leaking a ref.

F05-09: a post-commit linkage fault leaves the account committed with a durable
FAILED linkage state (in the 201 body and the profile), links nothing, and the
bound POST /crew/linkage/retry attaches the exact assignment once, keeping its
public_ref.

PostgreSQL via DATABASE_URL; every test rolls back its outer transaction.
"""

import unittest
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import app.db.base  # noqa: F401 - register all models
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api.v1 import registration, routes_agents, routes_crew
from app.api.v1.routes_auth import get_current_user
from app.db.models.agent_profile import AgentProfile
from app.db.models.crew_assignment import CrewAssignment
from app.db.models.crew_profile import CrewProfile
from app.db.models.email_verification import EmailVerification
from app.db.models.shore_pass import ShorePass
from app.db.models.user import User
from app.db.models.vessel import Vessel
from app.db.models.vessel_crew import VesselCrew
from app.db.session import engine, get_db


def _uniq(prefix):
    return f"{prefix}{uuid.uuid4().hex[:8].upper()}"


class _Base(unittest.TestCase):
    def setUp(self):
        self.connection = engine.connect()
        self.transaction = self.connection.begin()
        self.db = Session(bind=self.connection, join_transaction_mode="create_savepoint")
        agent = User(email=f"{_uniq('agent')}@example.com", hashed_password="x", role="agent")
        self.db.add(agent)
        self.db.flush()
        from tests.context_fixtures import registered_port
        self.port = registered_port(self.db, name="Visakhapatnam")
        self.db.add(AgentProfile(user_id=agent.id, agency_name="Alpha Shipping",
                                 location="Visakhapatnam", assigned_port=self.port.code))
        now = datetime.now(timezone.utc)
        self.vessel = Vessel(agent_id=agent.id, name=_uniq("MV F05 "), imo_number=_uniq("IMO"),
                             vessel_type="Bulk Carrier", agency_name="Alpha Shipping",
                             eta=now - timedelta(hours=1), etd=now + timedelta(days=2), status="Active")
        self.db.add(self.vessel)
        self.db.flush()
        self.agent = agent
        self.user = None

        api = FastAPI()
        api.include_router(registration.router, prefix="/api/v1/registration")
        api.include_router(routes_crew.router, prefix="/api/v1/crew")
        api.dependency_overrides[get_db] = lambda: self.db
        api.dependency_overrides[get_current_user] = lambda: self.user
        self.client = TestClient(api)
        self.patches = [
            patch("app.api.v1.registration.verify_password", side_effect=lambda v, h: v == h),
            patch("app.api.v1.registration.get_password_hash", side_effect=lambda v: v),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.db.close()
        self.transaction.rollback()
        self.connection.close()

    def _manifest_row(self, passport, nationality="Indian"):
        row = VesselCrew(vessel_id=self.vessel.id, name="QA Crew", rank="oiler",
                         nationality=nationality, passport_number=passport,
                         hp_id=f"HP-{passport}-IN-VIS", status="Pending")
        self.db.add(row)
        self.db.flush()
        return row

    def _register(self, passport, nationality="IN", rank="able_seaman"):
        email = f"{_uniq('p')}@example.com".lower()
        self.db.add(EmailVerification(email=email, code_hash="123456",
                                      expires_at=datetime.utcnow() + timedelta(minutes=10)))
        self.db.flush()
        response = self.client.post("/api/v1/registration/crew", json={
            "email": email, "password": "QA-only-2027!", "otp": "123456",
            "mobile_number": f"+91{uuid.uuid4().int % 10**10:010d}",
            "full_name": "QA Crew", **({"rank": rank} if rank else {}),
            "nationality": nationality, "passport_number": passport,
        })
        self.assertEqual(response.status_code, 201, response.text)
        user = self.db.query(User).filter(User.email == email).one()
        profile = self.db.query(CrewProfile).filter(CrewProfile.user_id == user.id).one()
        return response.json(), user, profile


class F0507OpaqueHpidTests(_Base):
    def test_signup_without_assignment_has_no_alias_and_shows_pending(self):
        body, user, profile = self._register(_uniq("Q"))
        self.assertIsNone(profile.hpid)
        self.assertEqual(body["linkage_status"], "LINKED")
        self.user = user
        out = self.client.get("/api/v1/crew/profile").json()
        self.assertIsNone(out["hpid"])

        # Profile edit does not mint one either.
        self.assertEqual(self.client.patch("/api/v1/crew/profile", json={"rank": "oiler"}).status_code, 200)
        self.db.refresh(profile)
        self.assertIsNone(profile.hpid)

    def test_signup_without_a_rank_still_links_to_the_vessel_and_takes_one_later(self):
        passport = _uniq("R")
        row = self._manifest_row(passport)
        body, user, profile = self._register(passport, rank=None)
        self.assertEqual((body["linkage_status"], profile.rank), ("LINKED", "other"))
        assignment = self.db.query(CrewAssignment).filter(CrewAssignment.vessel_crew_id == row.id).one()
        self.assertEqual(assignment.crew_profile_id, profile.id)
        listed = assignment.rank
        self.user = user
        for sent, stored in (("chief_officer", "chief_officer"), ("", "chief_officer")):
            self.assertEqual(self.client.patch("/api/v1/crew/profile", json={"rank": sent}).status_code, 200)
            self.db.refresh(profile)
            self.assertEqual(profile.rank, stored)
        self.db.refresh(assignment)
        self.assertEqual(assignment.rank, listed)  # the agent's crew list is not the crew member's to change
        assignment.source = "SELF_SELECTED_UNMANAGED"
        self.db.flush()
        self.client.patch("/api/v1/crew/profile", json={"rank": "oiler"})
        self.db.refresh(assignment)
        self.assertEqual(assignment.rank, "oiler")

    def test_signup_on_manifest_shows_only_the_assignment_ref(self):
        passport = _uniq("M")
        row = self._manifest_row(passport)
        _, user, profile = self._register(passport)
        assignment = self.db.query(CrewAssignment).filter(CrewAssignment.vessel_crew_id == row.id).one()
        self.assertEqual(assignment.crew_profile_id, profile.id)
        self.db.refresh(row)
        self.assertEqual(row.hp_id, f"HP-{passport}-IN-VIS")  # manifest alias untouched
        self.assertIsNone(profile.hpid)

        self.user = user
        out = self.client.get("/api/v1/crew/profile").json()
        self.assertEqual(out["hpid"], assignment.public_ref)
        self.assertNotIn(passport, str(out["hpid"]))

        # Pass generation issues no alias; the pass shows the assignment ref.
        assignment.shore_pass_eligible = True
        self.db.flush()
        response = self.client.post("/api/v1/crew/generate-shorepass", json={})
        self.assertEqual(response.status_code, 200, response.text)
        self.db.refresh(profile)
        self.assertIsNone(profile.hpid)
        self.assertEqual(response.json()["hpid"], assignment.public_ref)
        shore_pass = self.db.query(ShorePass).filter(ShorePass.crew_assignment_id == assignment.id).one()
        self.assertEqual(shore_pass.hpid, assignment.public_ref)

        # Agent scope finds the account through the exact link, not an alias.
        self.assertIn(profile.id, routes_agents._get_agent_crew_profile_ids(self.db, self.agent.id))

    def test_legacy_alias_is_kept_private(self):
        _, user, profile = self._register(_uniq("L"))
        profile.hpid = f"HP-{profile.passport_number}-IN-GEN"
        self.db.flush()
        self.user = user
        self.assertIsNone(self.client.get("/api/v1/crew/profile").json()["hpid"])
        self.db.refresh(profile)
        self.assertEqual(profile.hpid, f"HP-{profile.passport_number}-IN-GEN")

    def test_foreign_assignment_selection_is_refused_without_its_ref(self):
        passport = _uniq("F")
        row = self._manifest_row(passport)
        self._register(passport)
        foreign = self.db.query(CrewAssignment).filter(CrewAssignment.vessel_crew_id == row.id).one()
        _, other, _ = self._register(_uniq("O"))
        self.user = other
        response = self.client.get(f"/api/v1/crew/profile?crew_assignment_id={foreign.id}")
        self.assertEqual(response.status_code, 409, response.text)
        self.assertNotIn(foreign.public_ref, response.text)


class F0509LinkageRecoveryTests(_Base):
    def test_failed_postcommit_link_is_visible_and_retry_links_once(self):
        passport = _uniq("R")
        row = self._manifest_row(passport)
        with patch("app.api.v1.routes_crew.sync_crew_manifest_helper",
                   side_effect=RuntimeError("injected linkage fault")):
            body, user, profile = self._register(passport)

        # Account committed once; failure is durable and reported, nothing linked.
        self.assertEqual(body["linkage_status"], "FAILED")
        self.db.refresh(profile)
        self.assertEqual(profile.linkage_status, "FAILED")
        self.assertEqual(self.db.query(CrewProfile).filter(CrewProfile.passport_number == passport).count(), 1)
        self.assertEqual(self.db.query(CrewAssignment).filter(
            CrewAssignment.crew_profile_id == profile.id).count(), 0)

        self.user = user
        # Survives a reload: the profile reports it.
        self.assertEqual(self.client.get("/api/v1/crew/profile").json()["linkage_status"], "FAILED")

        retry = self.client.post("/api/v1/crew/linkage/retry")
        self.assertEqual(retry.status_code, 200, retry.text)
        self.assertEqual(retry.json()["linkage_status"], "LINKED")
        linked = self.db.query(CrewAssignment).filter(CrewAssignment.crew_profile_id == profile.id).all()
        self.assertEqual([a.vessel_crew_id for a in linked], [row.id])
        ref = linked[0].public_ref

        # Idempotent: a second retry changes nothing.
        again = self.client.post("/api/v1/crew/linkage/retry")
        self.assertEqual(again.json()["linkage_status"], "LINKED")
        linked = self.db.query(CrewAssignment).filter(CrewAssignment.crew_profile_id == profile.id).all()
        self.assertEqual([(a.id, a.public_ref) for a in linked], [(linked[0].id, ref)])

    def test_retry_is_crew_only(self):
        self.user = self.agent
        self.assertEqual(self.client.post("/api/v1/crew/linkage/retry").status_code, 403)


if __name__ == "__main__":
    unittest.main()
