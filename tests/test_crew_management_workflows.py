"""Planned transport and actual vessel movements use distinct normal entry points."""
from datetime import datetime, timedelta, timezone
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest
from fastapi import HTTPException, Response
from pydantic import ValidationError
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from alembic.migration import MigrationContext
from alembic.operations import Operations

import app.db.base
from app.db.base import Base
from app.api.v1 import routes_agency_transfers as routes
from app.db.models.user import User
from app.db.models.agent_profile import AgentProfile
from app.db.models.aggregator_profile import AggregatorProfile
from app.db.models.driver import Driver
from app.db.models.port import Port
from app.db.models.vessel import Vessel
from app.db.models.vessel_call import VesselCall
from app.db.models.crew_assignment import CrewAssignment
from app.db.models.agency_transfer import AgencyTransfer, CrewMovementEvent
from app.db.models.crew_profile import CrewProfile


@pytest.fixture
def context():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        agent = User(email="agent@test.example", role="agent", hashed_password="x")
        provider_user = User(email="provider@test.example", role="aggregator", hashed_password="x")
        port = Port(name="Mumbai", code="port_mumbai", is_active=True, crew_visible=True)
        db.add_all([agent, provider_user, port])
        db.flush()
        agency = AgentProfile(user_id=agent.id, agency_name="Agency", location="Mumbai", assigned_port=port.code)
        provider = AggregatorProfile(user_id=provider_user.id, company_name="Provider", operating_port_id=port.id, status="Active",
            authorized_agencies=[agency])
        vessel = Vessel(agent_id=agent.id, name="Fixture ship", imo_number="9000013", vessel_type="Cargo", status="Active")
        db.add_all([agency, provider, vessel])
        db.flush()
        call = VesselCall(vessel_id=vessel.id, vessel_name=vessel.name, agency_id=agency.id, port_id=port.id,
            port_name=port.code, port_timezone="Asia/Kolkata", status="ARRIVED",
            started_at=datetime.now(timezone.utc)-timedelta(hours=1))
        driver = Driver(aggregator_id=provider.id, name="Driver", phone="9000000000", vehicle_number="FIXTURE", status="Available")
        db.add_all([call, driver])
        db.commit()
        yield db, agent, provider_user, provider, vessel, call, driver
    engine.dispose()


@pytest.mark.parametrize("workflow", ["SIGN_ON", "SIGN_OFF", "TRANSFER", "OTHER"])
def test_transport_never_confirms_employment_movement(context, workflow):
    db, agent, provider_user, provider, vessel, call, driver = context
    assignment = None
    if workflow != "OTHER":
        incoming = routes.prepare_passenger(routes.PrepareIn(vessel_id=vessel.id, crew_name="Incoming Crew",
            passport_number="P7654321", nationality="IN", rank="able_seaman"), db=db, actor=agent)
        assignment = db.get(CrewAssignment, incoming.assignment_id)
        reference = assignment.public_ref
        assert assignment.rank == "able_seaman"
        assert assignment.signed_on_at is None
        assert db.query(CrewMovementEvent).count() == 0
        if workflow in {"SIGN_OFF", "TRANSFER"}:
            routes.confirm_movement(assignment.id, routes.ConfirmIn(action="SIGN_ON", confirmed=True), db=db, actor=agent)
    before = db.query(CrewMovementEvent).count()
    body = routes.TransferIn(vessel_call_id=call.id, provider_id=provider.id,
        passenger_kind="OTHER" if workflow == "OTHER" else "CREW",
        passenger_count=3 if workflow == "OTHER" else None,
        assignment_ids=[] if assignment is None else [assignment.id],
        movement_type="TRANSFER" if workflow == "OTHER" else workflow,
        trip_direction="OUTBOUND" if workflow == "TRANSFER" else None,
        pickup="Port gate", destination="Airport", travel_at=datetime.now(timezone.utc)+timedelta(hours=2),
        client_request_id="workflow-unique-key")
    offered = routes.create(body, db=db, actor=agent)
    assert routes.create(body, db=db, actor=agent)["id"] == offered["id"]
    assert db.query(AgencyTransfer).count() == 1
    assert db.query(CrewMovementEvent).count() == before
    routes.action(offered["id"], routes.ActionIn(action="accept"), db=db, actor=provider_user)
    assigned = routes.action(offered["id"], routes.ActionIn(action="assign", driver_id=driver.id), db=db, actor=provider_user)
    token = assigned["driver_token"]
    routes.public_action(routes.DriverAction(action="start"), Response(), token, db)
    completed = routes.public_action(routes.DriverAction(action="complete"), Response(), token, db)
    assert completed["passenger_count"] == (3 if workflow == "OTHER" else 1)
    assert completed["status"] == "COMPLETED"
    assert db.query(CrewMovementEvent).count() == before
    if assignment is None:
        assert db.query(CrewAssignment).count() == 0
        assert db.query(CrewProfile).count() == 0
    else:
        assert assignment.public_ref == reference
        assert assignment.signed_off_at is None
        assert (assignment.signed_on_at is None) == (workflow == "SIGN_ON")


