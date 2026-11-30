"""F06-04 / M06-05: two concurrent generate calls on one exact assignment
leave one pending pass; the loser returns the winner's pass.

Real PostgreSQL row locks; skips unless the disposable company_ops_fixture
database is configured (same guard as test_company_operations_http)."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch
import unittest

import test_round3_pass_authority as race
from app.api.v1.routes_crew import GenerateShorePassIn, generate_shorepass
from app.db.models.shore_pass import ShorePass
from app.db.session import SessionLocal
from app.services import shore_leave_eligibility


class GenerateRace(unittest.TestCase):
    setUp = race.PassDecisionRace.setUp
    tearDown = race.PassDecisionRace.tearDown

    def test_concurrent_generate_creates_one_pending_pass(self):
        # Start from no pass on this assignment.
        self.db.delete(self.sp)
        self.profile.hpid = "HP-RACE-1"  # else the first HPID write serializes them earlier
        self.call.port_name = self.call.port_name or "fixture"
        self.call.vessel_name = self.call.vessel_name or "Fixture vessel"
        self.db.commit()
        assignment_id, crew_id = self.assignment.id, self.crew_actor.id  # no shared-session loads in threads
        barrier = Barrier(2)
        original = shore_leave_eligibility.lock_shore_leave_context

        def together(db, assignment_id):
            barrier.wait(10)  # both requests are past every read before the lock
            return original(db, assignment_id)

        def generate():
            with SessionLocal() as db:
                result = generate_shorepass(
                    GenerateShorePassIn(crew_assignment_id=assignment_id),
                    db=db, current_user=SimpleNamespace(id=crew_id, role="crew"))
                return result.id

        with patch.object(shore_leave_eligibility, "lock_shore_leave_context", side_effect=together):
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(generate), pool.submit(generate)]
                ids = [f.result(timeout=30) for f in reversed(futures)]
        self.assertEqual(ids[0], ids[1])
        with SessionLocal() as db:
            self.assertEqual(db.query(ShorePass).filter_by(crew_assignment_id=assignment_id).count(), 1)
