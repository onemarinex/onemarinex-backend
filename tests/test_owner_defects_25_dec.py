"""The owner's 25 Dec 2026 defect list (item numbers in names)."""
from datetime import datetime, timedelta, timezone
from io import BytesIO

import jwt
import pytest
from fastapi import HTTPException, Response
from openpyxl import Workbook

from test_crew_management_workflows import context  # noqa: F401  (shared fixture)
from test_manual_testing_defects import world  # noqa: F401
from app.api.v1 import (
    routes_agency_transfers as transfers, routes_aggregators, routes_crew, routes_superadmin, routes_vessels,
)
from app.core.config import settings
from app.db.models.agency_transfer import AgencyTransferEvent
from app.db.models.cab_booking import CabBooking
from app.db.models.port import Port
from app.db.models.vessel import Vessel
from app.db.models.vessel_call import VesselCall
from app.services import crew_manifest
from app.services.booking_service import get_dashboard_metrics
from app.services.chat_eligibility import chat_access

NOW = datetime.now(timezone.utc)


def test_04_a_port_shows_every_vessel_and_no_other_ports(world):
    db = world.db
    other = Port(name="Kochi", code="port_kochi", is_active=True, crew_visible=True)
    db.add(other)
    db.flush()
    for i in range(120):
        ship = Vessel(name=f"Bulk {i:03}", imo_number=str(9200000 + i), vessel_type="Bulk", status="Active")
        db.add(ship)
        db.flush()
        away = i % 6 == 0
        db.add(VesselCall(vessel_id=ship.id, vessel_name=ship.name, port_id=other.id if away else world.call.port_id,
                          port_name=other.code if away else world.call.port_name, status="ARRIVED", started_at=NOW))
    db.commit()
    names = [row["name"] if isinstance(row, dict) else row.name for row in
             routes_vessels.get_public_vessels(port_id=world.call.port_id, current_user=world.crew, db=db)]
    assert len([n for n in names if n.startswith("Bulk")]) == 100
    assert "Bulk 000" not in names and names == sorted(names, key=str.lower)


def crew_list(rows):
    book = Workbook()
    for row in rows:
        book.active.append(row)
    out = BytesIO()
    book.save(out)
    return crew_manifest.parse_manifest(out.getvalue(), "crew.xlsx")


def test_05_imo_crew_list_reads_people_not_ship_details():
    parsed = crew_list([
        ["IMO CREW LIST"], ["1.1 Name of ship", "MV FIXTURE", None, "1.2 IMO number", "9000013"],
        ["3. Date of arrival", "2026-12-20", None, "4. Flag State of ship", "Panama"], [],
        ["No.", "Family name", "Given names", "Rank or rating", "Nationality", "Date and place of birth",
         "Nature of identity document", "Number of identity document"],
        [1, "SINGH", "POORAN", "Master", "Indian", "1980-01-01", "Passport", "P1000001"],
        [2, "REYES", "MARK ANTHONY", "AB", "Filipino", "1985-02-02", "Passport", "P1000002"],
        [3, "KOVAL", "IVAN", "Oiler", "Ukrainian", "1990-03-03", "Passport", "P1000003"],
        [4, "DAS", "ROHIT", "Cook", "Indian", "1991-04-04", "Passport", "P1000004"],
        [5], [6], [], ["12. Date and signature by master, authorized agent or officer"], ["Capt. P Singh", "2026-12-20"],
    ])
    assert [(c.name, c.passport_number) for c in parsed.crew] == [
        ("POORAN SINGH", "P1000001"), ("MARK ANTHONY REYES", "P1000002"), ("IVAN KOVAL", "P1000003"), ("ROHIT DAS", "P1000004")]
    assert crew_manifest.manifest_problems(parsed.crew) == []


def trip(world):
    member = world.add()
    row = transfers.create(transfers.TransferIn(vessel_call_id=world.call.id, provider_id=world.provider.id,
        assignment_ids=[member.assignment_id], movement_type="TRANSFER", trip_direction="OUTBOUND", pickup="Gate", destination="Clinic",
        travel_at=NOW + timedelta(hours=1)), db=world.db, actor=world.agent)
    transfers.action(row["id"], transfers.ActionIn(action="accept"), db=world.db, actor=world.provider_user)
    token = transfers.action(row["id"], transfers.ActionIn(action="assign", driver_id=world.driver.id),
                             db=world.db, actor=world.provider_user)["driver_token"]
    return row["id"], token


def drive(world, token, **body):
    return transfers.public_action(transfers.DriverAction(**body), Response(), token, world.db)


def test_07_destination_is_marked_reached_and_keeps_its_time(world):
    _, token = trip(world)
    drive(world, token, action="start")
    reached = drive(world, token, action="reach_stop", stop_id="destination")
    assert reached["status"] == "ON_TRIP" and reached["itinerary"][-1]["reached"]
    done = drive(world, token, action="complete")
    assert done["itinerary"][-1]["reached_at"] == reached["itinerary"][-1]["reached_at"]