@pytest.mark.parametrize("fields", [
    {"passenger_kind": "OTHER", "passenger_count": 0, "assignment_ids": []},
    {"passenger_kind": "OTHER", "passenger_count": 2, "assignment_ids": [1]},
    {"passenger_kind": "CREW", "assignment_ids": []},
])
def test_invalid_passenger_selection_is_rejected_before_writes(fields):
    with pytest.raises(ValidationError):
        routes.TransferIn(vessel_call_id=1, provider_id=1, movement_type="TRANSFER",
            pickup="Port", destination="City", travel_at=datetime.now(timezone.utc), **fields)


def test_legacy_invalid_identity_cannot_be_confirmed(context):
    db, agent, _, _, _, call, _ = context
    row = CrewAssignment(vessel_call_id=call.id, crew_name="Legacy", passport_number="TEST", nationality="IN")
    db.add(row)
    db.commit()
    with pytest.raises(HTTPException) as error:
        routes.confirm_movement(row.id, routes.ConfirmIn(action="SIGN_ON", confirmed=True), db=db, actor=agent)
    assert error.value.status_code == 422
    assert row.signed_on_at is None
    assert db.query(CrewMovementEvent).count() == 0


def test_other_count_migration_preserves_legacy_rows_and_refuses_lossy_rollback():
    engine = create_engine("sqlite://")
    path = Path(__file__).parents[1] / "alembic/versions/f3a5c7e9b1d2_agency_transfer_other_passengers.py"
    spec = spec_from_file_location("other_count_migration", path)
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE agency_transfers (id integer primary key, assignment_ids text)"))
        conn.execute(text("INSERT INTO agency_transfers VALUES (1, '[3,4]')"))
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
            assert conn.execute(text("SELECT passenger_count FROM agency_transfers")).scalar() is None
            conn.execute(text("INSERT INTO agency_transfers VALUES (2, '[]', 3)"))
            with pytest.raises(RuntimeError, match="Retained"):
                migration.downgrade()
            conn.execute(text("DELETE FROM agency_transfers WHERE id=2"))
            migration.downgrade()
        assert conn.execute(text("SELECT assignment_ids FROM agency_transfers")).scalar() == "[3,4]"


def test_port_reassignment_revokes_transfer_reads_retries_and_movement_writes(context):
    from app.api.v1 import routes_agents
    db, actor, provider_user, provider, vessel, call, driver = context
    incoming = routes.prepare_passenger(routes.PrepareIn(vessel_id=vessel.id, crew_name="Incoming",
        passport_number="P7654321", nationality="IN", rank="able_seaman"), db=db, actor=actor)
    body = routes.TransferIn(vessel_call_id=call.id, provider_id=provider.id,
        passenger_kind="OTHER", passenger_count=2, assignment_ids=[], movement_type="TRANSFER",
        pickup="Port", destination="Airport", travel_at=datetime.now(timezone.utc)+timedelta(hours=1),
        client_request_id="port-reassignment")
    saved = routes.create(body, db=db, actor=actor)
    destination = Port(name="Chennai", code="port_chennai", is_active=True)
    db.add(destination)
    db.flush()
    db.query(AgentProfile).filter_by(user_id=actor.id).one().assigned_port = destination.code
    db.commit()
    for operation in (
        lambda: routes.providers(vessel.id, db=db, actor=actor),
        lambda: routes.scoped(db, saved["id"], actor),
        lambda: routes.create(body, db=db, actor=actor),
        lambda: routes.confirm_movement(incoming.assignment_id, routes.ConfirmIn(action="SIGN_ON", confirmed=True), db=db, actor=actor),
        lambda: routes_agents.sign_crew_off(incoming.assignment_id, routes_agents.SignOffIn(confirmed=True), db=db, current_user=actor),
        lambda: routes_agents._resolve_report_call(db, actor, vessel.id, call.id),
    ):
        with pytest.raises(HTTPException) as denied:
            operation()
        assert denied.value.status_code == 403
    assert routes.transfers(Response(), offset=0, limit=50, db=db, actor=actor) == []
    assert routes_agents.get_dashboard_data(db=db, current_user=actor).active_vessels == []
    assert db.query(CrewMovementEvent).count() == 0


