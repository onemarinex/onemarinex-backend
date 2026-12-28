"""Port-local report clocks and boundaries; PostgreSQL uses only an isolated schema."""
import io
import os
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app.services.report_time import local_period, stamp, period


def test_local_midnights_and_dst_day_lengths():
    india = local_period(date(2026, 10, 15), date(2026, 10, 16), "Asia/Kolkata")
    dubai = local_period(date(2026, 10, 15), date(2026, 10, 16), "Asia/Dubai")
    assert india.start.isoformat() == "2026-10-14T18:30:00+00:00"
    assert dubai.start.isoformat() == "2026-10-14T20:00:00+00:00"
    spring = local_period(date(2026, 3, 8), date(2026, 3, 9), "America/New_York")
    autumn = local_period(date(2026, 11, 1), date(2026, 11, 2), "America/New_York")
    assert spring.end-spring.start == timedelta(hours=23)
    assert autumn.end-autumn.start == timedelta(hours=25)


def test_presentation_never_uses_device_or_fabricated_port_clock():
    instant = "2026-10-15T20:00:00Z"
    assert stamp(instant, timezone_name="Asia/Kolkata") == "16 Oct 2026 01:30 (Asia/Kolkata, +05:30)"
    assert stamp(instant, timezone_name="Asia/Dubai") == "16 Oct 2026 00:00 (Asia/Dubai, +04:00)"
    assert stamp(instant) == "Port timezone unavailable"
    assert stamp(instant, timezone_name="Invalid/Port") == "Port time unavailable"
    assert stamp("2026-10-15T20:00:00", timezone_name="Asia/Dubai") == "Time unavailable"
    assert period({"period": {"start": "2026-10-14T20:00:00Z", "end": "2026-10-15T20:00:00Z"}, "port_timezone": "Asia/Dubai"}) == "15 Oct 2026 - 15 Oct 2026 (Asia/Dubai)"
    before = stamp("2026-11-01T05:30:00Z", timezone_name="America/New_York")
    after = stamp("2026-11-01T06:30:00Z", timezone_name="America/New_York")
    assert "01:30" in before and "-04:00" in before
    assert "01:30" in after and "-05:00" in after


def test_csv_and_pdf_use_each_record_port_and_leave_unknown_unavailable():
    PdfReader = pytest.importorskip("pypdf").PdfReader
    from fixtures.reporting.company_report_samples import payload
    from app.services.company_pdf import render_report
    from app.api.v1.routes_company_reports import rows_for
    data = payload("FLEET", vessels=2, ports=2)
    data.update(metric_version="test", coverage={"recorded_calls": 4})
    data["port_timezones"] = [{"port_id": 1, "timezone": "Asia/Kolkata"}, {"port_id": 2, "timezone": "Asia/Dubai"}]
    for index, call in enumerate(data["calls"]):
        call["eta"] = call["started_at"] = "2026-10-15T19:00:00Z"
        call["etd"] = None
        call["agent"] = "Fixture"
        call["port_timezone"] = "Asia/Kolkata" if index % 2 == 0 else "Asia/Dubai"
    csv = str(rows_for(data))
    assert "16 Oct 2026 00:30 (Asia/Kolkata, +05:30)" in csv
    assert "15 Oct 2026 23:00 (Asia/Dubai, +04:00)" in csv
    assert "UTC" not in csv
    pdf = render_report(data, {"sections": ["detailed_tables", "appendix"]})
    output = " ".join(page.extract_text() for page in PdfReader(io.BytesIO(pdf)).pages)
    assert "UTC" not in output and "Asia/Kolkata" in output and "Asia/Dubai" in output
    assert "16 Oct 2026" in output and "15 Oct 2026" in output
    data["calls"][0]["port_timezone"] = None
    assert "Port timezone unavailable" in str(rows_for(data))



def test_reports_print_the_shared_shore_leave_figures_and_name_the_complete_data_subset():
    PdfReader = pytest.importorskip("pypdf").PdfReader
    from fixtures.reporting.company_report_samples import payload
    from app.services.company_pdf import render_report
    from app.services.shore_leave_figures import figures
    from app.api.v1.routes_company_reports import rows_for
    data = payload("FLEET", vessels=1, ports=1)
    data.update(metric_version="test", coverage={"recorded_calls": 2})
    for call in data["calls"]:
        call.update(eta=None, etd=None, agent="Fixture")
    # Two calls, one without a crew list: no figure for all calls, and a labelled one for the other.
    data["operations"]["shore_leave"] = {**figures([], {1: (20, 20, False), 2: None}), "live": False}
    pdf = render_report(data, {"sections": ["shore_leave"]})
    output = " ".join(" ".join(page.extract_text() for page in PdfReader(io.BytesIO(pdf)).pages).split())
    assert "Booked rides" in output and "Not yet returned" in output
    assert "Utilisation for all calls is unavailable. For the 1 of 2 calls with a crew list it is 0.0%." in output
    rows = dict(rows_for(data))
    assert rows["Shore leave progress returned"] == "0" and rows["Shore leave utilisation percent"] == "Unavailable"
    assert not any("{" in value for value in map(str, rows.values()))


