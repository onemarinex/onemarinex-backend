"""Closing-call aggregates, including unmanaged calls and agency transfers."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db.base import Base  # register ORM models
from app.db.models.agency_transfer import AgencyTransfer
from app.db.models.cab_booking import CabBooking, BookingStatus, VehicleType
from app.db.models.crew_assignment import CrewAssignment
from app.db.models.vessel_call import VesselCall
from app.services.shore_leave_rollup import call_rollup, roster_at, sum_rollups

UTC = timezone.utc
START = datetime(2026, 12, 1, tzinfo=UTC)
END = START + timedelta(days=3)


def setup_db():
    engine = create_engine("sqlite://")
    for model in (VesselCall, CrewAssignment, CabBooking, AgencyTransfer):
        model.__table__.create(engine)
    return Session(engine)


def call(db, number, agency):
    row = VesselCall(id=number, vessel_id=number, agency_id=agency, agency_name="Other" if agency is None else "Agent",
                     vessel_name=f"Ship {number}", port_id=number, started_at=START, ended_at=END, status="SAILED")
    db.add(row)
    db.flush()
    return row


def assignment(db, cid, index, eligible=True, **kwargs):
    row = CrewAssignment(vessel_call_id=cid, crew_name=f"Crew {cid}-{index}", hpid=f"REF-{cid}-{index}",
                         source="MANIFEST", started_at=START, shore_pass_eligible=eligible, **kwargs)
    db.add(row)
    db.flush()
    return row


def booking(db, cid, agency, count, status=BookingStatus.COMPLETED):
    row = CabBooking(booking_id=f"B-{cid}-{count}-{status.value}", vessel_id=cid, vessel_call_id=cid,
                     agency_id=agency, context_resolution="CONFIRMED_UNMANAGED" if agency is None else None,
                     pickup_address="Port", pickup_lat=0, pickup_lng=0, drop_address="Town",
                     drop_lat=0, drop_lng=0, vehicle_type=VehicleType.AC, vehicle_name="AC",
                     estimated_price=10, distance_km=1, num_passengers=count,
                     trip_started_at=START + timedelta(hours=2), status=status)
    db.add(row)
    db.flush()


def transfer(db, cid, agency, ids, kind="TRANSFER", other=None, status="COMPLETED"):
    db.add(AgencyTransfer(agency_id=agency, vessel_call_id=cid, provider_id=1, assignment_ids=ids,
                         movement_type=kind, passenger_count=other, pickup="Port", destination="Town",
                         travel_at=START, started_at=START + timedelta(hours=1), status=status,
                         created_by_user_id=1))
    db.flush()


def test_closing_rosters_sum_across_calls_and_unmanaged_activity():
    with setup_db() as db:
        a, b = call(db, 1, 10), call(db, 2, None)
        crew = [assignment(db, 1, i, i < 10) for i in range(20)]
        for i in range(25):
            assignment(db, 2, i, i < 12)
        # A person who signed off is not in the closing complement.
        assignment(db, 1, 100, ended_at=START + timedelta(days=1), signed_off_at=START + timedelta(days=1))
        # A planned sign-on has not joined yet.
        db.add(CrewAssignment(vessel_call_id=1, crew_name="Incoming", hpid="INCOMING",
                             source="SIGN_ON", started_at=START, shore_pass_eligible=True))
        db.flush()
        transfer(db, 1, 10, [r.id for r in crew[:10]])
        transfer(db, 1, 10, [crew[0].id], kind="SIGN_ON")
        transfer(db, 1, 10, [], other=7)
        transfer(db, 1, 10, [crew[0].id], status="CANCELLED")
        booking(db, 2, None, 5)
        booking(db, 2, None, 9, BookingStatus.CANCELLED)
        result = sum_rollups([call_rollup(db, a, END), call_rollup(db, b, END)])
        assert result["crew_onboard"] == 45
        assert result["eligible_crew"] == 22
        assert result["shore_leave_passenger_seats"] == 15
        assert result["shore_leave_journeys"] == 2
        assert result["participation_pct"] == 33.33
        assert result["provisional"] is False


def test_call_close_cleanup_and_explicit_sign_off():
    with setup_db() as db:
        call(db, 1, 10)
        a = assignment(db, 1, 1, ended_at=END)
        b = assignment(db, 1, 2, ended_at=END, signed_off_at=END)
        assert roster_at([a, b], END, closing=True) == {"crew_onboard": 1, "eligible_crew": 1}


def test_missing_roster_is_unknown_and_company_scope_is_enforced():
    with setup_db() as db:
        a = call(db, 1, None)
        booking(db, 1, None, 3)
        assert call_rollup(db, a, END)["crew_onboard"] is None
        with patch("app.services.shore_leave_rollup.covering_claim", return_value=None):
            assert call_rollup(db, a, END, company_id=99) is None
        with patch("app.services.shore_leave_rollup.covering_claim", return_value=object()):
            assert call_rollup(db, a, END, company_id=99)["shore_leave_passenger_seats"] == 3


def test_open_calls_are_provisional_and_duplicate_roster_keys_do_not_inflate():
    with setup_db() as db:
        a = call(db, 1, 10)
        a.ended_at = None
        x = assignment(db, 1, 1)
        y = assignment(db, 1, 2)
        y.hpid = x.hpid
        db.flush()
        result = call_rollup(db, a, END)
        assert result["crew_onboard"] == 1
        assert result["provisional"] is True


def test_welfare_month_requires_explicit_scope_and_suppresses_small_ports():
    from types import SimpleNamespace
    from fastapi import HTTPException, Response
    from app.api.v1 import routes_welfare_calls
    from app.db.models.port_geography import PortGeography
    from app.db.models.welfare_organization import WelfareScopePort

    engine = create_engine("sqlite://")
    for model in (VesselCall, CrewAssignment, CabBooking, AgencyTransfer, PortGeography, WelfareScopePort):
        model.__table__.create(engine)
    with Session(engine) as db:
        db.add(PortGeography(port_id=1, country_code="IN", evidence_reference="test", updated_by_user_id=1))
        db.add(WelfareScopePort(organization_id=1, port_id=1))
        db.flush()
        vessel_call = call(db, 1, None)
        vessel_call.started_at = START - timedelta(days=10)
        vessel_call.ended_at = END - timedelta(days=10)
        for i in range(5):
            row = assignment(db, 1, i)
            row.crew_profile_id = i + 1
            row.started_at = START - timedelta(days=10)
        db.flush()
        with patch("app.services.welfare_access.current_welfare_member",
                   return_value=(None, None, SimpleNamespace(countries=["IN"]))), \
             patch("app.services.port_time.strict_port_timezone", return_value="Asia/Kolkata"), \
             patch.object(routes_welfare_calls, "may_access_welfare_aggregate", return_value=False):
            try:
                routes_welfare_calls.shore_leave_month(1, Response(), "2026-11", None, db, SimpleNamespace(id=1))
                assert False, "Missing grant must be rejected"
            except HTTPException as exc:
                assert exc.status_code == 403
        with patch("app.services.welfare_access.current_welfare_member",
                   return_value=(None, None, SimpleNamespace(countries=["IN"]))), \
             patch("app.services.port_time.strict_port_timezone", return_value="Asia/Kolkata"), \
             patch.object(routes_welfare_calls, "may_access_welfare_aggregate", return_value=True):
            # Use a month after the call's closing timestamp.
            result = routes_welfare_calls.shore_leave_month(1, Response(), "2026-11", None, db, SimpleNamespace(id=1))
            assert result["total"]["crew_onboard"] == 5
            db.query(CrewAssignment).filter(CrewAssignment.crew_profile_id == 5).delete()
            db.flush()
            result = routes_welfare_calls.shore_leave_month(1, Response(), "2026-11", None, db, SimpleNamespace(id=1))
            assert result["total"] is None
            assert result["ports"][0]["metrics"] is None


def test_adopted_manifest_sign_on_is_not_a_pending_join():
    with setup_db() as db:
        call(db, 1, 10)
        adopted = CrewAssignment(vessel_call_id=1, crew_name="Adopted", hpid="ADOPTED",
                                 source="SIGN_ON", vessel_crew_id=7, started_at=START,
                                 shore_pass_eligible=True)
        db.add(adopted)
        db.flush()
        assert roster_at([adopted], END, closing=True)["crew_onboard"] == 1