def test_signon_api_reuse_flag_uses_passport_and_nationality(context):
    from app.api.v1 import routes_agents
    db, actor, provider_user, provider, vessel, call, driver = context
    def submit(nationality):
        return routes_agents.sign_crew_on(routes_agents.SignOnIn(confirmed=True,
            vessel_id=vessel.id, crew_name="Crew", passport_number="P7654321",
            nationality=nationality, rank="able_seaman"), db=db, current_user=actor)
    indian = submit("IN")
    filipino = submit("PH")
    retry = submit("PH")
    assert indian.reference != filipino.reference
    assert indian.reused_existing is False
    assert filipino.reused_existing is False
    assert retry.reference == filipino.reference
    assert retry.reused_existing is True


def test_mixed_roster_enforces_movement_and_group_eligibility(context):
    from app.api.v1 import routes_agents
    db, actor, _, provider, vessel, call, _ = context

    def plan(name, passport):
        return routes.prepare_passenger(routes.PrepareIn(vessel_id=vessel.id, crew_name=name,
            passport_number=passport, nationality="IN", rank="able_seaman"), db=db, actor=actor)

    pending = plan("Suresh", "P7654321")
    assert plan("Suresh", "P7654321").reference == pending.reference
    joining = plan("Second", "P7654322")
    manifest = CrewAssignment(vessel_call_id=call.id, crew_name="Ramesh", source="MANIFEST",
                              passport_number="P7654323", nationality="IN")
    db.add(manifest)
    db.commit()

    def confirm(person, action):
        return routes.confirm_movement(person, routes.ConfirmIn(action=action, confirmed=True), db=db, actor=actor)

    def book(kind, *ids):
        return routes.create(routes.TransferIn(vessel_call_id=call.id, provider_id=provider.id,
            assignment_ids=list(ids), movement_type=kind, trip_direction="OUTBOUND" if kind == "TRANSFER" else None, pickup="Gate", destination="Airport",
            travel_at=datetime.now(timezone.utc) + timedelta(hours=1)), db=db, actor=actor)

    departed = plan("Kumar", "P7654324")
    confirm(departed.assignment_id, "SIGN_ON")
    confirm(departed.assignment_id, "SIGN_OFF")
    with pytest.raises(HTTPException) as error:
        confirm(pending.assignment_id, "SIGN_OFF")
    assert error.value.status_code == 422
    with pytest.raises(HTTPException):
        routes_agents.sign_crew_off(pending.assignment_id, routes_agents.SignOffIn(confirmed=True), db=db, current_user=actor)
    with pytest.raises(HTTPException):
        confirm(manifest.id, "SIGN_ON")
    for kind, ids in [
        ("SIGN_ON", [pending.assignment_id, manifest.id]),
        ("SIGN_OFF", [manifest.id, pending.assignment_id]),
        ("TRANSFER", [manifest.id, pending.assignment_id]),
        ("TRANSFER", [departed.assignment_id]),
    ]:
        with pytest.raises(HTTPException) as error:
            book(kind, *ids)
        assert error.value.status_code == 422
    assert db.query(AgencyTransfer).count() == 0
    assert db.query(CrewMovementEvent).count() == 2
    book("SIGN_ON", pending.assignment_id, joining.assignment_id)
    assert confirm(joining.assignment_id, "SIGN_ON").reference == joining.reference
    book("TRANSFER", manifest.id, joining.assignment_id)
    book("SIGN_OFF", manifest.id, joining.assignment_id)
    assert manifest.signed_on_at is None
    assert confirm(manifest.id, "SIGN_OFF").ended_at
    with pytest.raises(HTTPException):
        book("SIGN_OFF", manifest.id)


def test_incomplete_departure_cannot_gain_a_later_sign_on(context):
    from app.api.v1 import routes_agents
    db, agent, _, _, vessel, call, _ = context
    fields = dict(crew_name="Legacy departure", passport_number="P7654345", nationality="IN", rank="oiler")
    old = CrewAssignment(vessel_call_id=call.id, source="SIGN_ON",
                         signed_off_at=datetime.now(timezone.utc), **fields)
    db.add(old)
    db.commit()
    with pytest.raises(HTTPException) as denied:
        routes.confirm_movement(old.id, routes.ConfirmIn(action="SIGN_ON", confirmed=True), db=db, actor=agent)
    assert denied.value.status_code == 409
    with pytest.raises(HTTPException):
        routes_agents.sign_crew_on(routes_agents.SignOnIn(confirmed=True, vessel_id=vessel.id, **fields), db=db, current_user=agent)
    assert old.signed_on_at is None
    assert db.query(CrewMovementEvent).count() == 0


