"""PD-03 / F06-01 / M06-01 / M06-14: a facility scan is recorded only for an
existing active registered facility at the crew member's own current port.

SQLite in-memory, synthetic data only.
"""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.db.base  # noqa: F401
from app.api.v1.routes_ports import FacilityScanIn, record_facility_scan
from app.db.models.crew_profile import CrewProfile
from app.db.models.facility_scan import FacilityScan
from app.db.models.hotels import Hotel
from app.db.models.port import Port
from app.db.models.port_rule import PortRule
from app.db.models.port_geography import PortGeography
from app.db.models.user import User
from app.db.models.vendors import Vendors

QR = "https://app.example.com/review?type={}&id={}"


@pytest.fixture
def ctx():
    engine = create_engine("sqlite:///:memory:")
    for model in (User, Port, PortRule, PortGeography, CrewProfile, Vendors, Hotel, FacilityScan):
        model.__table__.create(engine)
    with Session(engine) as db:
        vz = Port(name="Port of Visakhapatnam", code="vz", is_active=True, crew_visible=True)
        mb = Port(name="Mumbai", code="mb", is_active=True, crew_visible=True)
        db.add_all([vz, mb])
        db.flush()
        crew = User(email="p@example.com", hashed_password="x", role="crew")
        agg = User(email="g@example.com", hashed_password="x", role="aggregator")
        db.add_all([crew, agg])
        db.flush()
        db.add(CrewProfile(user_id=crew.id, full_name="P", rank="other", nationality="IN",
                           current_port="Port of Visakhapatnam"))

        def vendor(port, status="Active", category="restaurant"):
            v = Vendors(port_id=port.id, name="V", location_name="L", distance_from_port=1,
                        rating=4, lat=0, lng=0, phone="0", email="v@example.com",
                        status=status, category=category)
            db.add(v)
            db.flush()
            return v

        ns = SimpleNamespace(db=db, vz=vz, mb=mb, crew=crew, agg=agg,
                             fx=vendor(vz), fy=vendor(mb), inactive=vendor(vz, status="Inactive"))
        db.commit()
        yield ns
    engine.dispose()


def _scan(ctx, port_code, data, user=None):
    return record_facility_scan(port_code, FacilityScanIn(scanned_data=data),
                                db=ctx.db, current_user=user or ctx.crew)


def _rejected(ctx, port_code, data, user=None):
    with pytest.raises(HTTPException) as exc:
        _scan(ctx, port_code, data, user)
    ctx.db.rollback()
    return exc.value.status_code


def test_correct_port_registered_facility_is_recorded(ctx):
    out = _scan(ctx, ctx.vz.code, QR.format("restaurant", ctx.fx.id))
    assert out["port_code"] == ctx.vz.code
    assert out["scanned_data"] == f"restaurant:{ctx.fx.id}"
    assert ctx.db.query(FacilityScan).count() == 1


@pytest.mark.parametrize('unavailable', ['hidden', 'unverified_timezone'])
def test_unavailable_port_rejects_new_scan_without_writing(ctx, monkeypatch, unavailable):
    if unavailable == 'hidden':
        ctx.vz.crew_visible = False
        ctx.db.commit()
    else:
        monkeypatch.setattr('app.api.v1.routes_ports.strict_port_timezone', lambda *args, **kwargs: None)
    assert _rejected(ctx, ctx.vz.code, QR.format('restaurant', ctx.fx.id)) == 409
    assert ctx.db.query(FacilityScan).count() == 0


def test_invalid_or_foreign_scans_write_nothing(ctx):
    assert _rejected(ctx, ctx.vz.code, QR.format("restaurant", ctx.fy.id)) == 409  # MB facility at VZ
    assert _rejected(ctx, ctx.mb.code, QR.format("restaurant", ctx.fy.id)) == 409  # caller-chosen port
    assert _rejected(ctx, ctx.vz.code, "QA unknown") == 422
    assert _rejected(ctx, ctx.vz.code, QR.format("restaurant", 999999)) == 422
    assert _rejected(ctx, ctx.vz.code, QR.format("restaurant", ctx.inactive.id)) == 422
    assert _rejected(ctx, ctx.vz.code, QR.format("pub", ctx.fx.id)) == 422  # wrong category
    assert _rejected(ctx, "port_nowhere", QR.format("restaurant", ctx.fx.id)) == 404
    assert _rejected(ctx, ctx.vz.code, QR.format("restaurant", ctx.fx.id), user=ctx.agg) == 403
    assert ctx.db.query(FacilityScan).count() == 0


def test_same_event_replays_and_a_distinct_visit_is_recorded(ctx):
    def post(key, vendor):
        return record_facility_scan(
            ctx.vz.code, FacilityScanIn(scanned_data=QR.format("restaurant", vendor.id), event_key=key),
            db=ctx.db, current_user=ctx.crew,
        )

    first = post("visit-1", ctx.fx)
    assert post("visit-1", ctx.fx) == first
    assert post("visit-2", ctx.fx)["id"] != first["id"]
    ctx.inactive.status = "Active"
    ctx.db.commit()
    with pytest.raises(HTTPException) as error:
        post("visit-1", ctx.inactive)
    assert error.value.status_code == 409
    assert ctx.db.query(FacilityScan).count() == 2
