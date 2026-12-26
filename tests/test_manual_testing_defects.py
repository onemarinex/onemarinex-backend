"""Founder rules from the 22 Dec 2026 manual test, sections 5 to 8 (scenario numbers in names)."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException, Response
from pydantic import ValidationError

from test_crew_management_workflows import context  # noqa: F401  (shared fixture)
from app.api.v1 import routes_agency_transfers as transfers, routes_crew, routes_superadmin, routes_vessels
from app.db.models.agency_transfer import AgencyTransfer, CrewMovementEvent
from app.db.models.agent_profile import AgentProfile
from app.db.models.cab_booking import CabBooking
from app.db.models.crew_assignment import CrewAssignment
from app.db.models.crew_identity_conflict import CrewIdentityConflictRecord
from app.db.models.crew_profile import CrewProfile
from app.db.models.port import Port
from app.db.models.shipping_company import CompanyAuditEvent
from app.db.models.shore_pass import ShorePass
from app.db.models.user import User
from app.db.models.vessel import Vessel
from app.db.models.vessel_call import VesselCall, VesselCallActual
from app.services.vessel_lifecycle import effective_vessel_status

PASSPORT = "P7654209"


def utc(**delta):
    return datetime.now(timezone.utc) + timedelta(**delta)


class World:
    def __init__(self, ctx):
        self.db, self.agent, self.provider_user, self.provider, self.vessel, self.call, self.driver = ctx
        self.vessel.agency_name, self.vessel.shore_pass_valid_upto = "Agency", utc(days=5)
        self.crew = User(email="crew@test.example", role="crew", hashed_password="x")
        self.admin = User(email="admin@test.example", role="superadmin", hashed_password="x")
        self.db.add_all([self.crew, self.admin])
        self.db.flush()
        self.profile = CrewProfile(user_id=self.crew.id, full_name="Test Crew", nationality="IN",
                                   rank="oiler", passport_number=PASSPORT)
        self.db.add(self.profile)
        self.db.commit()

    def ship(self, name, *, agency="Agency", agent=None, **call):
        owner = agent or self.agent
        ship = Vessel(agent_id=owner.id if agency != "Other" else None, name=name, vessel_type="Cargo", status="Active",
                      agency_name=agency, imo_number=str(9100000 + self.db.query(Vessel).count()),
                      shore_pass_valid_upto=utc(days=5))
        self.db.add(ship)
        self.db.flush()
        profile = self.db.query(AgentProfile).filter_by(user_id=owner.id).first()
        self.db.add(VesselCall(**{**dict(vessel_id=ship.id, vessel_name=name, port_id=self.call.port_id,
            agency_id=profile.id if agency != "Other" else None, agency_name=agency, port_name=self.call.port_name,
            port_timezone="Asia/Kolkata", status="ARRIVED", started_at=utc(hours=-1)), **call}))
        self.db.commit()
        return ship

    def select(self, ship):
        self.profile.selected_vessel_id, self.profile.vessel = ship.id, ship.name
        self.db.commit()

    def view(self):
        return routes_crew.get_crew_profile(db=self.db, current_user=self.crew)

    def add(self, passport=PASSPORT, ship=None, **extra):
        return routes_vessels.add_crew_member((ship or self.vessel).id, routes_vessels.CrewMemberIn(
            name="Test Crew", rank="oiler", nationality="IN", passport_number=passport, **extra),
            current_user=self.agent, db=self.db)

    def incoming(self, passport=PASSPORT):
        return transfers.prepare_passenger(transfers.PrepareIn(vessel_id=self.vessel.id, crew_name="Test Crew",
            passport_number=passport, nationality="IN", rank="oiler"), db=self.db, actor=self.agent)

    def confirm(self, assignment_id, action):
        return transfers.confirm_movement(assignment_id, transfers.ConfirmIn(action=action, confirmed=True),
                                          db=self.db, actor=self.agent)

    def edit(self, member, actor=None, **fields):
        body, actor = routes_vessels.CrewMemberUpdate(**fields), actor or self.agent
        if member.id is None:
            return routes_vessels.update_assigned_crew(self.vessel.id, member.assignment_id, body, current_user=actor, db=self.db)
        return routes_vessels.update_crew_member(self.vessel.id, member.id, body, current_user=actor, db=self.db)

    def roster(self):
        return routes_vessels.get_crew_manifest(self.vessel.id, current_user=self.agent, db=self.db)

    def row(self, assignment_id):
        return self.db.get(CrewAssignment, assignment_id)

    def may_book(self, assignment_id):
        return routes_crew._require_booking_entitlement(self.db, self.row(assignment_id), refresh=True)


@pytest.fixture
def world(context):  # noqa: F811
    return World(context)


def test_01_04_partnered_selection_waits_and_shows_no_history(world):
    world.select(world.vessel)
    view = world.view()
    assert (view.vessel, view.shore_leave_status, view.cab_booking_locked) == ("Fixture ship", "PENDING", True)
    assert view.last_agent_assigned_vessel is None


def test_02_agent_assignment_wins_over_the_selected_vessel(world):
    world.select(world.ship("Chosen ship"))
    member = world.add(shore_pass_eligible=True)
    view = world.view()
    assert (view.vessel, view.hpid, view.vessel_context) == ("Fixture ship", member.reference, "current")
    assert view.shore_leave_status == "ELIGIBLE" and not view.cab_booking_locked


def test_03_waiting_crew_see_the_last_agent_vessel_never_a_self_selected_one(world):
    first = world.add(shore_pass_eligible=True)
    world.confirm(first.assignment_id, "SIGN_OFF")
    chosen = world.ship("Chosen ship")
    own = world.ship("Self-selected ship", agency="Other")
    call = world.db.query(VesselCall).filter_by(vessel_id=own.id).one()
    world.db.add(CrewAssignment(vessel_call_id=call.id, crew_profile_id=world.profile.id, crew_name="Test Crew",
                                source="SELF_SELECTED", ended_at=utc(hours=1)))
    world.select(chosen)
    view = world.view()
    assert (view.vessel, view.shore_leave_status) == ("Chosen ship", "PENDING")
    assert view.last_agent_assigned_vessel == "Fixture ship"


def test_05_non_partnered_vessel_has_no_card_and_can_book(world):
    world.select(world.ship("Independent ship", agency="Other"))
    view = world.view()
    assert (view.vessel, view.shore_leave_status, view.cab_booking_locked) == ("Independent ship", None, False)
    assert view.last_agent_assigned_vessel is None


@pytest.mark.parametrize("agency", ["Agency", "Other"])
@pytest.mark.parametrize("window", [
    {"status": "ACTIVE", "eta": utc(hours=3), "etd": utc(hours=30)},
    {"status": "ACTIVE", "eta": utc(hours=-30), "etd": utc(hours=-3)},
])
def test_06_no_active_port_call_outside_the_window(world, agency, window):
    first = world.add(shore_pass_eligible=True)
    world.confirm(first.assignment_id, "SIGN_OFF")
    world.select(world.ship("Chosen ship", agency=agency, **window))
    view = world.view()
    assert view.shore_leave_status == "NO_ACTIVE_CALL" and view.cab_booking_locked
    assert view.last_agent_assigned_vessel == ("Fixture ship" if agency == "Agency" else None)


def test_07_08_13_15_incoming_crew_follow_the_agents_eligibility(world):
    pending = world.incoming()
    assert world.view().shore_leave_status == "NOT_ELIGIBLE"
    with pytest.raises(HTTPException):
        world.may_book(pending.assignment_id)
    assert world.roster() == []
    member = routes_vessels.CrewMemberOut(id=None, assignment_id=pending.assignment_id, name="Test Crew", rank="oiler",
                                          nationality="IN", status="Mapped", shore_pass_eligible=False)
    world.edit(member, shore_pass_eligible=True, rank="captain")
    view = world.view()
    assert view.shore_leave_status == "ELIGIBLE" and not view.cab_booking_locked
    assert world.may_book(pending.assignment_id).eligible
    row = world.row(pending.assignment_id)
    # Eligibility and booking never confirm boarding, and never add the person to the onboard list.
    assert (row.movement_status, row.rank, row.vessel_crew_id) == ("INCOMING", "captain", None)
    assert world.db.query(CrewMovementEvent).count() == 0

    world.confirm(pending.assignment_id, "SIGN_ON")
    signed_on = world.roster()[0]
    assert signed_on.id is None
    edited = world.edit(signed_on, name="Corrected Name", shore_pass_eligible=False)
    assert edited.id and edited.assignment_id == pending.assignment_id and edited.reference == pending.reference
    assert [(m.name, m.assignment_id, m.shore_pass_eligible) for m in world.roster()] == [
        ("Corrected Name", pending.assignment_id, False)]
    assert world.vessel.total_crew == 1 and world.view().shore_leave_status == "NOT_ELIGIBLE"


def test_09_11_12_sign_off_then_add_back_on_the_same_call(world):
    first = world.add(shore_pass_eligible=True)
    world.select(world.vessel)
    world.confirm(first.assignment_id, "SIGN_OFF")
    old = world.row(first.assignment_id)
    signed_off_at, reference = old.signed_off_at, old.public_ref
    assert world.roster() == [] and old.ended_at is not None
    view = world.view()
    assert (view.shore_leave_status, view.last_agent_assigned_vessel) == ("NO_ACTIVE_CALL", "Fixture ship")
    with pytest.raises(HTTPException):
        world.may_book(first.assignment_id)

    with pytest.raises(HTTPException) as refused:
        world.add()
    assert refused.value.status_code == 409 and refused.value.detail["code"] == "SIGNED_OFF_ON_CALL"
    world.db.rollback()

    again = world.add(rejoin=True)
    new = world.row(again.assignment_id)
    assert again.assignment_id != first.assignment_id and new.public_ref != reference
    assert new.crew_profile_id == world.profile.id and new.signed_on_at is not None
    assert new.shore_pass_eligible and world.view().hpid == new.public_ref
    old = world.row(first.assignment_id)
    assert (old.signed_off_at, old.public_ref) == (signed_off_at, reference)
    assert [e.action for e in world.db.query(CrewMovementEvent).order_by(CrewMovementEvent.id)] == ["SIGN_OFF", "SIGN_ON"]
    assert len(world.roster()) == 1


@pytest.mark.parametrize("ended", ["expired", "revoked"])
def test_13_expired_or_revoked_eligibility_is_not_inherited(world, ended):
    first = world.add(shore_pass_eligible=True)
    if ended == "expired":
        world.vessel.shore_pass_valid_upto = utc(hours=-1)
    else:
        world.db.query(ShorePass).filter_by(crew_assignment_id=first.assignment_id).update({"status": "revoked"})
    world.db.commit()
    world.confirm(first.assignment_id, "SIGN_OFF")
    assert not world.row(world.add(rejoin=True).assignment_id).shore_pass_eligible


def test_10_adding_an_active_person_again_creates_no_second_assignment(world):
    first = world.add(shore_pass_eligible=True)
    again = world.add()
    assert not first.already_active and again.already_active
    assert again.assignment_id == first.assignment_id and again.shore_pass_eligible
    assert world.db.query(CrewAssignment).count() == 1


def test_14_passport_edit_links_the_assignment_and_keeps_its_reference(world):
    member = world.add(passport="P7654208")
    assert member.status == "Pending"
    edited = world.edit(member, passport_number=PASSPORT)
    row = world.row(member.assignment_id)
    assert (edited.status, edited.assignment_id, edited.reference) == ("Mapped", member.assignment_id, member.reference)
    assert (row.passport_number, row.crew_profile_id) == (PASSPORT, world.profile.id)
    assert world.db.query(CompanyAuditEvent).filter_by(action="CREW_IDENTITY_CORRECTED").count() == 1


def test_14_saving_again_repairs_a_row_an_older_edit_left_behind(world):
    member = world.add(passport="P7654208")
    from app.db.models.vessel_crew import VesselCrew
    world.db.get(VesselCrew, member.id).passport_number = PASSPORT
    world.db.commit()
    assert world.edit(member, passport_number=PASSPORT).status == "Mapped"
    assert world.row(member.assignment_id).passport_number == PASSPORT


def test_14_conflicting_passport_edits_are_refused_without_changes(world):
    linked = world.add()
    other = world.add(passport="P1112223")
    with pytest.raises(HTTPException) as duplicate:
        world.edit(other, passport_number=PASSPORT)
    assert duplicate.value.status_code == 409 and "already on this vessel" in duplicate.value.detail
    world.db.rollback()
    with pytest.raises(HTTPException) as mismatch:
        world.edit(linked, passport_number="P9998887")
    assert mismatch.value.status_code == 409 and "review" in mismatch.value.detail
    world.db.rollback()
    assert world.db.query(CrewIdentityConflictRecord).count() == 1
    assert {r.passport_number for r in world.db.query(CrewAssignment)} == {PASSPORT, "P1112223"}


def test_16_different_agencies_are_flagged_and_never_chosen_silently(world):
    world.add(shore_pass_eligible=True)
    assert routes_superadmin.list_assignment_conflicts(db=world.db, current_user=world.admin)["total"] == 0
    rival = User(email="rival@test.example", role="agent", hashed_password="x")
    world.db.add(rival)
    world.db.flush()
    world.db.add(AgentProfile(user_id=rival.id, agency_name="Rival", location="Mumbai",
                              assigned_port=world.db.query(Port).first().code))
    world.db.commit()
    ship = world.ship("Rival ship", agency="Rival", agent=rival)
    call = world.db.query(VesselCall).filter_by(vessel_id=ship.id).one()
    world.db.add(CrewAssignment(vessel_call_id=call.id, crew_profile_id=world.profile.id, crew_name="Test Crew",
                                source="MANIFEST", shore_pass_eligible=True))
    world.db.commit()
    found = routes_superadmin.list_assignment_conflicts(db=world.db, current_user=world.admin)
    assert found["total"] == 1
    assert {a["agency_name"] or "Agency" for a in found["items"][0]["assignments"]} == {"Agency", "Rival"}
    with pytest.raises(HTTPException) as unresolved:
        world.view()
    assert unresolved.value.status_code == 409
    with pytest.raises(HTTPException) as denied:
        routes_superadmin.list_assignment_conflicts(db=world.db, current_user=world.agent)
    assert denied.value.status_code == 403


@pytest.mark.parametrize("change", ["revoked", "expired"])
def test_17_final_check_blocks_eligibility_lost_during_booking(world, change):
    member = world.add(shore_pass_eligible=True)
    assert world.may_book(member.assignment_id).eligible
    if change == "revoked":
        world.edit(member, shore_pass_eligible=False)
    else:
        world.vessel.shore_pass_valid_upto = utc(minutes=-1)
        world.db.commit()
    with pytest.raises(HTTPException) as blocked:
        world.may_book(member.assignment_id)
    assert blocked.value.status_code == 409


def test_18_another_agency_cannot_edit_or_add_back(world):
    member = world.add()
    pending = world.incoming(passport="P5554443")
    stranger = User(email="stranger@test.example", role="agent", hashed_password="x")
    world.db.add(stranger)
    world.db.commit()
    for target in (member, routes_vessels.CrewMemberOut(id=None, assignment_id=pending.assignment_id, name="x", rank="x",
                                                        nationality="IN", status="Pending", shore_pass_eligible=False)):
        with pytest.raises(HTTPException) as denied:
            world.edit(target, actor=stranger, shore_pass_eligible=True)
        assert denied.value.status_code == 404


def test_arrived_vessel_is_departing_from_five_hours_before_etd(world):
    call, ship = world.call, world.vessel
    for etd, expected in ((utc(hours=6), "Active"), (utc(hours=4), "Departing"), (utc(hours=-1), "Departing")):
        ship.etd = call.etd = etd
        world.db.commit()
        assert effective_vessel_status(ship) == expected
        assert world.db.query(Vessel.id).filter(
            Vessel.id == ship.id, _status_sql(world.db) == expected).count() == 1


def test_arrived_call_stays_active_past_etd_until_the_agent_records_departure(world):
    db, call, ship = world.db, world.call, world.vessel
    ship.etd = call.etd = utc(hours=-3)
    db.add(VesselCallActual(call_id=call.id, event="ATA", occurred_at=utc(hours=-9), actor_id=world.admin.id,
                            evidence_reference="log-1"))
    call.started_at = utc(hours=-9)
    db.commit()
    member = world.add(shore_pass_eligible=True)
    assert world.view().shore_leave_status == "ELIGIBLE" and world.may_book(member.assignment_id).eligible

    def sail(actor, revision=1):
        return routes_vessels.record_departure(ship.id, routes_vessels.DepartureIn(
            occurred_at=utc(minutes=-5), evidence_reference="log-2", expected_revision=revision), current_user=actor, db=db)

    stranger = User(email="other-agent@test.example", role="agent", hashed_password="x")
    db.add(stranger)
    db.commit()
    for actor, code in ((stranger, 404), (world.crew, 403)):
        with pytest.raises(HTTPException) as denied:
            sail(actor)
        assert denied.value.status_code == code
    with pytest.raises(HTTPException) as stale:
        sail(world.agent, revision=0)
    assert stale.value.status_code == 409
    assert world.view().shore_leave_status == "ELIGIBLE"
    assert sail(world.agent)["event"] == "ATD"
    db.expire_all()
    assert (call.status, effective_vessel_status(ship)) == ("SAILED", "Departed")
    assert world.view().cab_booking_locked
    with pytest.raises(HTTPException):
        world.may_book(member.assignment_id)


def _status_sql(db):
    from app.services.superadmin_vessel_search import display_status_expression
    return display_status_expression()


def test_movement_needs_an_explicit_confirmation():
    for body in ({"action": "SIGN_OFF"}, {"action": "SIGN_OFF", "confirmed": False}):
        with pytest.raises(ValidationError):
            transfers.ConfirmIn(**body)


def test_agency_trip_is_one_record_seen_by_agent_and_super_admin(world):
    db, member = world.db, world.add()
    trip = transfers.create(transfers.TransferIn(vessel_call_id=world.call.id, provider_id=world.provider.id,
        assignment_ids=[member.assignment_id], movement_type="TRANSFER", trip_direction="OUTBOUND", pickup="Port gate", destination="Restaurant",
        travel_at=utc(hours=1)), db=db, actor=world.agent)

    def seen(group, actor):
        return transfers.transfers(Response(), 0, 50, db=db, actor=actor, vessel_call_id=None, vessel_id=None,
                                   group=group, port_id=None)

    def only_in(group):
        for actor in (world.agent, world.admin):
            for name in ("requested", "ongoing", "completed"):
                assert [t["id"] for t in seen(name, actor)] == ([trip["id"]] if name == group else [])
        return seen(group, world.admin)[0]

    row = only_in("requested")
    assert (row["reference"], row["trip_type"], row["vessel_name"], row["provider_name"], row["link_status"]) == (
        f"AT-{trip['id']}", "Crew Transfer", "Fixture ship", "Provider", "Not issued")
    assert [p["name"] for p in row["passengers"]] == ["Test Crew"]
    transfers.action(trip["id"], transfers.ActionIn(action="accept"), db=db, actor=world.provider_user)
    token = transfers.action(trip["id"], transfers.ActionIn(action="assign", driver_id=world.driver.id),
                             db=db, actor=world.provider_user)["driver_token"]
    assert only_in("requested")["link_status"] == "Active"

    def drive(**body):
        return transfers.public_action(transfers.DriverAction(**body), Response(), token, db)

    with pytest.raises(HTTPException) as early:
        drive(action="complete")
    assert early.value.status_code == 409
    drive(action="start", latitude=17.7, longitude=83.3)
    assert only_in("ongoing")["started_at"]
    stop = drive(action="add_stop", name="Pharmacy", address="Main road", is_welfare_facility=False)["itinerary"][1]
    assert (stop["name"], stop["reached"]) == ("Pharmacy", False)
    drive(action="reach_stop", stop_id=stop["id"], latitude=17.71, longitude=83.31)
    drive(action="reach_stop", stop_id=stop["id"])
    with pytest.raises(HTTPException) as unknown:
        drive(action="reach_stop", stop_id="stop-unknown")
    assert unknown.value.status_code == 404
    page = drive(action="complete")
    # The driver link needs no sign-in, so it never says who is travelling.
    assert page["passenger_count"] == 1
    assert not any(secret in str(page) for secret in (PASSPORT, "Test Crew", member.reference))
    row = only_in("completed")
    assert [(s["type"], s["reached"]) for s in row["itinerary"]] == [("pickup", True), ("stop", True), ("drop", True)]
    assert row["itinerary"][1]["reached_location"] == {"lat": 17.71, "lng": 83.31}
    assert row["completed_at"] and row["link_status"] == "Closed after completion"
    # One trip record, no cab booking, and no movement recorded from transport.
    assert db.query(AgencyTransfer).count() == 1 and db.query(CabBooking).count() == 0
    assert db.query(CrewMovementEvent).count() == 0
    assert "passengers" not in seen("completed", world.provider_user)[0]
