"""Class-specific pricing on real calls and PostgreSQL rules, with simulated dispatch."""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from app.api.v1 import routes_crew as api, routes_itinerary as itinerary
from app.db.models.cab_booking import CabBooking
from app.db.models.port import Port
from app.db.models.pricing_controls import (
    PricingRule, PricingRideType, PricingVehicleCategory, PricingDuration,
    PricingDurationVisibility, PricingVehicleVisibility, PortClassPricing,
)
from app.services.booking_service import package_final_fare, serialize_booking
import test_round3_lifecycle_entitlement as lifecycle
import test_shore_leave_status_card as fixture


@pytest.fixture
def env():
    case = lifecycle.LifecycleEntitlement()
    case.setUp()
    try:
        db = case.db
        _, call, assignment, manifest = case.member()
        port = db.query(Port).filter_by(code="port_test").one()
        call.port_id = port.id
        case.profile.current_port = port.code
        vehicle = PricingVehicleCategory(port_id=port.id, code="sedan", name="Sedan", seating_capacity=4)
        db.add(vehicle)
        db.flush()
        rules = {}
        for code in ["coordinated_transfer", "package_trip"]:
            package = code == "package_trip"
            ride = db.query(PricingRideType).filter_by(code=code).first()
            if not ride:
                ride = PricingRideType(code=code, name=code, supports_duration=package,
                                       pricing_mode="package" if package else "distance")
                db.add(ride)
                db.flush()
            term = None
            if package:
                term = PricingDuration(port_id=port.id, ride_type_id=ride.id, name="4h", duration_minutes=240)
                db.add(term)
                db.flush()
            for cls, base, km, extra in [(None, 900, 20, 100), ("COASTAL", 2000, 50, 300),
                                         ("FOREIGN_GOING", 4500, 110, 600)]:
                rule = PricingRule(port_id=port.id, ride_type_id=ride.id, vehicle_category_id=vehicle.id,
                                   duration_id=term.id if term else None, provider_type="partner_drivers",
                                   base_fare=base, vessel_classification=cls, included_km=km,
                                   price_per_extra_hour=extra, pricing_metadata={"speed_kmph": km/2})
                db.add(rule)
                rules[(code, cls)] = rule
        # These cases exercise class tariffs, so the port has activated them (founder decision 3.4).
        db.add(PortClassPricing(port_id=port.id, active=True, changed_by=case.crew.id))
        db.flush()
        with case.booking_stubs(fare=api._resolve_server_side_fare), \
                patch.object(api, "_has_active_provider_for_port", return_value=True), \
                patch.object(api, "_vehicle_has_provider", return_value=True):
            yield SimpleNamespace(db=db, case=case, user=case.crew, call=call, assignment=assignment,
                                  rules=rules, port=port, vehicle=vehicle, term=term, manifest=manifest)
    finally:
        case.tearDown()


def options(e, trip="coordinated_transfer", **kw):
    return api.get_cab_options(db=e.db, current_user=e.user, port=e.port.code,
                               distance_km_override=1, ride_type_code=trip,
                               duration_hours=4 if trip == "package_trip" else None, **kw).flexible_cabs


def request(e, trip):
    rows = options(e, trip)
    assert len(rows) == 1
    row = rows[0]
    assert "commercial_terms" not in row.model_dump()
    body = e.case.body()
    body.trip_type = trip
    if trip == "coordinated_transfer":
        body.scheduled_time = fixture.NOW + timedelta(hours=1)
    body.crew_assignment_id = e.assignment.id
    body.idempotency_key = "test-cab-pricing"
    body.estimated_price = row.estimated_price
    body.quote_reference = row.quote_reference
    if trip == "package_trip":
        body.package_duration_minutes = 240
    return body