@pytest.fixture
def fixture_http(monkeypatch):
    url = os.environ.get("COMPANY_REPORT_TIME_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set COMPANY_REPORT_TIME_TEST_DATABASE_URL to the designated disposable fixture")
    parsed = make_url(url)
    if (parsed.get_backend_name(), parsed.host, parsed.port, parsed.database, parsed.username) != ("postgresql", "127.0.0.1", 55957, "company_ops_fixture", "fixture"):
        pytest.fail("Refusing to run outside the designated disposable fixture")
    from app.db.base import Base
    from app.db.session import get_db
    import test_company_operations_http as operations
    import test_company_disclosure_reports_http as disclosure
    from app.api.v1 import routes_company_administration
    from app.db.models.port_rule import PortRule
    schema = f"test_report_clock_{uuid4().hex}"
    control = create_engine(url)
    with control.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema} -clock_timeout=5000 -cstatement_timeout=20000"})
    api = None
    try:
        Base.metadata.create_all(engine)
        from test_welfare_onboarding_migration import revision
        with engine.begin() as connection:
            migration = revision("l8a9b0c1d2e3_independent_fleet_registry.py", connection)
            statements = []
            migration.op = type("Capture", (), {"execute": lambda self, sql: statements.append(str(sql))})()
            migration.upgrade()
            sql = statements[0]
            connection.execute(text(sql[sql.index("CREATE OR REPLACE FUNCTION canonical_fleet_imo"):sql.index("CREATE OR REPLACE FUNCTION guard_company_fleet_identity")]))
        monkeypatch.setattr(operations, "engine", engine)
        monkeypatch.setattr(operations, "SessionLocal", sessionmaker(bind=engine))
        api = disclosure.DisclosureHTTP()
        api.setUp()
        api.client.app.dependency_overrides[get_db] = lambda: api.db
        api.client.app.include_router(routes_company_administration.router, prefix="/api/v1/shipping-company")
        api.call.port_name = api.port.name
        assert api.db.query(PortRule).filter_by(port_name=api.port.name).one().timezone == "Asia/Kolkata"
        api.db.commit()
        yield api
    finally:
        if api is not None:
            api.tearDown()
        engine.dispose()
        with control.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        control.dispose()


def report_body(**extra):
    return {"report_type": "WELFARE", "start": "2026-10-15T00:00:00Z", "end": "2026-10-16T00:00:00Z",
            "local_start_date": "2026-10-15", "local_end_date": "2026-10-16", **extra}


def test_multiport_calendar_filters_before_union_aggregation(fixture_http):
    from app.db.models.port import Port
    from app.db.models.port_rule import PortRule
    from app.db.models.vessel_call import VesselCall
    from app.db.models.vessel import Vessel
    from app.db.models.shipping_company import VesselRoleClaim
    api = fixture_http
    second_port = Port(name="Dubai fixture", code="DUBAI-FIXTURE")
    api.db.add(second_port); api.db.flush()
    api.db.add(PortRule(port_name=second_port.name, timezone="Asia/Dubai"))
    other_vessel = Vessel(name="Second fixture vessel", imo_number="CLOCK-FIXTURE-2", vessel_type="Bulk Carrier", status="Active", agent_id=api.agent.id)
    api.db.add(other_vessel); api.db.flush()
    api.db.add(VesselRoleClaim(company_id=api.company.id, vessel_id=other_vessel.id, role="ISM_MANAGER", status="APPROVED", effective_start=datetime(2026, 1, 1, tzinfo=timezone.utc)))
    second_call = VesselCall(vessel_id=other_vessel.id, agency_id=api.agency.id, port_id=second_port.id,
        vessel_name=api.vessel.name, port_name=second_port.name, started_at=datetime(2026, 1, 1, tzinfo=timezone.utc))
    api.db.add(second_call); api.db.commit()
    moment = datetime(2026, 10, 15, 19, tzinfo=timezone.utc)
    api.booking(created_at=moment, trip_started_at=moment, trip_completed_at=moment+timedelta(minutes=10))
    api.booking(vessel_id=other_vessel.id, vessel_call_id=second_call.id, created_at=moment, trip_started_at=moment, trip_completed_at=moment+timedelta(minutes=10))
    result = api.request("POST", "/api/v1/shipping-company/report-centre/preview", api.admin, report_body()).json()
    choices = api.request("GET", "/api/v1/shipping-company/report-centre/calls?local_start_date=2026-10-15&local_end_date=2026-10-16", api.admin).json()
    assert choices["total"] == 2
    assert result["operations"]["crew_participation"] == 3
    assert result["summary"]["booked_rides"] == 1
    windows = {row["port_id"]: row for row in result["port_periods"]}
    assert windows[api.port.id]["end"] == "2026-10-15T18:30:00+00:00"
    assert windows[second_port.id]["end"] == "2026-10-15T20:00:00+00:00"
    assert result["local_calendar_period"] == {"start": "2026-10-15", "end": "2026-10-16"}
    assert {row["port_timezone"] for row in result["calls"]} == {"Asia/Kolkata", "Asia/Dubai"}
    # Existing absolute instant callers retain exact instant semantics.
    absolute = report_body(start="2026-10-15T19:00:00Z", end="2026-10-15T19:01:00Z")
    absolute.pop("local_start_date"); absolute.pop("local_end_date")
    instant_result = api.request("POST", "/api/v1/shipping-company/report-centre/preview", api.admin, absolute).json()
    assert instant_result["operations"]["crew_participation"] == 6


