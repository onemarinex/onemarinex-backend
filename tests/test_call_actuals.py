"""G02, G07 and X01-10. Use isolated normal route handlers and SQLite rows."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.api.v1.routes_superadmin import CallActualIn, archive_vessel_superadmin, list_all_vessels_superadmin, record_call_actual
from app.api.v1.routes_vessels import VesselIn, create_vessel, get_vessels, unlink_vessel_from_agent, update_vessel
from app.db.models.agency_transfer import AgencyTransfer
from app.db.models.agent_profile import AgentProfile
from app.db.models.cab_booking import CabBooking
from app.db.models.crew_assignment import CrewAssignment
from app.db.models.port_geography import PortGeography
from app.db.models.port_rule import PortRule
from app.db.models.pricing_controls import PricingAuditLog
from app.db.models.port import Port
from app.db.models.user import User
from app.db.models.vessel import Vessel
from app.db.models.vessel_call import VesselCall, VesselCallActual
from app.db.models.vessel_crew import VesselCrew
from app.services.vessel_lifecycle import call_is_current, current_call_predicate


def test_estimates_and_returns_never_replace_recorded_events_or_end_crew():
    engine = create_engine("sqlite://")
    for model in (User, AgentProfile, Port, PortRule, PortGeography, Vessel, VesselCall, VesselCallActual, CrewAssignment, VesselCrew,
                  PricingAuditLog, CabBooking, AgencyTransfer):
        model.__table__.create(engine)
    with Session(engine) as db:
        crew_agent = User(email="agent@example.test", role="agent", hashed_password="x")
        admin = User(email="admin@example.test", role="superadmin", hashed_password="x")
        db.add_all([crew_agent, admin])
        db.flush()
        db.add(Port(name="Visakhapatnam", code="port_visakhapatnam", is_active=True, crew_visible=True))
        db.add(AgentProfile(user_id=crew_agent.id, agency_name="Agency", location="Agency office", assigned_port="Visakhapatnam"))
        db.flush()
        now = datetime.now(timezone.utc)
        arrival, departure = now - timedelta(hours=4), now - timedelta(hours=1)
        body = VesselIn(name="Example", imo_number="9876505", vessel_type="Cargo",
                        eta=now+timedelta(days=1), etd=departure)
        vessel = create_vessel(body.model_copy(update={"vessel_classification": "COASTAL"}), crew_agent, db)
        call = db.query(VesselCall).one()
        assert call.status == "SCHEDULED"
        assert not call_is_current(call)
        db.add(CrewAssignment(vessel_call_id=call.id, crew_name="Crew"))
        db.commit()
        with pytest.raises(HTTPException) as duplicate:
            create_vessel(body.model_copy(update={"name": "Second", "vessel_classification": "COASTAL"}), crew_agent, db)
        assert duplicate.value.status_code == 409
        assert db.get(Vessel, vessel.id).name == "Example"
        assert db.query(VesselCall).count() == 1

        def actual(kind, at, revision, actor=admin):
            return record_call_actual(call.id, CallActualIn(event=kind, occurred_at=at,
                expected_revision=revision, evidence_reference="port-register"), db, actor)

        with pytest.raises(HTTPException) as denied:
            actual("ATA", arrival, 0, crew_agent)
        assert denied.value.status_code == 403
        with pytest.raises(HTTPException):
            actual("ATD", departure, 0)
        assert actual("ATA", arrival, 0)["revision"] == 1
        assert call_is_current(call)
        assert db.query(VesselCall).filter(current_call_predicate()).one().id == call.id
        with pytest.raises(HTTPException):
            actual("ATD", arrival-timedelta(seconds=1), 1)
        with pytest.raises(HTTPException) as stale:
            actual("ATD", departure, 0)
        assert stale.value.status_code == 409
        for close in (lambda: archive_vessel_superadmin(vessel.id, db, admin),
                      lambda: unlink_vessel_from_agent(vessel.id, crew_agent, db)):
            with pytest.raises(HTTPException) as blocked:
                close()
            assert blocked.value.status_code == 409
            assert call.status == "ARRIVED" and call.ended_at is None
        edited_eta = now + timedelta(days=2)
        update_vessel(vessel.id, body.model_copy(update={"eta": edited_eta}), crew_agent, db)
        agent_row, = get_vessels(crew_agent, db)
        assert agent_row.actual_arrival.replace(tzinfo=timezone.utc) == arrival
        assert agent_row.arrival_timezone == "Asia/Kolkata"
        assert agent_row.eta.replace(tzinfo=timezone.utc) == edited_eta
        assert call.status == "ARRIVED" and call.ended_at is None
        assert db.query(CrewAssignment).one().ended_at is None
        assert actual("ATD", departure, 1)["revision"] == 2
        assert not call_is_current(call)
        historical, = list_all_vessels_superadmin(db, admin, lifecycle="History")
        assert historical.actual_arrival.replace(tzinfo=timezone.utc) == arrival
        assert historical.actual_departure.replace(tzinfo=timezone.utc) == departure
        assert historical.arrival_timezone == historical.departure_timezone == "Asia/Kolkata"
        changed_estimate = body.model_copy(update={"etd": now+timedelta(days=2)})
        update_vessel(vessel.id, changed_estimate, crew_agent, db)
        assert call.status == "SAILED" and call.ended_at is not None
        assert db.query(CrewAssignment).one().signed_off_at is None
        assert {e.port_timezone for e in db.query(VesselCallActual)} == {"Asia/Kolkata"}
        assert {e.event for e in db.query(VesselCallActual)} == {"ATA", "ATD"}
        assert {e.actor_id for e in db.query(VesselCallActual)} == {admin.id}
        assert create_vessel(changed_estimate.model_copy(update={"vessel_classification": "FOREIGN_GOING"}), crew_agent, db).id == vessel.id
        assert [c.status for c in db.query(VesselCall).order_by(VesselCall.id)] == ["SAILED","SCHEDULED"]
        returned_row, = get_vessels(crew_agent, db)
        assert returned_row.actual_arrival is None