@pytest.mark.parametrize('cls,price,extra', [('COASTAL',2000,300),('FOREIGN_GOING',4500,600)])
@pytest.mark.parametrize('flow', ['coordinated_transfer','package_trip','diy'])
def test_vc33_39_49_54_58_69_73(env, cls, price, extra, flow):
    e=env
    e.case.profile.nationality = "IN" if cls=="FOREIGN_GOING" else "GB"
    e.call.vessel_classification = cls
    trip = "package_trip" if flow=="diy" else flow
    body = request(e, trip)
    assert body.estimated_price == price
    result = api.book_cab(body, db=e.db, current_user=e.user)
    booked = e.db.query(CabBooking).filter_by(booking_id=result.booking_id).one()
    assert booked.estimated_price == price
    snapshot = booked.quote_snapshot
    assert snapshot["vessel_classification"] == cls and snapshot["vessel_call_id"] == e.call.id
    e.call.vessel_classification = "FOREIGN_GOING" if cls=="COASTAL" else "COASTAL"
    rule = e.rules[trip,cls]
    rule.base_fare, rule.price_per_extra_hour = 6000, 999
    e.db.flush()
    assert api.book_cab(body, db=e.db, current_user=e.user).booking_id == result.booking_id
    assert e.db.query(CabBooking).filter_by(crew_id=e.case.profile.id).count()==1
    for role in ("aggregator","superadmin"):
        data=serialize_booking(booked, viewer=SimpleNamespace(role=role))
        assert data["provider_tariff"]==price and data["vessel_classification"]==cls
    assert "provider_tariff" not in serialize_booking(booked, viewer=e.user)
    if trip=="package_trip":
        assert package_final_fare(snapshot, fixture.NOW, fixture.NOW+timedelta(hours=5)) == price+extra


@pytest.mark.parametrize("change", ["customer_price","class","version","missing_reference"])
def test_vc55_to_57_reconfirm(env, change):
    e=env
    e.call.vessel_classification="FOREIGN_GOING"
    body=request(e,"coordinated_transfer")
    if change=="customer_price":
        body.estimated_price=1
    elif change=="class":
        e.call.vessel_classification="COASTAL"
    elif change=="version":
        e.rules["coordinated_transfer","FOREIGN_GOING"].version+=1
    else:
        body.quote_reference=None
    e.db.flush()
    with pytest.raises(HTTPException) as exc:
        api.book_cab(body,db=e.db,current_user=e.user)
    assert exc.value.status_code==409 and "confirm" in exc.value.detail
    assert not e.db.query(CabBooking).filter_by(crew_id=e.case.profile.id).count()


@pytest.mark.parametrize('cls,price', [('COASTAL',2000),('FOREIGN_GOING',4500)])
def test_vc35_36_other(env,cls,price):
    e=env
    e.assignment.ended_at=fixture.NOW
    vessel=e.case.vessel(agency_name="Other")
    fixture.ShoreLeaveStatusTests.select(e.case,vessel)
    _,call=api._unmanaged_vessel_call(e.db,e.case.profile)
    call.vessel_classification=cls
    e.db.flush()
    assert [o.estimated_price for o in options(e)]==[price]


def test_vc40_42_89_90(env):
    e=env
    assert [o.estimated_price for o in options(e)]==[900]
    for cls,km in [("COASTAL",50),("FOREIGN_GOING",110)]:
        e.call.vessel_classification=cls
        e.rules["coordinated_transfer",cls].is_active=False
        e.db.flush()
        assert not options(e)
        with patch.object(api, "_compute_route_metrics",return_value=(1,5)):
            assert api.get_cab_estimates(1,1,2,2,db=e.db,current_user=e.user)==[]
        assert itinerary.get_distance_speed(e.db,e.port.id,4,cls)[0]==km
        e.rules["coordinated_transfer",cls].is_active=True


def test_vc43_47_select_and_transfer(env):
    e=env
    e.call.vessel_classification="COASTAL"
    _,second,other,_=e.case.member()
    second.vessel_classification="FOREIGN_GOING"
    e.db.flush()
    for value in (None,other.id+100000):
        with pytest.raises(HTTPException) as exc:
            options(e,crew_assignment_id=value)
        assert exc.value.status_code==409
    for assignment,price in [(e.assignment,2000),(other,4500),(e.assignment,2000)]:
        assert options(e,crew_assignment_id=assignment.id)[0].estimated_price==price


def test_vc83_84_86_87(env):
    e=env
    e.call.vessel_classification="COASTAL"
    assert not options(e,num_passengers=5)
    with patch.object(api,"_has_active_provider_for_port",return_value=False):
        assert not options(e)
    params=dict(port_id=e.port.id,ride_type_id=e.term.ride_type_id,duration_id=e.term.id,
                provider_type="partner_drivers",is_visible=False)
    vis=PricingDurationVisibility(**params)
    e.db.add(vis)
    assert not options(e,"package_trip")
    vis.is_visible=True
    e.db.add(PricingVehicleVisibility(**params,vehicle_category_id=e.vehicle.id))
    assert not options(e,"package_trip")
