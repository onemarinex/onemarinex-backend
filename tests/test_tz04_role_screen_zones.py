"""TZ-01/TZ-04: agent, aggregator, crew and public trip reads carry the record's own port zone.

Additive fields only. Runs against the configured database inside an outer
transaction that is always rolled back.
"""
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session

import app.db.base  # noqa: F401
from app.api.v1.routes_agency_transfers import driver_output, serialize
from app.api.v1.routes_agents import _movement_out
from app.api.v1.routes_aggregators import get_aggregator_dashboard
from app.api.v1.routes_crew import get_booking_history
from app.db.models.agency_transfer import AgencyTransfer
from app.db.models.aggregator_profile import AggregatorProfile
from app.db.models.cab_booking import BookingStatus, CabBooking, VehicleType
from app.db.models.crew_assignment import CrewAssignment
from app.db.models.crew_profile import CrewProfile
from app.db.models.port import Port
from app.db.models.user import User
from app.db.models.vessel_call import VesselCall
from app.db.session import engine


def _u(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


@pytest.fixture
def db():
    connection = engine.connect()
    outer = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint")
    try:
        yield session
    finally:
        session.close()
        outer.rollback()
        connection.close()


def _booking(port, **fields):
    return CabBooking(
        booking_id=_u("BK"), pickup_address="Gate 1", pickup_lat=0.0, pickup_lng=0.0,
        drop_address="Mall", drop_lat=0.0, drop_lng=0.0, vehicle_type=VehicleType.AC,
        vehicle_name="Sedan", estimated_price=100, distance_km=1.0, num_passengers=1,
        port=port, **fields,
    )


def test_transfer_and_movement_rows_carry_the_call_zone(db):
    dubai = VesselCall(vessel_name="MV Zone", status="ACTIVE", port_name="Fixture", port_timezone="Asia/Dubai")
    db.add(dubai)
    db.flush()
    assignment = CrewAssignment(crew_name="A. Crew", vessel_call_id=dubai.id)
    db.add(assignment)
    db.flush()
    db.refresh(assignment)
    assert _movement_out(assignment, reused=True).port_timezone == "Asia/Dubai"
    transfer = AgencyTransfer(vessel_call_id=dubai.id, assignment_ids=[assignment.id], pickup="Gate",
        destination="Airport", travel_at=datetime.now(timezone.utc), movement_type="SIGN_OFF")
    with db.no_autoflush:  # Attached but never flushed: no transfer row is written.
        db.add(transfer)
        assert serialize(transfer)["port_timezone"] == "Asia/Dubai"
        assert driver_output(db, transfer)["port_timezone"] == "Asia/Dubai"
        db.expunge(transfer)


def test_aggregator_dashboard_rows_use_each_booking_port_zone(db):
    port = Port(name=_u("Fixture"), code=_u("port"), canonical_key=_u("port"))
    user = User(email=f"{_u('agg')}@example.test", hashed_password="x", role="aggregator")
    db.add_all([port, user])
    db.flush()
    profile = AggregatorProfile(user_id=user.id, company_name="Cabs", operating_port_id=port.id)
    db.add(profile)
    db.flush()
    db.add_all([
        _booking("Jebel Ali", provider_id=profile.id, status=BookingStatus.PROVIDER_ACCEPTED, quote_snapshot={"port_timezone": "Asia/Dubai"}),
        _booking("Port of Visakhapatnam", provider_id=profile.id, status=BookingStatus.PROVIDER_ACCEPTED, quote_snapshot={"port_timezone": "Asia/Kolkata"}),
        _booking(None, provider_id=profile.id, status=BookingStatus.PROVIDER_ACCEPTED),
    ])
    db.flush()
    db.refresh(user)
    rows = get_aggregator_dashboard(db=db, current_user=user).accepted_requests
    # Stored clocks stay frozen; an unknown snapshot never borrows the viewer's clock.
    assert sorted(r.port_timezone or "" for r in rows) == ["", "Asia/Dubai", "Asia/Kolkata"]


def test_crew_booking_history_uses_each_booking_port_zone(db):
    user = User(email=f"{_u('crew')}@example.test", hashed_password="x", role="crew")
    db.add(user)
    db.flush()
    crew = CrewProfile(user_id=user.id, full_name="A. Crew", rank="AB", nationality="IN")
    db.add(crew)
    db.flush()
    db.add_all([_booking("Jebel Ali", crew_id=crew.id, quote_snapshot={"port_timezone": "Asia/Dubai"}), _booking(None, crew_id=crew.id)])
    db.flush()
    zones = sorted(b.port_timezone or "" for b in get_booking_history(db=db, current_user=SimpleNamespace(id=user.id, role="crew")))
    assert zones == ["", "Asia/Dubai"]


from test_magic_link_assignment_and_bearer import _payload_link, world  # noqa: E402,F401
from app.services import magic_link_service as mls  # noqa: E402


def test_magic_link_zone_is_disclosed_for_the_pickup_stop(db, world):  # noqa: F811
    # Owner decision 25 Dec 2026: pickup is marked before the OTP, and its time needs the port's clock.
    assert "port_timezone" in mls.serialize_magic_link_bearer_payload(_payload_link(db, world, False))
    assert "port_timezone" in mls.serialize_magic_link_bearer_payload(_payload_link(db, world, True))