def test_profile_access_only_during_membership(context):
    from app.services.historical_context import active_assignment_for_profile, eligible_assignments_for_profile
    db, actor, _, _, vessel, call, _ = context
    user = User(email="crew@example.test", role="crew", hashed_password="x")
    db.add(user)
    db.flush()
    profile = CrewProfile(user_id=user.id, full_name="Joining", nationality="IN", rank="oiler",
                          passport_number="P7654341")
    db.add(profile)
    db.commit()
    pending = routes.prepare_passenger(routes.PrepareIn(vessel_id=vessel.id, crew_name="Joining",
        passport_number=profile.passport_number, nationality="IN", rank="oiler"), db=db, actor=actor)
    membership = db.get(CrewAssignment, pending.assignment_id)
    assert membership.crew_profile_id == profile.id
    assert active_assignment_for_profile(db, profile) is None
    # Founder rule (22 Dec 2026): planned crew are resolved before sign-on, never counted onboard.
    assert eligible_assignments_for_profile(db, profile) == [membership]
    routes.confirm_movement(membership.id, routes.ConfirmIn(action="SIGN_ON", confirmed=True), db=db, actor=actor)
    assert eligible_assignments_for_profile(db, profile) == [membership]
    routes.confirm_movement(membership.id, routes.ConfirmIn(action="SIGN_OFF", confirmed=True), db=db, actor=actor)
    assert eligible_assignments_for_profile(db, profile) == []


def test_onboard_transport_and_prebooked_airport_after_signoff(context):
    db, actor, provider_user, provider, vessel, call, driver = context
    row = CrewAssignment(vessel_call_id=call.id, crew_name="Manifest crew", source="MANIFEST")
    db.add(row)
    db.commit()

    def offer(kind, destination):
        return routes.create(routes.TransferIn(vessel_call_id=call.id, provider_id=provider.id,
            assignment_ids=[row.id], movement_type=kind, trip_direction="OUTBOUND" if kind == "TRANSFER" else None, pickup="Port gate", destination=destination,
            travel_at=datetime.now(timezone.utc) + timedelta(hours=1)), db=db, actor=actor)

    for destination in ("Medical clinic", "Shore leave centre"):
        assert offer("TRANSFER", destination)["destination"] == destination
    assert db.query(CrewMovementEvent).count() == 0
    trip = offer("SIGN_OFF", "Airport")
    routes.confirm_movement(row.id, routes.ConfirmIn(action="SIGN_OFF", confirmed=True), db=db, actor=actor)
    with pytest.raises(HTTPException) as error:
        offer("SIGN_OFF", "Airport")
    assert error.value.status_code == 422
    routes.action(trip["id"], routes.ActionIn(action="accept"), db=db, actor=provider_user)
    assigned = routes.action(trip["id"], routes.ActionIn(action="assign", driver_id=driver.id),
                             db=db, actor=provider_user)
    for action in ("start", "complete"):
        routes.public_action(routes.DriverAction(action=action), Response(), assigned["driver_token"], db)
    assert db.get(AgencyTransfer, trip["id"]).status == "COMPLETED"
    assert row.movement_status == "SIGNED_OFF"
    assert db.query(CrewMovementEvent).one().action == "SIGN_OFF"