def test_08_super_admin_opens_the_trip_and_the_driver_link_still_works(world):
    trip_id, token = trip(world)
    for actor in (world.agent, world.provider_user):
        with pytest.raises(HTTPException) as denied:
            transfers.open_driver_link(trip_id, Response(), world.db, actor)
        assert denied.value.status_code == 403
    admin = transfers.open_driver_link(trip_id, Response(), world.db, world.admin)["token"]
    assert transfers.public_trip(Response(), admin, world.db)["id"] == trip_id
    drive(world, admin, action="start")
    event = world.db.query(AgencyTransferEvent).filter_by(action="start").one()
    assert (event.actor_user_id, event.actor_driver_id) == (world.admin.id, None)
    assert transfers.public_trip(Response(), token, world.db)["status"] == "ON_TRIP"

    claims = {"sub": str(trip_id), "actor": world.admin.id, "aud": "agency-transfer-admin", "exp": NOW - timedelta(minutes=1)}
    expired = jwt.encode(claims, settings.SECRET_KEY, algorithm=settings.ALGORITHM)
    login = jwt.encode({"sub": str(trip_id), "actor": world.admin.id, "exp": NOW + timedelta(hours=1)},
                       settings.SECRET_KEY, algorithm=settings.ALGORITHM)
    for bad in (expired, login, jwt.encode({**claims, "exp": NOW + timedelta(hours=1)}, "x" * 40, algorithm="HS256")):
        with pytest.raises(HTTPException) as closed:
            transfers.public_trip(Response(), bad, world.db)
        assert closed.value.status_code in (404, 410)
    world.admin.role = "agent"
    world.db.commit()
    with pytest.raises(HTTPException):
        transfers.public_trip(Response(), admin, world.db)


def test_09_a_corrected_passport_links_the_agents_crew_entry(world):
    world.profile.passport_number = "P0000001"
    world.db.commit()
    world.add(passport="P7654999", shore_pass_eligible=True)
    result = routes_crew.correct_own_identity(routes_crew.PassportCorrectionIn(expected_passport_number="P0000001",
        passport_number="P7654999", nationality="IN", reason="Typed wrongly", evidence_reference="SCAN-1"), world.db, world.crew)
    assert result["linkage_status"] == "LINKED"
    view = world.view()
    assert (view.vessel, view.vessel_context) == ("Fixture ship", "current")


def test_12_bookings_follow_the_call_port_then_any_spelling_of_it(world):
    db = world.db
    kochi = Port(name="Kochi", code="port_kochi", is_active=True, crew_visible=True)
    db.add(kochi)
    db.flush()
    for i, (call, text) in enumerate([(world.call.id, "Kochi"), (None, "port_mumbai"), (None, "Mumbai"), (None, "Navi Mumbai"), (None, None)]):
        db.add(CabBooking(booking_id=f"B{i}", crew_id=world.profile.id, vessel_call_id=call, port=text, status="completed",
                          pickup_address="Gate", pickup_lat=17.7, pickup_lng=83.3, drop_address="City", drop_lat=17.8, drop_lng=83.4, vehicle_type="4_seater", vehicle_name="Sedan", estimated_price=100, distance_km=1))
    db.commit()
    rows = routes_superadmin.track_cab_bookings(port_id=world.call.port_id, db=db, current_user=world.admin)
    ids = sorted((r["booking_id"] if isinstance(r, dict) else r.booking_id) for r in rows)
    assert ids == ["B0", "B1", "B2"]
    assert get_dashboard_metrics(db, world.call.port_id) != get_dashboard_metrics(db, kochi.id)


def test_13_provider_edit_request_reaches_super_admin(world):
    routes_aggregators.request_profile_edit(routes_aggregators.ProfileRequestIn(message=" New phone "), world.db, world.provider_user)
    row, = routes_superadmin.list_provider_profile_requests(None, world.db, world.admin)
    assert (row["provider_name"], row["message"], row["status"]) == ("Provider", "New phone", "OPEN")
    assert routes_superadmin.resolve_provider_profile_request(row["id"], world.db, world.admin)["status"] == "RESOLVED"
    for actor in (world.agent, world.crew):
        with pytest.raises(HTTPException):
            routes_aggregators.request_profile_edit(routes_aggregators.ProfileRequestIn(message="x"), world.db, actor)
        with pytest.raises(HTTPException):
            routes_superadmin.list_provider_profile_requests(None, world.db, actor)


def test_16_selected_vessel_opens_chat_only_while_it_is_in_port(world):
    db, call = world.db, world.call
    assert not chat_access(db, world.crew, call.port_id).active
    world.select(world.vessel)
    access = chat_access(db, world.crew, call.port_id)
    assert access.active and not access.can_see(NOW - timedelta(minutes=30))
    call.status = "SCHEDULED"
    db.commit()
    assert not chat_access(db, world.crew, call.port_id).active
    call.status, call.ended_at = "SAILED", datetime.now(timezone.utc)
    db.commit()
    assert not chat_access(db, world.crew, call.port_id).active


