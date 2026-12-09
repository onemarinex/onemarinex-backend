"""Agency correction rejects stale revisions and missing evidence before writes."""
import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
import app.db.base
from app.db.base import Base
from app.db.models.user import User
from app.db.models.agent_profile import AgentProfile
from app.db.models.port import Port
from app.db.models.vessel_call import VesselCall
from app.db.models.call_agency_correction import CallAgencyCorrection
from app.services.call_agency_correction import correct_call_agency
from app.api.v1.routes_superadmin import CallAgencyCorrectionIn


def test_request_requires_revision_and_evidence():
    for fields in ({}, {"expected_revision": 0}, {"evidence_reference": "register"}):
        with pytest.raises(ValidationError):
            CallAgencyCorrectionIn(agency_id=1, reason="Correct the recorded agency", **fields)


def test_stale_revision_and_blank_evidence_leave_call_and_audit_unchanged():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        admin = User(email="admin@test.example", role="superadmin", hashed_password="x")
        agent = User(email="agent@test.example", role="agent", hashed_password="x")
        port = Port(name="Mumbai", code="port_mumbai", is_active=True)
        db.add_all([admin, agent, port])
        db.flush()
        agency = AgentProfile(user_id=agent.id, agency_name="Correct Agency", location="Mumbai", assigned_port=port.code, status="Active")
        db.add(agency)
        db.flush()
        call = VesselCall(vessel_name="Fixture", agency_id=None, port_id=port.id)
        db.add(call)
        db.commit()
        def correct(revision, evidence):
            return correct_call_agency(db, call_id=call.id, to_agency_id=agency.id,
                to_port_id=port.id, reason="Correct recorded agency", actor=admin,
                expected_revision=revision, evidence_reference=evidence)
        for revision, evidence, status in [(1, "register", 409), (0, "  ", 422)]:
            with pytest.raises(HTTPException) as failure:
                correct(revision, evidence)
            assert failure.value.status_code == status
            assert call.agency_id is None
            assert db.query(CallAgencyCorrection).count() == 0
        audit = correct(0, "REGISTER-19")
        assert audit.previous["evidence_reference"] == "REGISTER-19"
        assert audit.previous["expected_revision"] == 0
        with pytest.raises(HTTPException) as stale:
            correct(0, "REGISTER-20")
        assert stale.value.status_code == 409
        assert db.query(CallAgencyCorrection).count() == 1