def test_manifest_and_signon_roster_counts_and_onward_access(context):
    from app.api.v1 import routes_vessels, routes_agents
    from app.db.models.vessel_crew import VesselCrew
    from app.services.historical_context import assignment_for_manifest
    db, agent, _, provider, vessel, call, _ = context
    manifest = VesselCrew(vessel_id=vessel.id, name="From manifest", rank="oiler",
                          nationality="IN", passport_number="P8833001", shore_pass_eligible=True)
    db.add(manifest)
    db.flush()
    onboard = assignment_for_manifest(db, vessel, manifest)
    db.commit()
    ref = onboard.public_ref
    arrival = routes.prepare_passenger(routes.PrepareIn(vessel_id=vessel.id, crew_name="Joining",
        passport_number="P8833002", nationality="IN", rank="oiler"), db=db, actor=agent)

    def roster():
        return routes_vessels.get_crew_manifest(vessel.id, current_user=agent, db=db)

    def book(*ids):
        return routes.create(routes.TransferIn(vessel_call_id=call.id, provider_id=provider.id,
            assignment_ids=list(ids), movement_type="ONWARD", pickup="Port gate", destination="Airport",
            travel_at=datetime.now(timezone.utc)+timedelta(hours=3)), db=db, actor=agent)

    assert [c.reference for c in roster()] == [ref]
    assert vessel.total_crew == vessel.eligible_crew_count == 1
    with pytest.raises(HTTPException):
        book(onboard.id)
    routes.confirm_movement(arrival.assignment_id, routes.ConfirmIn(action="SIGN_ON", confirmed=True), db=db, actor=agent)
    assert vessel.crew_count == vessel.total_crew == len(roster()) == 2
    assert roster()[1].id is None and roster()[1].reference == arrival.reference
    departure = routes.confirm_movement(onboard.id, routes.ConfirmIn(action="SIGN_OFF", confirmed=True), db=db, actor=agent)
    assert vessel.crew_count == vessel.total_crew == len(roster()) == 1
    assert vessel.eligible_crew_count == 0
    assert roster()[0].reference == arrival.reference
    with pytest.raises(HTTPException):
        book(onboard.id, arrival.assignment_id)
    assert book(onboard.id)["movement_type"] == "ONWARD"
    assert onboard.movement_status == "SIGNED_OFF"
    assert db.query(CrewMovementEvent).count() == 2
    assert db.query(AgencyTransfer).count() == 1
    routes_agents.correct_mistaken_crew_sign_off(onboard.id, routes_agents.MistakenSignOffCorrectionIn(
        expected_signed_off_at=departure.signed_off_at, reason="Mistaken roster selection", evidence_reference="case-332"),
        db=db, current_user=agent)
    assert vessel.crew_count == vessel.total_crew == len(roster()) == 2
    assert roster()[0].reference == ref and roster()[0].id == manifest.id
    with pytest.raises(HTTPException):
        book(onboard.id)
    routes.confirm_movement(onboard.id, routes.ConfirmIn(action="SIGN_OFF", confirmed=True), db=db, actor=agent)
    routes.prepare_passenger(routes.PrepareIn(vessel_id=vessel.id, crew_name=manifest.name,
        passport_number=manifest.passport_number, nationality="IN", rank="oiler"), db=db, actor=agent)
    with pytest.raises(HTTPException):
        book(onboard.id)


def test_onward_rejects_unverified_signoff_and_other_passengers(context):
    db, agent, _, provider, _, call, _ = context
    moment = datetime.now(timezone.utc)
    row = CrewAssignment(vessel_call_id=call.id, crew_name="Unverified", source="SIGN_ON",
                         signed_off_at=moment, ended_at=moment)
    db.add(row)
    db.commit()
    fields = dict(vessel_call_id=call.id, provider_id=provider.id, movement_type="ONWARD",
                  pickup="Gate", destination="Airport", travel_at=moment + timedelta(hours=1))
    with pytest.raises(ValidationError):
        routes.TransferIn(**fields, passenger_kind="OTHER", passenger_count=1)
    with pytest.raises(HTTPException) as error:
        routes.create(routes.TransferIn(**fields, assignment_ids=[row.id]), db=db, actor=agent)
    assert error.value.status_code == 422
    assert db.query(AgencyTransfer).count() == 0


def test_transfer_pages_are_scoped_to_the_selected_call_before_limiting(context):
    db, actor, provider_user, provider, _, call, _ = context
    other = VesselCall(vessel_name="Second vessel", agency_id=call.agency_id,
                       port_id=call.port_id, port_name=call.port_name, status="ARRIVED")
    db.add(other)
    db.flush()
    trips = [
        AgencyTransfer(agency_id=call.agency_id, provider_id=provider.id, vessel_call_id=target.id,
                       assignment_ids=[], passenger_count=1, movement_type="TRANSFER",
                       pickup="Pier", destination="Gate", travel_at=datetime.now(timezone.utc),
                       created_by_user_id=actor.id)
        for target in (call, call, other)
    ]
    db.add_all(trips)
    db.commit()
    for viewer in (actor, provider_user):
        for offset in (0, 1):
            response = Response()
            page = routes.transfers(response, offset=offset, limit=1, vessel_call_id=call.id,
                                    db=db, actor=viewer)
            assert [row["id"] for row in page] == [trips[1 - offset].id]
            assert response.headers["X-Result-Truncated"] == ("true" if offset == 0 else "false")
