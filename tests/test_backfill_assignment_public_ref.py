"""The backfill is a deliberate write, so its safety properties are pinned.

Migration u2v3w4x5y6z7 stops at the schema. This script is the half that writes
rows, split out because deploying must not rewrite an existing database. What
matters is that it never overwrites a reference someone may already hold, that
it does nothing at all unless asked, and that it survives two runs racing.

Runs against the configured database inside a transaction that is always rolled
back, so it leaves no rows behind.
"""

import unittest
from unittest import mock

import app.db.base  # noqa: F401 — registers every model on Base
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db.models.crew_assignment import CrewAssignment
from app.db.models.vessel import Vessel
from app.db.models.vessel_call import VesselCall
from app.db.session import engine
from app.services.assignment_ref import looks_like_assignment_ref
from scripts import backfill_assignment_public_ref as backfill


def _uniq(prefix):
    import uuid
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


class BackfillTests(unittest.TestCase):
    def setUp(self):
        self.connection = engine.connect()
        self.transaction = self.connection.begin()
        self.db = Session(bind=self.connection)

        vessel = Vessel(
            name=_uniq("MV"), imo_number=_uniq("IMO"),
            vessel_type="Bulk Carrier", status="Active",
        )
        self.db.add(vessel)
        self.db.flush()
        call = VesselCall(vessel_id=vessel.id, vessel_name=vessel.name)
        self.db.add(call)
        self.db.flush()
        self.call_id = call.id

    def tearDown(self):
        self.db.close()
        self.transaction.rollback()
        self.connection.close()

    def _assignment(self, public_ref=None):
        row = CrewAssignment(
            vessel_call_id=self.call_id, crew_name="Crew", rank="AB",
            public_ref=public_ref,
        )
        self.db.add(row)
        self.db.flush()
        return row

    def _ref_of(self, assignment_id):
        return self.db.execute(text(
            "SELECT public_ref FROM crew_assignments WHERE id = :id"
        ), {"id": assignment_id}).scalar_one()

    # --- the safety property that matters most -------------------------------

    def test_a_row_that_already_has_a_reference_is_never_rewritten(self):
        """Re-issuing would break a link already handed to a driver."""
        existing = "HP-" + "A" * 26
        row = self._assignment(public_ref=existing)

        self.assertFalse(backfill._issue(self.db, row.id))
        self.assertEqual(self._ref_of(row.id), existing)

    def test_a_row_without_one_is_given_a_well_formed_reference(self):
        row = self._assignment()

        self.assertTrue(backfill._issue(self.db, row.id))
        issued = self._ref_of(row.id)
        self.assertTrue(looks_like_assignment_ref(issued))

    def test_nothing_but_public_ref_is_touched(self):
        row = self._assignment()
        before = self.db.execute(text(
            "SELECT crew_name, rank, hpid, vessel_call_id, started_at "
            "FROM crew_assignments WHERE id = :id"
        ), {"id": row.id}).one()

        backfill._issue(self.db, row.id)

        after = self.db.execute(text(
            "SELECT crew_name, rank, hpid, vessel_call_id, started_at "
            "FROM crew_assignments WHERE id = :id"
        ), {"id": row.id}).one()
        self.assertEqual(tuple(before), tuple(after))

    # --- two runs against one database ---------------------------------------

    def test_a_value_taken_between_generating_and_writing_is_retried(self):
        """The unique index is the authority, not the pre-check."""
        taken = "HP-" + "B" * 26
        self._assignment(public_ref=taken)
        row = self._assignment()

        with mock.patch.object(
            backfill, "generate_assignment_ref",
            side_effect=[taken, "HP-" + "C" * 26],
        ):
            self.assertTrue(backfill._issue(self.db, row.id))

        self.assertEqual(self._ref_of(row.id), "HP-" + "C" * 26)

    def test_it_gives_up_rather_than_spinning_on_a_broken_generator(self):
        taken = "HP-" + "D" * 26
        self._assignment(public_ref=taken)
        row = self._assignment()

        with mock.patch.object(
            backfill, "generate_assignment_ref", return_value=taken,
        ):
            with self.assertRaises(RuntimeError):
                backfill._issue(self.db, row.id)

    # --- counting and the default ---------------------------------------------

    def test_counts_report_what_is_missing(self):
        self._assignment()
        self._assignment()
        self._assignment(public_ref="HP-" + "E" * 26)
        self.db.flush()

        total, missing = backfill._counts(self.db)
        self.assertGreaterEqual(total, 3)
        self.assertGreaterEqual(missing, 2)

    def test_the_default_run_writes_nothing(self):
        row = self._assignment()
        self.db.flush()

        with mock.patch.object(backfill, "SessionLocal", return_value=self.db), \
             mock.patch.object(self.db, "commit") as committed:
            self.assertEqual(backfill.main([]), 0)

        committed.assert_not_called()
        self.assertIsNone(self._ref_of(row.id))

    def test_a_nonsense_batch_or_limit_is_refused(self):
        for argv in (["--apply", "--batch", "0"], ["--apply", "--limit", "0"]):
            with self.subTest(argv=argv):
                with self.assertRaises(SystemExit):
                    backfill.main(argv)


    def _reviewer(self, role="superadmin"):
        from app.db.models.user import User
        actor = User(email=_uniq("reviewer") + "@example.invalid", hashed_password="unused", role=role)
        self.db.add(actor)
        self.db.flush()
        return actor

    def _verified(self, rows, *, actor=None, apply=False):
        actor = actor or self._reviewer()
        return backfill.verified_subset(self.db, [row.id for row in rows],
            actor_user_id=actor.id, evidence_reference="CASE-HP-T15", reason="Verified original call evidence", apply=apply)

    def test_scoped_preview_preserves_rows_and_has_no_audit_or_commit(self):
        from app.db.models.shipping_company import CompanyAuditEvent
        selected, ambiguous = self._assignment(), self._assignment()
        actor = self._reviewer()
        initial = self.db.query(CompanyAuditEvent).count()
        with mock.patch.object(self.db, "commit") as committed:
            self.assertEqual(self._verified([selected], actor=actor), [selected.id])
        committed.assert_not_called()
        self.assertIsNone(self._ref_of(selected.id))
        self.assertIsNone(self._ref_of(ambiguous.id))
        self.assertEqual(self.db.query(CompanyAuditEvent).count(), initial)

    def test_apply_changes_only_verified_missing_refs_and_audits_each_once(self):
        from app.db.models.shipping_company import CompanyAuditEvent
        first, second, ambiguous = self._assignment(), self._assignment(), self._assignment()
        existing = self._assignment("HP-" + "F" * 26)
        actor = self._reviewer()
        untouched = self.db.execute(text("SELECT * FROM crew_assignments WHERE id = :id"), {"id": first.id}).mappings().one()
        written = self._verified([second, existing, first], actor=actor, apply=True)
        self.assertEqual(written, [first.id, second.id])
        first_ref = self._ref_of(first.id)
        self.assertTrue(looks_like_assignment_ref(first_ref))
        self.assertTrue(looks_like_assignment_ref(self._ref_of(second.id)))
        self.assertIsNone(self._ref_of(ambiguous.id))
        self.assertEqual(self._ref_of(existing.id), "HP-" + "F" * 26)
        after = self.db.execute(text("SELECT * FROM crew_assignments WHERE id = :id"), {"id": first.id}).mappings().one()
        self.assertEqual({key: value for key, value in untouched.items() if key != "public_ref"},
                         {key: value for key, value in after.items() if key != "public_ref"})
        audits = self.db.query(CompanyAuditEvent).filter(CompanyAuditEvent.actor_user_id == actor.id).all()
        self.assertEqual(len(audits), 2)
        event = next(item for item in audits if item.target_id == first.id)
        self.assertEqual(event.before_state, {"public_ref": None, "vessel_call_id": self.call_id})
        self.assertEqual(event.after_state, {"public_ref": first_ref, "vessel_call_id": self.call_id})
        self.assertEqual(event.evidence_reference, "CASE-HP-T15")
        self.assertEqual(event.reason, "Verified original call evidence")
        self.assertEqual(self._verified([first, second, existing], actor=actor, apply=True), [])
        self.assertEqual(self.db.query(CompanyAuditEvent).filter(CompanyAuditEvent.actor_user_id == actor.id).count(), 2)

    def test_apply_refuses_unscoped_missing_evidence_unauthorized_or_unknown_selection(self):
        from app.db.models.shipping_company import CompanyAuditEvent
        selected = self._assignment()
        actor, crew_actor = self._reviewer(), self._reviewer("crew")
        cases = [([], actor.id, "CASE", "Verified evidence"),
                 ([selected.id, selected.id], actor.id, "CASE", "Verified evidence"),
                 ([selected.id], crew_actor.id, "CASE", "Verified evidence"),
                 ([selected.id], actor.id, " ", "Verified evidence"),
                 ([selected.id], actor.id, "CASE", " "),
                 ([selected.id, -1], actor.id, "CASE", "Verified evidence"),
                 ([selected.id, 2147483647], actor.id, "CASE", "Verified evidence")]
        initial = self.db.query(CompanyAuditEvent).count()
        for ids, actor_id, evidence, reason in cases:
            with self.subTest(ids=ids, actor=actor_id, evidence=evidence), self.assertRaises(ValueError):
                backfill.verified_subset(self.db, ids, actor_user_id=actor_id,
                    evidence_reference=evidence, reason=reason, apply=True)
        self.assertIsNone(self._ref_of(selected.id))
        self.assertEqual(self.db.query(CompanyAuditEvent).count(), initial)

    def test_cli_never_opens_database_for_global_apply_or_incomplete_scope(self):
        for argv in (["--apply"], ["--apply", "--limit", "5"], ["--assignment-id", "1"],
                     ["--apply", "--assignment-id", "1", "--actor-user-id", "1"]):
            with self.subTest(argv=argv), mock.patch.object(backfill, "SessionLocal") as factory:
                with self.assertRaises(SystemExit):
                    backfill.main(argv)
                factory.assert_not_called()


if __name__ == "__main__":
    unittest.main()
