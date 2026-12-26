"""VC-16 through VC-32 and VC-65. Actual HTTP handlers on an isolated database."""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.v1 import routes_aggregators, routes_pricing_controls as controls
from app.api.v1.routes_auth import get_current_user
from app.db.models.port import Port
from app.db.models import pricing_controls as models
from app.db.session import get_db


@pytest.fixture
def api():
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Port.__table__.create(engine)
    for table in list(Port.metadata.tables.values()):
        if table.name.startswith("pricing_") or table.name in ("port_class_pricing", "port_cab_services"):
            table.create(engine)
    with Session(engine) as db:
        for i in (1, 2):
            db.add(Port(id=i, name=f"Port {i}", code=f"PORT{i}", canonical_key=f"port{i}"))
            db.add(models.PricingVehicleCategory(id=i, port_id=i, code="sedan", name="Sedan", seating_capacity=4))
        db.commit()
        app = FastAPI()
        app.include_router(controls.router)
        app.include_router(routes_aggregators.router)
        user = SimpleNamespace(role="superadmin", email="admin@example.invalid")
        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[get_current_user] = lambda: user
        with TestClient(app) as client:
            snapshot = client.get("/pricing-controls/bootstrap?port_id=1").json()
            yield client, db, user, snapshot
    engine.dispose()


def rule(cls, duration=None):
    n = 1 if cls == "COASTAL" else 2
    return dict(port_id=1, provider_type="aggregators", vehicle_category_id=1, duration_id=duration,
                vessel_classification=cls, ride_type_code="package_trip" if duration else "coordinated_transfer",
                base_fare=100*n, minimum_fare=80*n, price_per_km=4*n, price_per_minute=n,
                price_per_extra_hour=50*n, included_km=20*n, platform_commission_pct=10*n,
                adjustments=[dict(code="peak_multiplier", value=n, is_active=True, adjustment_type_id=None)],
                pricing_metadata={"label": cls})


def post(client, path, data):
    response = client.post("/pricing-controls/" + path, json=data)
    assert response.is_success, response.text
    return response.json()


@pytest.mark.parametrize("package", [True, False])
def test_vc16_to_28_independent_prices_versioning_and_preview(api, package):
    c, _, _, bootstrap = api
    duration = bootstrap["durations"][0]["id"] if package else None
    rows = [rule(cls, duration) for cls in ("COASTAL", "FOREIGN_GOING")]
    created = [post(c, "rules", data) for data in rows]
    for data, saved in zip(rows, created):
        for key, value in data.items():
            assert saved[key] == value
        result = post(c, "preview", dict(data, distance_km=2, trip_minutes=10))
        assert result["rule"]["id"] == saved["id"]
        assert result["preview"]["final_customer_price"] == (129.8 if saved["base_fare"] == 100 else 566.4)
    for data, saved in zip(rows, created):
        edited = dict(data, base_fare=data["base_fare"]+10, expected_version=1)
        url = "/pricing-controls/rules/" + str(saved["id"])
        assert c.put(url, json=edited).json()["version"] == 2
        assert c.put(url, json=edited).status_code == 409
        data.update(base_fare=edited["base_fare"])
        actual = c.get("/pricing-controls/rules?port_id=1").json()
        assert {x["vessel_classification"]: x["base_fare"] for x in actual} == {
            x["vessel_classification"]: x["base_fare"] for x in rows}


def test_vc29_to_31_operations(api):
    c, db, _, _ = api
    source = post(c, "rules", rule("COASTAL"))
    other = post(c, "rules", rule("FOREIGN_GOING"))
    duplicate = post(c, f"rules/{source['id']}/duplicate", {})
    assert duplicate["vessel_classification"] == "COASTAL" and not duplicate["is_active"]
    post(c, f"rules/{source['id']}/archive", {})
    assert c.post("/pricing-controls/preview", json=rule("COASTAL")).status_code == 404
    assert post(c, "preview", rule("FOREIGN_GOING"))["rule"]["id"] == other["id"]
    audit = db.query(models.PricingAuditLog).filter_by(action="archive").one()
    assert audit.current_values["vessel_classification"] == "COASTAL"
    audit.previous_values = {k:v for k,v in audit.previous_values.items() if k != "vessel_classification"}
    db.commit()
    post(c, f"history/{audit.id}/restore", {})
    restored = post(c, "preview", rule("COASTAL"))["rule"]
    assert restored["version"] == 3 and restored["vessel_classification"] == "COASTAL"


def test_vc32_vc65_copy_and_scoped_plans(api):
    c, _, user, snapshot = api
    for cls in ("COASTAL", "FOREIGN_GOING"):
        post(c, "rules", rule(cls, snapshot["durations"][0]["id"]))
        post(c, "rules", rule(cls))
    post(c, "rules", dict(rule("COASTAL"), provider_type="partner_drivers"))
    for _ in range(2):
        counts = post(c, "bulk-copy", dict(source_port_id=1, target_port_id=2, modules=["pricing_rules"]))
        assert counts["rules_by_class"] == {"COASTAL": 3, "FOREIGN_GOING": 2}
    target = c.get("/pricing-controls/rules?port_id=2").json()
    assert len(target) == 5 and all(r["vehicle_category_id"] == 2 for r in target)
    assert {r["duration_name"] for r in target if r["duration_id"]} == {snapshot["durations"][0]["name"]}
    user.role = "aggregator"
    user.aggregator_profile = SimpleNamespace(id=1, provider_type="aggregator", operating_port_id=2,
                                              operating_port=None, company_name="Fleet")
    result = c.get("/pricing-plans").json()
    for section in ("package_trip_rules", "coordinated_transfer_rules"):
        assert len(result[section]) == 2
        assert all(r["vehicle_category_id"] == 2 for r in result[section])
        assert {r["vessel_classification"]:r["price_per_extra_hour"] for r in result[section]} == {
            "COASTAL": 50, "FOREIGN_GOING": 100}
    assert c.post("/pricing-controls/rules", json=rule("COASTAL")).status_code == 403


def test_preview_cheapest_within_class_and_duration_fallback(api):
    c, _, _, snapshot = api
    data = rule("FOREIGN_GOING")
    post(c, "rules", rule("COASTAL"))
    first = post(c, "rules", data)
    post(c, "rules", dict(data, base_fare=999))
    assert post(c, "preview", data)["rule"]["id"] == first["id"]
    generic = post(c, "rules", dict(data, ride_type_code="package_trip"))
    duration = snapshot["durations"][0]["id"]
    post(c, "rules", rule("COASTAL", duration))
    assert post(c, "preview", rule("FOREIGN_GOING", duration))["rule"]["id"] == generic["id"]
    for cls in (None, "INVALID"):
        assert c.post("/pricing-controls/rules", json=rule(cls)).status_code == 422