def test_dst_calendar_report_includes_twenty_fifth_hour_and_retains_frozen_zone(fixture_http):
    from app.db.models.port_rule import PortRule
    api = fixture_http
    rule = api.db.query(PortRule).one(); rule.timezone = "America/New_York"; api.db.commit()
    moment = datetime(2026, 11, 2, 4, 30, tzinfo=timezone.utc)
    api.booking(created_at=moment, trip_started_at=moment, trip_completed_at=moment+timedelta(minutes=10))
    body = report_body(start="2026-11-01T00:00:00Z", end="2026-11-02T00:00:00Z", local_start_date="2026-11-01", local_end_date="2026-11-02")
    saved = api.request("POST", "/api/v1/shipping-company/report-centre", api.admin, body, 201).json()
    assert saved["payload"]["operations"]["crew_participation"] == 3
    window = saved["payload"]["port_periods"][0]
    assert window["start"] == "2026-11-01T04:00:00+00:00" and window["end"] == "2026-11-02T05:00:00+00:00"
    api.request("GET", f"/api/v1/shipping-company/report-centre/{saved['id']}", api.admin)
    rule.timezone = "Asia/Dubai"; api.db.commit()
    reopened = api.request("GET", f"/api/v1/shipping-company/report-centre/{saved['id']}", api.admin).json()
    assert reopened["payload_sha256"] == saved["payload_sha256"]
    assert reopened["payload"] == saved["payload"]
    assert reopened["payload"]["port_periods"][0]["timezone"] == "America/New_York"


def test_unknown_zone_and_unpaired_calendar_dates_fail_without_writes(fixture_http):
    from app.db.models.port_rule import PortRule
    from app.db.models.company_disclosure import CompanyManagementReport
    api = fixture_http
    api.db.query(PortRule).delete(); api.db.commit()
    api.request("POST", "/api/v1/shipping-company/report-centre/preview", api.admin, report_body(), status=422)
    body = report_body(); body.pop("local_end_date")
    api.request("POST", "/api/v1/shipping-company/report-centre/preview", api.admin, body, status=422)
    assert api.db.query(CompanyManagementReport).count() == 0


def test_safety_and_global_activity_use_explicit_local_port_clocks(fixture_http):
    from app.db.models.shipping_company import CompanyAuditEvent
    from app.db.models.port import Port
    from app.db.models.port_rule import PortRule
    from app.db.models.vessel_call import VesselCall
    api = fixture_http
    moment = datetime(2026, 10, 15, 19, tzinfo=timezone.utc)
    api.case.created_at = moment; api.db.commit(); api.escalation()
    url = "/api/v1/shipping-company/safety-escalations?local_start_date=2026-10-15&local_end_date=2026-10-16"
    assert api.request("GET", url, api.admin).json()["total"] == 0
    assert api.request("GET", "/api/v1/shipping-company/safety-escalations?local_start_date=2026-10-16&local_end_date=2026-10-17", api.admin).json()["total"] == 1
    api.db.add(CompanyAuditEvent(company_id=api.company.id, actor_user_id=api.admin.id, target_type="company_branding", target_id=api.company.id, action="logo_updated", created_at=moment))
    api.db.commit()
    activity = "/api/v1/shipping-company/activity?local_start_date=2026-10-15&local_end_date=2026-10-16"
    assert api.request("GET", activity, api.admin).json()["total"] == 0
    clock = api.request("GET", "/api/v1/shipping-company/activity", api.admin).json()
    assert clock["port_timezone"] == "Asia/Kolkata"
    another = Port(name="Other clock", code="OTHER-CLOCK"); api.db.add(another); api.db.flush()
    api.db.add(PortRule(port_name=another.name, timezone="Asia/Dubai"))
    api.db.add(VesselCall(vessel_id=api.vessel.id, agency_id=api.agency.id, port_id=another.id, vessel_name=api.vessel.name, port_name=another.name, started_at=datetime(2026, 1, 1, tzinfo=timezone.utc), ended_at=datetime(2026, 9, 1, tzinfo=timezone.utc), status="DEPARTED"))
    api.db.commit()
    api.request("GET", activity, api.admin, status=422)
    result = api.request("GET", activity + f"&port_id={another.id}", api.admin).json()
    assert result["total"] == 1 and result["items"][0]["port_timezone"] == "Asia/Dubai"
