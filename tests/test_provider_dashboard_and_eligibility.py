"""M08-11 provider dashboard scope/Today and M08-15/X02-06 provider eligibility.

Runs against the configured database inside an outer transaction that is
always rolled back.
"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy import event
from sqlalchemy.orm import Session

import app.db.base  # noqa: F401
from app.api.v1 import routes_aggregators
from app.api.v1.registration import (
    AggregatorRegistrationIn, AggregatorUpdate, register_aggregator, update_aggregator,
)
from app.api.v1.routes_agency_transfers import selected_provider
from app.db.models.agency_transfer import AgencyTransfer
from app.db.models.agent_profile import AgentProfile
from app.db.models.aggregator_profile import AggregatorProfile
from app.db.models.booking_timeline import BookingTimeline, TimelineEventType
from app.db.models.cab_booking import BookingStatus, CabBooking, RideType, VehicleType
from app.db.models.driver import Driver
from app.db.models.port import Port
from app.db.models.port_rule import PortRule
from app.db.models.shipping_company import CompanyAuditEvent
from app.db.models.user import User
from app.db.models.vessel_call import VesselCall
from app.db.session import engine
from app.services.booking_service import get_eligible_providers_for_ride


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


def _port(db, zone="Asia/Kolkata"):
    port = Port(name=_u("Port"), code=_u("code"), canonical_key=_u("key"), is_active=True)
    db.add(port)
    db.flush()
    db.add(PortRule(port_name=port.name, timezone=zone))
    db.flush()
    return port


def _user(db, role):
    user = User(email=f"{_u(role)}@example.test", hashed_password="x", role=role)
    db.add(user)
    db.flush()
    return user


def _provider(db, port, **fields):
    profile = AggregatorProfile(user_id=_user(db, "aggregator").id, company_name=_u("Cabs"),
                                operating_port_id=port.id, status="Active", **fields)
    db.add(profile)
    db.flush()
    return profile


def _agency(db, port):
    agency = AgentProfile(user_id=_user(db, "agent").id, agency_name=_u("Agency"),
                          location="Fixture", assigned_port=port.code)
    db.add(agency)
    db.flush()
    return agency


def _booking(port, **fields):
    return CabBooking(
        booking_id=_u("BK"), pickup_address="Gate 1", pickup_lat=0.0, pickup_lng=0.0,
        drop_address="Mall", drop_lat=0.0, drop_lng=0.0, vehicle_type=VehicleType.AC,
        vehicle_name="Sedan", estimated_price=100, distance_km=1.0, num_passengers=1,
        port=port.name, **fields,
    )


def _superadmin(db):
    return _user(db, "superadmin")


# --- RC-POSTB-DASHBOARD-LOCAL-TODAY-001 ------------------------------------

def test_today_counts_every_completed_trip_on_the_port_local_day(db, monkeypatch):
    port = _port(db)
    provider = _provider(db, port)
    now = datetime(2027, 1, 2, 19, 0, tzinfo=timezone.utc)  # 00:30 on 3 Jan in Kolkata

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now if tz else now.replace(tzinfo=None)

    monkeypatch.setattr(routes_aggregators, "datetime", FrozenDatetime)
    local_today = now - timedelta(minutes=15)       # 00:15 on 3 Jan local, 2 Jan UTC
    local_yesterday = now - timedelta(hours=1)      # 23:30 on 2 Jan local, 2 Jan UTC
    db.add_all(
        [_booking(port, provider_id=provider.id, status=BookingStatus.COMPLETED, completed_at=local_today)
         for _ in range(60)]
        + [_booking(port, provider_id=provider.id, status=BookingStatus.COMPLETED, completed_at=local_yesterday)
           for _ in range(5)]
    )
    db.flush()

    data = routes_aggregators.get_aggregator_dashboard(db=db, current_user=db.get(User, provider.user_id))

    assert data.stats["today_completed_trips"] == 60
    assert data.stats["completed"] == 65
    assert len(data.completed_requests) == 50  # the display list stays capped


# --- RC-POSTB-DASHBOARD-GLOBAL-SCAN-001 ------------------------------------

def _broadcast(db, port, audience):
    booking = _booking(port, status=BookingStatus.PENDING_PROVIDER_RESPONSE,
                       ride_type=RideType.GUARANTEED_COORDINATED_RIDE)
    db.add(booking)
    db.flush()
    db.add(BookingTimeline(booking_id=booking.id, event_type=TimelineEventType.PROVIDER_NOTIFIED.value,
                           actor_type="system", event_metadata={"eligible_provider_ids": audience}))
    return booking


def test_foreign_offers_are_filtered_before_per_row_audience_lookup(db, monkeypatch):
    port = _port(db)
    me, other = _provider(db, port), _provider(db, port)
    for _ in range(100):
        _broadcast(db, port, [other.id])
    own = _broadcast(db, port, [me.id, other.id])
    db.flush()
    user = db.get(User, me.user_id)

    lookups = []

    def eligible(_db, *key):
        lookups.append(key)
        return [me]

    monkeypatch.setattr(routes_aggregators, "get_eligible_providers_for_ride", eligible)
    statements = []
    listener = lambda *args: statements.append(args[2])  # noqa: E731
    event.listen(engine, "before_cursor_execute", listener)
    try:
        data = routes_aggregators.get_aggregator_dashboard(db=db, current_user=user)
    finally:
        event.remove(engine, "before_cursor_execute", listener)

    assert [r.booking_id for r in data.new_requests] == [own.booking_id]
    assert len(lookups) == 1
    timeline_reads = [s for s in statements if "booking_timeline" in s]
    assert len(timeline_reads) <= 2, timeline_reads  # constant, not one per foreign offer
    assert len(statements) < 20
    assert not any(s.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for s in statements)


def test_a_rebroadcast_does_not_widen_the_original_audience(db, monkeypatch):
    port = _port(db)
    me, other = _provider(db, port), _provider(db, port)
    booking = _broadcast(db, port, [other.id])
    db.flush()
    db.add(BookingTimeline(booking_id=booking.id, event_type=TimelineEventType.PROVIDER_NOTIFIED.value,
                           actor_type="system", event_metadata={"eligible_provider_ids": [me.id]}))
    db.flush()
    monkeypatch.setattr(routes_aggregators, "get_eligible_providers_for_ride", lambda *_: [me])

    data = routes_aggregators.get_aggregator_dashboard(db=db, current_user=db.get(User, me.user_id))

    assert data.new_requests == []


# --- RC-POSTB-PROVIDER-ELIGIBILITY-001 -------------------------------------

def _create_body(port, agencies, **fields):
    return AggregatorRegistrationIn(
        email=f"{_u('new')}@heyports.com", password="secret-1", full_name="Atlantic Ops",
        mobile_number=f"+{uuid.uuid4().int % 10**12 + 10**12}", company_name="Atlantic", operating_port_id=port.id,
        authorized_agency_ids=[a.id for a in agencies], **fields,
    )


def test_super_admin_persists_independent_flags_and_agency_list(db):
    port = _port(db)
    a1, a2, a3 = _agency(db, port), _agency(db, port), _agency(db, port)
    admin = _superadmin(db)

    created = register_aggregator(
        _create_body(port, [a1, a2], crew_requests_enabled=False, agency_transfers_enabled=True),
        db=db, current_user=admin,
    )["data"]
    assert (created["crew_requests_enabled"], created["agency_transfers_enabled"]) == (False, True)
    assert created["authorized_agency_ids"] == sorted([a1.id, a2.id])

    updated = update_aggregator(
        created["id"], AggregatorUpdate(authorized_agency_ids=[a2.id, a3.id]), db=db, current_user=admin,
    )["data"]
    assert updated["authorized_agency_ids"] == sorted([a2.id, a3.id])
    assert updated["crew_requests_enabled"] is False  # untouched flag keeps its value

    audit = (db.query(CompanyAuditEvent)
             .filter_by(target_type="aggregator", target_id=created["id"])
             .order_by(CompanyAuditEvent.id).all())
    assert [e.action for e in audit] == ["provider_eligibility_set", "provider_eligibility_changed"]
    assert audit[-1].actor_user_id == admin.id
    assert audit[-1].before_state["authorized_agency_ids"] == sorted([a1.id, a2.id])


def test_agency_from_another_port_is_rejected_without_writes(db):
    port, elsewhere = _port(db), _port(db)
    foreign = _agency(db, elsewhere)
    before = db.query(AggregatorProfile).count()

    with pytest.raises(HTTPException) as exc:
        register_aggregator(_create_body(port, [foreign]), db=db, current_user=_superadmin(db))

    assert exc.value.status_code == 422
    assert db.query(AggregatorProfile).count() == before


def test_removed_agency_cannot_offer_new_transfers_but_history_stays(db):
    port = _port(db)
    a1, a2 = _agency(db, port), _agency(db, port)
    admin = _superadmin(db)
    provider = _provider(db, port, authorized_agencies=[a1, a2])
    call = VesselCall(vessel_name="MV Fixture", status="ACTIVE", port_id=port.id, port_name=port.name)
    db.add(call)
    db.flush()
    history = AgencyTransfer(agency_id=a1.id, provider_id=provider.id, vessel_call_id=call.id,
                             assignment_ids=[], movement_type="TRANSFER", pickup="Gate", destination="Airport",
                             travel_at=datetime.now(timezone.utc), status="COMPLETED",
                             created_by_user_id=db.get(AgentProfile, a1.id).user_id)
    db.add(history)
    db.flush()
    assert selected_provider(db, provider.id, call, a1.id) is provider

    update_aggregator(provider.id, AggregatorUpdate(authorized_agency_ids=[a2.id]), db=db, current_user=admin)

    with pytest.raises(HTTPException) as exc:
        selected_provider(db, provider.id, call, a1.id)
    assert exc.value.status_code == 403
    assert selected_provider(db, provider.id, call, a2.id) is provider
    db.refresh(history)
    assert (history.agency_id, history.provider_id, history.status) == (a1.id, provider.id, "COMPLETED")

    update_aggregator(provider.id, AggregatorUpdate(agency_transfers_enabled=False), db=db, current_user=admin)
    with pytest.raises(HTTPException):
        selected_provider(db, provider.id, call, a2.id)


def test_removed_agency_keeps_acting_on_its_existing_transfers(db):
    from fastapi import Response
    from app.api.v1.routes_agency_transfers import ActionIn, action, transfers

    port = _port(db)
    removed, kept = _agency(db, port), _agency(db, port)
    provider, other = _provider(db, port, authorized_agencies=[removed, kept]), _provider(db, port)
    call = VesselCall(vessel_name="MV Fixture", status="ACTIVE", port_id=port.id, port_name=port.name,
                      agency_id=removed.id)
    db.add(call)
    db.flush()
    agent_user = db.get(User, removed.user_id)

    def offered():
        t = AgencyTransfer(agency_id=removed.id, provider_id=provider.id, vessel_call_id=call.id,
                           assignment_ids=[], passenger_count=1, movement_type="TRANSFER", pickup="Gate",
                           destination="Airport", travel_at=datetime.now(timezone.utc), status="OFFERED",
                           created_by_user_id=agent_user.id)
        db.add(t)
        db.flush()
        return t

    to_accept, to_cancel, to_move = offered(), offered(), offered()
    update_aggregator(provider.id, AggregatorUpdate(authorized_agency_ids=[kept.id]), db=db,
                      current_user=_superadmin(db))

    # The provider still serves offers it already holds.
    accepted = action(to_accept.id, ActionIn(action="accept"), db=db, actor=db.get(User, provider.user_id))
    assert accepted["status"] == "ACCEPTED"
    # The agency still withdraws its own transfer and reads its history.
    assert action(to_cancel.id, ActionIn(action="cancel", reason="Plans changed"),
                  db=db, actor=agent_user)["status"] == "CANCELLED"
    listed = transfers(Response(), offset=0, limit=50, db=db, actor=agent_user)
    assert {t["id"] for t in listed} >= {to_accept.id, to_cancel.id, to_move.id}
    # Moving it elsewhere is a new selection: an unmapped provider is refused, untouched.
    with pytest.raises(HTTPException) as exc:
        action(to_move.id, ActionIn(action="reassign", provider_id=other.id, reason="Faster"),
               db=db, actor=agent_user)
    assert exc.value.status_code == 403
    db.refresh(to_move)
    assert (to_move.provider_id, to_move.status) == (provider.id, "OFFERED")


def test_availability_flags_are_independent(db):
    port = _port(db)
    agency = _agency(db, port)
    admin = _superadmin(db)
    provider = _provider(db, port, provider_type="aggregator", authorized_agencies=[agency])
    db.add(Driver(aggregator_id=provider.id, name="D", phone="1", vehicle_number=_u("V"), vehicle_type="ac"))
    call = VesselCall(vessel_name="MV Fixture", status="ACTIVE", port_id=port.id, port_name=port.name)
    db.add(call)
    db.flush()

    def crew_eligible():
        db.expire_all()
        return provider.id in [p.id for p in get_eligible_providers_for_ride(
            db, RideType.GUARANTEED_COORDINATED_RIDE, port.name, "ac", "Cab AC")]

    update_aggregator(provider.id, AggregatorUpdate(crew_requests_enabled=False), db=db, current_user=admin)
    assert selected_provider(db, provider.id, call, agency.id) is provider
    assert db.get(AggregatorProfile, provider.id).agency_transfers_enabled is True

    update_aggregator(provider.id, AggregatorUpdate(crew_requests_enabled=True, agency_transfers_enabled=False),
                      db=db, current_user=admin)
    assert crew_eligible()
    with pytest.raises(HTTPException):
        selected_provider(db, provider.id, call, agency.id)
    assert db.get(AggregatorProfile, provider.id).authorized_agency_ids == [agency.id]


def test_crew_requests_flag_removes_provider_from_crew_broadcasts(db):
    port = _port(db)
    provider = _provider(db, port, provider_type="aggregator")
    db.add(Driver(aggregator_id=provider.id, name="D", phone="1", vehicle_number=_u("V"), vehicle_type="ac"))
    db.flush()

    def eligible_ids():
        db.expire_all()
        return [p.id for p in get_eligible_providers_for_ride(
            db, RideType.GUARANTEED_COORDINATED_RIDE, port.name, "ac", "Cab AC")]

    assert eligible_ids() == [provider.id]
    update_aggregator(provider.id, AggregatorUpdate(crew_requests_enabled=False), db=db,
                      current_user=_superadmin(db))
    assert eligible_ids() == []
