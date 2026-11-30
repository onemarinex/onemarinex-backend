"""Owner decision, 29 Nov 2026: older shore passes' out_time/in_time are shown
as legacy app verification, not as movement; nothing is deleted or rewritten.

The only writer was the old app-verify endpoint (out_time=now,
in_time=expires_at), so every stored value is an app-verification artefact.
"""

import pathlib
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import app.db.base  # noqa: F401 — registers every model on Base
from app.api.v1.routes_agents import AgentCrewDetailOut, _legacy_times_label
from app.api.v1.routes_crew import ShorePassOut
from app.api.v1.routes_expenses import _shore_pass_ended_at
from app.db.models.shore_pass import LEGACY_APP_VERIFICATION_LABEL

BACKEND = pathlib.Path(__file__).resolve().parent.parent


class LegacyShorePassTimesTests(unittest.TestCase):
    def test_the_label_says_legacy_and_not_movement(self):
        self.assertEqual(LEGACY_APP_VERIFICATION_LABEL, "App pass verified (legacy, not movement)")

    def test_agent_crew_detail_labels_stored_times_and_keeps_the_old_fields(self):
        stamped = SimpleNamespace(out_time=datetime.now(timezone.utc), in_time=None)
        self.assertEqual(_legacy_times_label(stamped), LEGACY_APP_VERIFICATION_LABEL)
        self.assertIsNone(_legacy_times_label(SimpleNamespace(out_time=None, in_time=None)))
        self.assertIsNone(_legacy_times_label(None))
        fields = AgentCrewDetailOut.model_fields
        for name in ("shore_pass_out_time", "shore_pass_in_time", "shore_pass_times_label"):
            self.assertIn(name, fields)
        self.assertFalse(fields["shore_pass_movement_evidence"].default)

    def test_crew_shore_pass_card_carries_the_label(self):
        fields = ShorePassOut.model_fields
        self.assertIn("out_time", fields)
        self.assertEqual(fields["out_in_time_label"].default, LEGACY_APP_VERIFICATION_LABEL)
        self.assertFalse(fields["movement_evidence"].default)

    def test_expense_window_ignores_a_legacy_in_time(self):
        now = datetime.now(timezone.utc)
        past_in = SimpleNamespace(in_time=now - timedelta(hours=1), expires_at=now + timedelta(hours=3))
        self.assertIsNone(_shore_pass_ended_at(past_in), "a legacy in_time is not a return aboard")
        expired = SimpleNamespace(in_time=None, expires_at=now - timedelta(minutes=5))
        self.assertEqual(_shore_pass_ended_at(expired), expired.expires_at)

    def test_no_movement_reader_filters_on_shore_pass_times(self):
        for relative in (
            "app/services/crew_ashore.py",
            "app/db/models/vessel.py",
        ):
            with self.subTest(module=relative):
                source = (BACKEND / relative).read_text()
                self.assertNotIn("ShorePass.out_time", source)
                self.assertNotIn("ShorePass.in_time", source)
        agents = (BACKEND / "app/api/v1/routes_agents.py").read_text()
        self.assertNotIn("ShorePass.out_time", agents)


if __name__ == "__main__":
    unittest.main()
