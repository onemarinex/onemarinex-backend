"""PM-T12: reviewed compatibility rollout changes no identities/history implicitly."""
import copy
import importlib.util
import os
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

import app.db.base
from app.db.base import Base
from app.db.models.agent_profile import AgentProfile
from app.db.models.port import Port
from app.db.models.port_rule import PortRule
from app.db.models.report_snapshot import ReportSnapshot
from app.db.models.shipping_company import CompanyAuditEvent
from app.db.models.user import User
from app.db.models.vessel_call import VesselCall
from app.api.v1.routes_ports import crew_available
from app.services.port_time import strict_port_timezone

spec = importlib.util.spec_from_file_location("rollout_ports", Path(__file__).parents[1]/"scripts/rollout_port_registry.py")
rollout = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rollout)


@pytest.fixture(params=["sqlite", "postgresql"])
def context(request):
    if request.param == "postgresql":
        from app.db.session import engine
        if (engine.url.host, engine.url.port, engine.url.database) != ("127.0.0.1", 55957, "company_ops_fixture") or not os.environ.get("PGOPTIONS", "").startswith("-csearch_path=p0_http_"):
            pytest.skip("Needs the designated disposable-schema PostgreSQL harness")
        connection = engine.connect()
        outer = connection.begin()
        session = Session(bind=connection, join_transaction_mode="create_savepoint")
    else:
        engine = create_engine("sqlite://")
        Base.metadata.create_all(engine)
        session = Session(engine)
    with session as db:
        admin = User(email="admin@fixture.invalid", role="superadmin", hashed_password="x")
        db.add(admin); db.flush()
        ports = [Port(name="Visakhapatnam", code="vz", is_active=True),
                 Port(name="Mumbai", code="mb", is_active=True),
                 Port(name="Kochi", code="ki", is_active=False)]
        db.add_all(ports); db.flush()
        for port in ports:
            port.crew_visible = None
            db.add(PortRule(port_name=port.code, timezone="Asia/Kolkata"))
        db.flush()
        agency = AgentProfile(user_id=admin.id, agency_name="Fixture Agency", location="Vizag", assigned_port=ports[0].code)
        db.add(agency); db.flush()
        call = VesselCall(vessel_name="Fixture Vessel", port_id=ports[0].id, port_name=ports[0].code, port_timezone="Asia/Kolkata", agency_id=agency.id)
        db.add(call); db.flush()
        report = ReportSnapshot(report_kind="SOS", source_id=123, source_reference="SOS-123", agency_id=agency.id,
                                vessel_call_id=call.id, generated_by_user_id=admin.id,
                                payload={"original_port": ports[0].code}, payload_sha256="a"*64)
        db.add(report); db.commit()
        yield db, admin, ports, agency, call, report
    if request.param == "postgresql":
        outer.rollback()
        connection.close()
    else:
        engine.dispose()


def manifest(db, ports):
    return {"ports": [{"port_id": port.id, "expected": rollout.snapshot(db, port),
                       "updates": {"crew_visible": i == 0, "country_code": "IN"},
                       "evidence_reference": f"reviewed-port-record-{port.id}"}
                      for i, port in enumerate(ports)]}


def test_preview_has_zero_writes_and_apply_retains_inventory_and_report(context):
    db, admin, ports, agency, call, report = context
    initial_count = db.query(CompanyAuditEvent).count()
    review = manifest(db, ports)
    identity = [(p.id, p.name, p.code, p.canonical_key) for p in ports]
    links = (agency.id, agency.assigned_port, call.id, call.port_id, call.port_name, call.port_timezone, report.payload, report.payload_sha256)
    statements = []
    listener = lambda *_args: statements.append(_args[2])
    event.listen(db.get_bind(), "before_cursor_execute", listener)
    try:
        plan = rollout.verified_rollout(db, review, actor_user_id=admin.id)
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", listener)
    assert all(item["changed"] for item in plan)
    assert not any(s.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for s in statements)
    assert db.query(CompanyAuditEvent).count() == initial_count
    rollout.verified_rollout(db, review, actor_user_id=admin.id, apply=True)
    db.commit()
    assert [(p.id, p.name, p.code, p.canonical_key) for p in ports] == identity
    assert (agency.id, agency.assigned_port, call.id, call.port_id, call.port_name, call.port_timezone, report.payload, report.payload_sha256) == links
    assert [p.id for p in ports if crew_available(p, strict_port_timezone(db, port_id=p.id))] == [ports[0].id]
    audit = db.query(CompanyAuditEvent).filter_by(action="port_registry_rollout").all()
    assert len(audit) == 3 and all(row.actor_user_id == admin.id and row.evidence_reference for row in audit)
    again = rollout.verified_rollout(db, review, actor_user_id=admin.id, apply=True)
    db.commit()
    assert not any(item["changed"] for item in again)
    assert db.query(CompanyAuditEvent).count() == initial_count + 3


@pytest.mark.parametrize("bad", ["identity", "duplicate", "missing", "stale", "evidence", "unauthorized", "invalid_zone"])
def test_invalid_reviewed_subset_has_zero_writes(context, bad):
    db, admin, ports, *_ = context
    initial_count = db.query(CompanyAuditEvent).count()
    review = manifest(db, ports)
    actor = admin.id
    if bad == "identity": review["ports"][0]["updates"]["name"] = "Do not rename"
    if bad == "duplicate": review["ports"].append(copy.deepcopy(review["ports"][0]))
    if bad == "missing": review["ports"][-1]["port_id"] = -1
    if bad == "stale": review["ports"][-1]["expected"]["name"] = "Old name"
    if bad == "evidence": review["ports"][-1]["evidence_reference"] = ""
    if bad == "unauthorized": actor = -1
    if bad == "invalid_zone": review["ports"][-1]["updates"]["timezone"] = "Unknown/Zone"
    before = [rollout.snapshot(db, p) for p in ports]
    with pytest.raises(ValueError):
        rollout.verified_rollout(db, review, actor_user_id=actor, apply=True)
    assert [rollout.snapshot(db, p) for p in ports] == before
    assert db.query(CompanyAuditEvent).count() == initial_count


def test_timezone_metadata_is_explicit_and_unlisted_ports_are_untouched(context):
    db, admin, ports, *_ = context
    initial_count = db.query(CompanyAuditEvent).count()
    port = ports[1]
    review = {"ports": [{"port_id": port.id, "expected": rollout.snapshot(db, port),
                         "updates": {"timezone": "Asia/Kolkata", "country_code": "IN", "crew_visible": False},
                         "evidence_reference": "review-country-and-clock"}]}
    untouched = rollout.snapshot(db, ports[0])
    rollout.verified_rollout(db, review, actor_user_id=admin.id, apply=True)
    db.commit()
    assert rollout.snapshot(db, ports[0]) == untouched
    assert db.query(CompanyAuditEvent).count() == initial_count + 1
