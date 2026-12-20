from datetime import datetime, timedelta, timezone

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
from app.api.v1.routes_vessels import VesselIn, create_vessel, get_vessels, get_vessel_details, get_public_vessels


@pytest.fixture
def context():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        agent = User(email="agent@test.example", role="agent", hashed_password="x")
        port = Port(name="London", code="port_london", is_active=True, crew_visible=True)
        other = Port(name="Tokyo", code="port_tokyo", is_active=True, crew_visible=True)
        db.add_all([agent, port, other])
        db.flush()
        profile = AgentProfile(user_id=agent.id, agency_name="Agency", location="Office", assigned_port=port.code)
        db.add_all([profile, PortRule(port_name=port.code, timezone="Europe/London"), PortRule(port_name=other.code, timezone="Asia/Tokyo")])
        db.commit()
        yield db, agent, profile, port, other
    engine.dispose()


def body():
    return VesselIn(vessel_classification="COASTAL", name="Fixture", imo_number="9876505", vessel_type="Cargo")


def test_later_inserted_history_does_not_replace_open_call(context):
    db, agent, profile, port, other = context
    vessel = create_vessel(body(), agent, db)
    call = db.query(VesselCall).one()
    call.status = "ARRIVED"
    call.started_at = datetime.now(timezone.utc) - timedelta(hours=2)
    db.add(VesselCall(vessel_id=vessel.id, vessel_name=vessel.name,
        port_id=other.id, port_name=other.code, status="SAILED",
        started_at=datetime.now(timezone.utc)-timedelta(days=30),
        ended_at=datetime.now(timezone.utc)-timedelta(days=29)))
    db.commit()
    row = get_vessel_details(vessel.id, agent, db)
    assert row.status == "Active"
    assert row.open_call_id == call.id
    assert get_vessels(agent, db)[0].open_call_id == call.id


def test_inactive_port_rejects_new_voyage_without_hull_or_call(context):
    db, agent, profile, port, other = context
    port.is_active = False
    db.commit()
    with pytest.raises(HTTPException) as failure:
        create_vessel(body(), agent, db)
    assert failure.value.status_code == 422
    assert db.query(Vessel).count() == db.query(VesselCall).count() == 0


def test_reassigned_agent_cannot_read_old_port_vessel(context):
    db, agent, profile, port, other = context
    vessel = create_vessel(body(), agent, db)
    from app.api.v1.routes_vessels import get_agent_vessel_call_history
    historical = VesselCall(vessel_id=vessel.id, vessel_name=vessel.name,
        agency_id=profile.id, port_id=port.id, port_name=port.code, status="SAILED",
        started_at=datetime.now(timezone.utc)-timedelta(days=5),
        ended_at=datetime.now(timezone.utc)-timedelta(days=4))
    db.add(historical)
    db.commit()
    assert len(get_agent_vessel_call_history(current_user=agent, db=db)) == 1
    profile.assigned_port = other.code
    db.commit()
    assert get_vessels(agent, db) == []
    assert get_agent_vessel_call_history(current_user=agent, db=db) == []
    with pytest.raises(HTTPException) as failure:
        get_vessel_details(vessel.id, agent, db)
    assert failure.value.status_code == 403


def test_selected_port_public_picker_excludes_other_and_unresolved_calls(context):
    db, agent, profile, port, other = context
    own = create_vessel(body(), agent, db)
    foreign = Vessel(name="Other", imo_number="9000013", vessel_type="Cargo", status="Active")
    db.add(foreign)
    db.flush()
    db.add(VesselCall(vessel_id=foreign.id, vessel_name=foreign.name, port_id=other.id, port_name=other.code))
    db.commit()
    assert [row.id for row in get_public_vessels(agent, db, port_code=port.code)] == [own.id]


def test_booking_history_uses_frozen_zone_after_registry_correction(context):
    from app.db.models.crew_profile import CrewProfile
    from app.db.models.cab_booking import CabBooking
    from app.api.v1.routes_crew import get_booking_history
    db, agent, profile, port, other = context
    agent.role = "crew"
    crew = CrewProfile(user_id=agent.id, full_name="Fixture", rank="AB", nationality="IN", hpid="HP-FIXTURE")
    db.add(crew)
    db.flush()
    def booking(reference, snapshot):
        return CabBooking(booking_id=reference, crew_id=crew.id, port=port.code,
            pickup_address="Gate", pickup_lat=0, pickup_lng=0, drop_address="City", drop_lat=1,
            drop_lng=1, vehicle_type="ac", vehicle_name="Sedan", estimated_price=100,
            distance_km=1, status="completed", num_passengers=1, quote_snapshot=snapshot)
    db.add_all([booking("FROZEN", {"port_timezone": "Europe/London"}), booking("UNKNOWN", None)])
    db.query(PortRule).filter_by(port_name=port.code).one().timezone = "UTC"
    db.commit()
    rows = {row.booking_id: row for row in get_booking_history(db, agent)}
    assert rows["FROZEN"].port_timezone == "Europe/London"
    assert rows["UNKNOWN"].port_timezone is None
