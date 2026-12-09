from types import SimpleNamespace
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
import app.db.base
from app.db.base import Base
from app.db.models.user import User
from app.db.models.agent_profile import AgentProfile
from app.db.models.port import Port
from app.db.models.port_rule import PortRule
from app.db.models.vessel import Vessel
from app.db.models.vessel_call import VesselCall
from app.db.models.shipping_company import CompanyAuditEvent
from app.services.agent_ports import verified_agent_port, require_agent_vessel_port
from app.api.v1.routes_superadmin import SuperAdminAgentUpdate, update_agent_superadmin

def test_reassignment_is_audited_and_revokes_old_call_entitlement():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        admin = User(email="admin@example.test", role="superadmin", hashed_password="x")
        agent = User(email="agent@example.test", role="agent", hashed_password="x")
        old = Port(name="Mumbai", code="port_mumbai", is_active=True)
        new = Port(name="Chennai", code="port_chennai", is_active=True)
        db.add_all([admin, agent, old, new]); db.flush()
        db.add_all([PortRule(port_name=old.code, timezone="Asia/Kolkata"), PortRule(port_name=new.code, timezone="Asia/Kolkata")])
        profile = AgentProfile(user_id=agent.id, agency_name="Agency", location="Office", assigned_port=old.code)
        vessel = Vessel(agent_id=agent.id, name="Fixture", imo_number="9000013", vessel_type="Cargo")
        db.add_all([profile, vessel]); db.flush()
        db.add(VesselCall(vessel_id=vessel.id, vessel_name="Fixture", agency_id=profile.id, port_id=old.id, port_name=old.code))
        db.commit()
        require_agent_vessel_port(db, agent, vessel)
        update_agent_superadmin(agent.id, SuperAdminAgentUpdate(assigned_port=new.code), db, admin)
        audit = db.query(CompanyAuditEvent).filter_by(action="agent_port_reassigned").one()
        assert audit.actor_user_id == admin.id
        assert audit.before_state["assigned_port"] == old.code
        assert audit.after_state["assigned_port"] == new.code
        with pytest.raises(HTTPException) as denied:
            require_agent_vessel_port(db, agent, vessel)
        assert denied.value.status_code == 403

def test_provisioning_port_requires_unique_active_verified_context():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        port = Port(name="Unknown harbour", code="port_unknownharbour", is_active=True)
        db.add(port); db.flush()
        for value in (None, "missing", port.code):
            with pytest.raises(HTTPException) as denied:
                verified_agent_port(db, value)
            assert denied.value.status_code == 422
        db.add(PortRule(port_name=port.code, timezone="Europe/London")); db.flush()
        assert verified_agent_port(db, port.code).id == port.id
        port.is_active = False
        with pytest.raises(HTTPException):
            verified_agent_port(db, port.code)

def test_quality_report_discloses_legacy_display_conflict_and_unknown_zone_without_repair():
    from sqlalchemy import update
    from app.api.v1.routes_ports import port_quality_report
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        first = Port(name="Legacy Harbour", code="port_legacyharbour", is_active=True)
        second = Port(name="Other Harbour", code="port_otherharbour", is_active=True)
        db.add_all([first, second]); db.flush()
        db.execute(update(Port).where(Port.id == second.id).values(name="Port of Legacy Harbour"))
        db.commit()
        before = [(row.id, row.code, row.canonical_key, row.name) for row in db.query(Port)]
        result = port_quality_report(db, SimpleNamespace(role="superadmin"))
        assert any({row["id"] for row in group} == {first.id, second.id}
                   for group in result["duplicate_port_groups"])
        assert {row["port_id"] for row in result["unknown_timezones"]} == {first.id, second.id}
        assert [(row.id, row.code, row.canonical_key, row.name) for row in db.query(Port)] == before
        assert db.query(CompanyAuditEvent).count() == 0

def test_invalid_agent_creation_leaves_no_account_or_profile():
    from app.api.v1.routes_superadmin import create_agent_superadmin
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        admin = User(email="admin@example.test", role="superadmin", hashed_password="x")
        db.add(admin); db.commit()
        with pytest.raises(HTTPException) as rejected:
            create_agent_superadmin(email="new@example.test", password="example-password",
                full_name="New Agent", mobile_number="9000000000", agency_name="Agency",
                location="Office", assigned_port="not-registered", license_number=None,
                auth_document=None, db=db, current_user=admin)
        assert rejected.value.status_code == 422
        assert db.query(User).count() == 1
        assert db.query(AgentProfile).count() == 0
