"""M03-02. A routine vessel edit preserves its call's recorded port."""
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from fastapi import HTTPException
from app.db.models.port_rule import PortRule

from app.api.v1.routes_superadmin import SuperAdminVesselCreate, update_vessel_superadmin
from app.api.v1.routes_vessels import VesselIn, update_vessel
from app.db.models.agent_profile import AgentProfile
from app.db.models.port import Port
from app.db.models.user import User
from app.db.models.vessel import Vessel
from app.db.models.vessel_call import VesselCall


@pytest.mark.parametrize("role", ["agent", "superadmin"])
@pytest.mark.parametrize("known_port", [True, False])
def test_ordinary_edit_after_agent_moves_preserves_call_port(role, known_port):
    engine = create_engine("sqlite://")
    for table in (User, AgentProfile, Port, PortRule, Vessel, VesselCall):
        table.__table__.create(engine)
    with Session(engine) as db:
        agent = User(email="agent@example.test", role="agent", hashed_password="x")
        admin = User(email="admin@example.test", role="superadmin", hashed_password="x")
        old, new = Port(name="First"), Port(name="Second")
        db.add_all([agent, admin, old, new])
        db.flush()
        db.add_all([PortRule(port_name=old.code, timezone="Asia/Kolkata"), PortRule(port_name=new.code, timezone="Asia/Kolkata")])
        profile = AgentProfile(user_id=agent.id, location="First", agency_name="Agency", assigned_port=old.code)
        vessel = Vessel(agent_id=agent.id, agency_name="Agency", name="Ship", imo_number="9876505", vessel_type="Cargo")
        db.add_all([profile, vessel])
        db.flush()
        call = VesselCall(vessel_id=vessel.id, vessel_name=vessel.name, status="ACTIVE",
                          agency_id=profile.id, port_id=old.id if known_port else None,
                          port_name=old.code if known_port else None)
        db.add(call)
        db.commit()
        original_port = (call.port_id, call.port_name)
        profile.assigned_port = new.code
        db.commit()

        changes = dict(name=vessel.name, imo_number=vessel.imo_number, vessel_type=vessel.vessel_type,
                       berth_assignment="5")
        if role == "agent":
            with pytest.raises(HTTPException) as denied:
                update_vessel(vessel.id, VesselIn(**changes), current_user=agent, db=db)
            assert denied.value.status_code == 403
        else:
            update_vessel_superadmin(vessel.id, SuperAdminVesselCreate(**changes), db=db, current_user=admin)

        db.refresh(call)
        assert vessel.berth_assignment == (None if role == "agent" else "5")
        assert (call.port_id, call.port_name) == original_port
        assert db.query(VesselCall).count() == 1
