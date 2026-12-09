"""Identity corrections retain stable IDs, explicit evidence and optimistic checks."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy.orm import Session
from sqlalchemy import create_engine

from test_crew_management_workflows import context
from test_vessel_edit_and_return import _Base, _imo, _uniq
from app.api.v1 import routes_agents, routes_vessels
from app.db.models.crew_assignment import CrewAssignment
from app.db.models.agency_transfer import CrewMovementEvent
from app.db.models.shipping_company import CompanyAuditEvent, ShippingCompany, VesselRoleClaim
from app.services import crew_movement


def signed_off(context):
    db, actor, _, _, vessel, call, _ = context
    assignment = crew_movement.sign_on(db, vessel=vessel, crew_name="Crew", passport_number="P7654321", nationality="IN", actor=actor)
    crew_movement.sign_off(db, assignment=assignment, actor=actor)
    db.commit()
    return assignment


def correction(assignment, **changes):
    body = dict(expected_signed_off_at=assignment.signed_off_at, reason="Mistaken roster click confirmed", evidence_reference="case-123")
    body.update(changes)
    return routes_agents.MistakenSignOffCorrectionIn(**body)


def test_correction_retains_original_ref_and_immutable_signoff(context):
    db, actor, *_ = context
    assignment = signed_off(context)
    reference = assignment.public_ref
    original = db.query(CrewMovementEvent).filter_by(assignment_id=assignment.id, action="SIGN_OFF").one()
    stamp = original.occurred_at
    body = correction(assignment)
    result = routes_agents.correct_mistaken_crew_sign_off(assignment.id, body, db, actor)
    assert result.reference == reference and result.ended_at is None and result.signed_off_at is None
    db.refresh(original)
    assert original.occurred_at == stamp and original.action == "SIGN_OFF"
    audit = db.query(CompanyAuditEvent).filter_by(action="MISTAKEN_SIGN_OFF_CORRECTED").one()
    assert audit.actor_user_id == actor.id and audit.evidence_reference == "case-123"
    assert audit.before_state["movement_event_id"] == original.id
    assert audit.after_state["public_ref"] == reference
    with pytest.raises(HTTPException) as stale:
        routes_agents.correct_mistaken_crew_sign_off(assignment.id, body, db, actor)
    assert stale.value.status_code == 409
    assert db.query(CompanyAuditEvent).count() == 1


@pytest.mark.parametrize("condition", ["stale", "rejoin", "ended_call", "other_agent"])
def test_unsafe_corrections_have_zero_writes(context, condition):
    db, actor, _, _, vessel, call, _ = context
    assignment = signed_off(context)
    body = correction(assignment)
    if condition == "stale":
        body.expected_signed_off_at -= timedelta(seconds=1)
    elif condition == "rejoin":
        rejoin = crew_movement.sign_on(db, vessel=vessel, crew_name="Crew", passport_number="P7654321", nationality="IN", actor=actor)
        db.commit()
        assert rejoin.public_ref != assignment.public_ref
    elif condition == "ended_call":
        call.ended_at = datetime.now(timezone.utc)
        call.status = "ENDED"
        db.commit()
    else:
        actor = SimpleNamespace(id=999, role="agent")
    old_count = db.query(CrewMovementEvent).count()
    with pytest.raises(HTTPException) as denied:
        routes_agents.correct_mistaken_crew_sign_off(assignment.id, body, db, actor)
    assert denied.value.status_code in {404, 409}
    db.refresh(assignment)
    assert assignment.ended_at is not None and assignment.signed_off_at is not None
    assert db.query(CompanyAuditEvent).count() == 0
    assert db.query(CrewMovementEvent).count() == old_count


class ImoCorrectionTests(_Base):
    def claim(self, vessel, *, bound):
        company = ShippingCompany(legal_name=_uniq("Company"), normalized_name=_uniq("company"), status="VERIFIED")
        self.db.add(company); self.db.flush()
        self.db.add(VesselRoleClaim(company_id=company.id, vessel_id=vessel.id if bound else None,
            imo_number="IMO "+vessel.imo_number, role="OWNER", status="APPROVED",
            effective_start=datetime.now(timezone.utc)-timedelta(days=1)))
        self.db.flush()

    def test_agent_rejection_checks_bound_id_and_imo_only_claims_before_any_write(self):
        for bound in (True, False):
            vessel = self.vessel(); self.call_for(vessel); self.claim(vessel, bound=bound)
            original = (vessel.name, vessel.imo_number)
            body = routes_vessels.VesselIn(name="Must not write", imo_number=_imo(), vessel_type=vessel.vessel_type)
            with self.assertRaises(HTTPException) as denied:
                routes_vessels.update_vessel(vessel.id, body, self.agent_user, self.db)
            self.assertEqual(denied.exception.status_code, 409)
            self.db.refresh(vessel)
            self.assertEqual((vessel.name, vessel.imo_number), original)
            self.assertEqual(self.db.query(CompanyAuditEvent).filter_by(target_type="vessel", target_id=vessel.id).count(), 0)

    def test_superadmin_requires_evidence_and_retains_before_after(self):
        from app.api.v1.routes_superadmin import SuperAdminVesselCreate, update_vessel_superadmin
        vessel = self.vessel(); self.call_for(vessel); self.claim(vessel, bound=False)
        original = vessel.imo_number
        body = SuperAdminVesselCreate(name=vessel.name, imo_number=_imo(), vessel_type=vessel.vessel_type)
        with self.assertRaises(HTTPException) as denied:
            update_vessel_superadmin(vessel.id, body, self.db, self.superadmin)
        self.assertEqual(denied.exception.status_code, 422)
        self.assertEqual(vessel.imo_number, original)
        body.correction_reason="Registry identity corrected"; body.evidence_reference="registry-record-123"
        update_vessel_superadmin(vessel.id, body, self.db, self.superadmin)
        event = self.db.query(CompanyAuditEvent).filter_by(action="VESSEL_IMO_CORRECTED", target_id=vessel.id).one()
        self.assertEqual(event.before_state["imo_number"], original)
        self.assertEqual(event.after_state["imo_number"], body.imo_number)
        self.assertEqual(event.actor_user_id, self.superadmin.id)