def test_10_every_super_admin_list_follows_the_port(world):
    from app.api.v1 import routes_notifications
    from app.db.models.expense_bill import ExpenseBill
    from app.db.models.incident import Incident
    from app.db.models.notification import Notification

    db, here = world.db, world.call.port_id
    kochi = Port(name="Kochi", code="port_kochi", is_active=True, crew_visible=True)
    db.add(kochi)
    db.flush()
    trip_booking = CabBooking(booking_id="BILL", crew_id=world.profile.id, vessel_call_id=world.call.id, status="completed",
                              pickup_address="Gate", pickup_lat=17.7, pickup_lng=83.3, drop_address="City", drop_lat=17.8,
                              drop_lng=83.4, vehicle_type="AC", vehicle_name="Sedan", estimated_price=100, distance_km=1)
    db.add(trip_booking)
    db.flush()
    db.add_all([
        # The call's port wins over the text; the last one has no port at all.
        Incident(incident_id="I1", title="Call", type="CREW", description="d", vessel_call_id=world.call.id, port_name="Kochi"),
        Incident(incident_id="I2", title="Text", type="CREW", description="d", port_name="Kochi"),
        Incident(incident_id="I3", title="None", type="CREW", description="d"),
        ExpenseBill(crew_id=world.profile.id, merchant="Linked", amount=1, cab_booking_id=trip_booking.id, receipt_url="r", receipt_filename="r.pdf"),
        ExpenseBill(crew_id=world.profile.id, merchant="Loose", amount=1, receipt_url="r", receipt_filename="r.pdf"),
        Notification(title="Kochi only", message="m", port_name="Kochi", created_by=world.admin.id),
        Notification(title="Everyone", message="m", created_by=world.admin.id),
    ])
    db.commit()

    def seen(port):
        kw = dict(db=db, current_user=world.admin, port_id=port)
        queue = routes_superadmin.list_unresolved_historical_context(record_kind="incident", **kw)
        return dict(
            incidents={r.incident_id for r in routes_superadmin.track_incidents(Response(), **kw)},
            bills={b.merchant for b in routes_superadmin.admin_list_expense_bills(**kw)},
            drivers=len(routes_superadmin.track_drivers(Response(), **kw)),
            agents=len(routes_superadmin.list_agents_superadmin(**kw)),
            vessels={v.name for v in routes_superadmin.list_all_vessels_superadmin(**kw)},
            notices={n.title if hasattr(n, "title") else n["title"]
                     for n in routes_notifications.list_notifications_admin(Response(), **kw)},
            history={r["reference"] for r in queue["records"]}, no_port=queue["records_without_port"],
            waiting=routes_superadmin.pending_counts(**kw)["counts"]["incidents"],
        )

    everywhere, mumbai, away = seen(None), seen(here), seen(kochi.id)
    assert (everywhere["incidents"], mumbai["incidents"], away["incidents"]) == ({"I1", "I2", "I3"}, {"I1"}, {"I2"})
    assert (everywhere["waiting"], mumbai["waiting"], away["waiting"]) == (3, 1, 1)
    assert (everywhere["bills"], mumbai["bills"], away["bills"]) == ({"Linked", "Loose"}, {"Linked"}, set())
    assert "Fixture ship" in mumbai["vessels"] and not away["vessels"]
    assert everywhere["drivers"] and not away["drivers"] and not away["agents"]
    assert (mumbai["notices"], away["notices"]) == ({"Everyone"}, {"Kochi only", "Everyone"})
    assert "I2" in away["history"] and "I2" not in mumbai["history"] and away["no_port"] >= 1


def test_17_counts_clear_with_the_work_itself(world):
    from app.db.models.contact_message import ContactMessage

    def counts(after=0):
        return routes_superadmin.pending_counts(None, after, world.db, world.admin)

    routes_aggregators.request_profile_edit(routes_aggregators.ProfileRequestIn(message="New phone"), world.db, world.provider_user)
    world.db.add(ContactMessage(email="a@example.com", message="Hello"))
    world.db.commit()
    before = counts()
    assert (before["counts"]["fleet-providers"], before["counts"]["contact-messages"]) == (1, 1)
    row, = routes_superadmin.list_provider_profile_requests(None, world.db, world.admin)
    routes_superadmin.resolve_provider_profile_request(row["id"], world.db, world.admin)
    after = counts(before["contact_latest"])["counts"]
    assert (after["fleet-providers"], after["contact-messages"]) == (0, 0)
    with pytest.raises(HTTPException):
        routes_superadmin.pending_counts(None, 0, world.db, world.agent)
