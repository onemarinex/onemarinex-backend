"""The live welfare dashboard: approved scope only, shared figures, and nothing hidden recoverable by subtraction."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

import app.db.base  # noqa: F401
from app.api.v1 import routes_supplies, routes_welfare_calls as routes
from app.api.v1.routes_auth import get_current_user
from app.db.models.crew_profile import CrewProfile
from app.db.models.port import Port
from app.db.models.port_geography import PortGeography
from app.db.models.port_rule import PortRule
from app.db.models.user import User
from app.db.models.vessel import Vessel
from app.db.models.vessel_call import VesselCall
from app.db.models.welfare_feedback import WelfareFeedback
from app.db.models.welfare_facility import (WelfareFacility, WelfareFacilityOperator, WelfareFacilityPortLink,
    WelfareFacilityService)
from app.db.models.welfare_organization import WelfareMembership, WelfareOrganization, WelfareScope, WelfareScopePort
from app.db.models.welfare_profile import WelfareProfileAudit
from app.db.models.welfare_visit import WelfareVisit, WelfareVisitReview
from app.db.session import get_db
from app.services import welfare_activity
from app.services.shore_leave_figures import Journey

ALL = {"modules": ["overview", "operations", "facilities", "utilization"], "data_categories": ["calls", "facility_registry", "facility_visits"],
       "aggregate_levels": ["port", "call", "facility"]}


@pytest.fixture
def api(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    for model in (User, Port, PortGeography, PortRule, CrewProfile, Vessel, VesselCall, WelfareFeedback, WelfareOrganization, WelfareMembership, WelfareScope,
                  WelfareScopePort, WelfareProfileAudit, WelfareFacilityOperator, WelfareFacility, WelfareFacilityPortLink,
                  WelfareFacilityService, WelfareVisit, WelfareVisitReview):
        model.__table__.create(engine)
    now = datetime.now(timezone.utc)
    with Session(engine) as db:
        db.add_all([User(id=1, name="Asha", email="member@example.invalid", hashed_password="x")]
                   + [Port(id=i, name=name, code=name, canonical_key=name) for i, name in enumerate(["One", "Two", "Three"], 1)]
                   + [PortRule(port_name=name, timezone="Asia/Kolkata") for name in ("One", "Two", "Three")]
                   + [WelfareOrganization(id=1, legal_name="Org", normalized_name="ORG", status="ACTIVE", verified_at=now, verified_by_user_id=1)])
        db.flush()
        db.add_all([PortGeography(port_id=i, country_code="IN", evidence_reference="reviewed", updated_by_user_id=1) for i in (1, 2, 3)]
                   + [WelfareMembership(organization_id=1, user_id=1, role="ANALYST", enabled=True),
                      WelfareScope(organization_id=1, countries=["IN"], export_allowed=True, effective_from=now - timedelta(days=1), **ALL)])
        db.flush()
        db.add_all([WelfareScopePort(organization_id=1, port_id=i) for i in (1, 2)])  # port 3 is never approved
        left = lambda n, port, at: VesselCall(id=n, vessel_name=f"Ship {n}", port_id=port, status="SAILED",
                                             started_at=at - timedelta(days=40), ended_at=at)  # counted in the month it left, not when it arrived
        db.add_all([left(1, 1, datetime(2025, 1, 31, 18, 0, tzinfo=timezone.utc)),  # 23:30 on 31 January at the port
                    left(2, 1, datetime(2025, 1, 31, 19, 0, tzinfo=timezone.utc)),  # 00:30 on 1 February
                    left(3, 2, datetime(2025, 1, 15, tzinfo=timezone.utc)),
                    left(4, 3, datetime(2025, 1, 15, tzinfo=timezone.utc))])
        db.commit()
        crowd = lambda call, people, minutes: Journey(call, people, frozenset(f"{call}-{i}" for i in range(people)), minutes, minutes, ())
        monkeypatch.setattr(welfare_activity, "collect", lambda db, calls: (
            [j for j in (crowd(1, 10, 100), crowd(2, 1, 50), crowd(3, 8, 200), crowd(4, 9, 999)) if j.call_id in {c.id for c in calls}],
            {c.id: (20, 10, False) for c in calls}))
        monkeypatch.setattr("app.services.welfare_disclosure.threshold", lambda: 5)
        monkeypatch.setattr(welfare_activity, "threshold", lambda: 5)
        monkeypatch.setattr(routes_supplies, "welfare_qr_enabled", lambda db, port: port == 1)
        app = FastAPI()
        app.include_router(routes.router, prefix="/org/{organization_id}")
        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1)
        with TestClient(app) as client:
            yield client, db
    engine.dispose()


def scope(db, **changes):
    row = db.get(WelfareScope, 1)
    for key, value in changes.items():
        setattr(row, key, value)
    db.commit()


def test_activity_adds_up_and_a_hidden_average_cannot_be_subtracted(api):
    client, _ = api
    body = client.get("/org/1/activity", params={"end_month": "2025-02", "months": 2}).json()
    assert body["months"] == ["2025-01", "2025-02"] and not body["live"]
    assert (body["total"]["calls"], body["total"]["passenger_journeys"], body["total"]["vessels"]) == (3, 19, 3)
    assert body["total"]["utilisation_percent"] == pytest.approx(19 * 100 / 60)  # raw totals first, never an average of ports
    assert [row["calls"] for row in body["trend"]] == [2, 1] and [row["calls"] for row in body["ports"]] == [2, 1]
    # One person in February: hidden there, and in every total that contains it.
    assert body["trend"][0]["full_duration"]["minutes"] == 150
    assert body["trend"][1]["full_duration"]["withheld"] and body["total"]["full_duration"]["withheld"]
    assert body["ports"][0]["full_duration"]["withheld"] and body["ports"][1]["full_duration"]["minutes"] == 200
    calls = client.get("/org/1/port-calls", params={"end_month": "2025-02", "months": 2}).json()
    assert len(calls) == body["total"]["calls"] and {row["port"] for row in calls} == {"One", "Two"}


def test_every_dataset_needs_its_own_grant_and_an_approved_port(api):
    client, db = api
    month = {"end_month": "2025-01"}
    paths = {"activity": "overview", "activity?section=operations": "operations", "port-calls": "operations", "facility-visits": "utilization"}
    for path, module in paths.items():
        url = f"/org/1/{path}"
        assert client.get(url, params=month | ({"section": "operations"} if "?" in path else {})).status_code == 200
        assert client.get(url.split("?")[0], params={**month, "port_id": 3}).status_code == 403
        assert client.get(url.split("?")[0].replace("/1/", "/2/"), params=month).status_code == 404
        scope(db, modules=[m for m in ALL["modules"] if m != module])
        assert client.get(url.split("?")[0], params=month | ({"section": "operations"} if "?" in path else {})).status_code == 403
        scope(db, modules=ALL["modules"])
    scope(db, aggregate_levels=["port"])
    assert client.get("/org/1/port-calls", params=month).status_code == 403


def test_visits_are_shown_only_when_every_group_is_large_enough(api):
    client, db = api
    db.add_all([User(id=i, email=f"c{i}@example.invalid", hashed_password="x") for i in range(10, 17)])
    db.add_all([WelfareFacility(id=i, canonical_name=f"Centre {i}", facility_type="CENTRE", publication_state="PUBLISHED",
        verification_state="HEYPORTS_VERIFIED", verified_by_user_id=1, verified_at=datetime.now(timezone.utc),
        source_reference="https://example.invalid/e", created_by_user_id=1, updated_by_user_id=1) for i in (1, 2, 3)])
    db.flush()
    db.add_all([CrewProfile(id=i, user_id=i, full_name="Crew", rank="Crew", nationality="IN") for i in range(10, 17)])
    db.add_all([WelfareFacilityPortLink(facility_id=1, port_id=1), WelfareFacilityPortLink(facility_id=2, port_id=2), WelfareFacilityPortLink(facility_id=3, port_id=3)])
    db.flush()
    at = datetime(2025, 1, 10, tzinfo=timezone.utc)
    visit = lambda facility, crew, day=0: WelfareVisit(facility_id=facility, crew_profile_id=crew, checkin_request_key=f"{facility}-{crew}-{day}",
        checkin_at=at + timedelta(days=day), checkout_at=at + timedelta(days=day, hours=2), status="COMPLETED")
    first = [visit(1, crew) for crew in range(10, 16)] + [visit(1, 10, 1)]
    db.add_all(first + [visit(3, crew) for crew in range(10, 16)])
    db.flush()
    db.add_all([WelfareVisitReview(visit_id=v.id, rating=5, comment="private words") for v in first[:2]])
    db.commit()
    params = {"end_month": "2025-01"}
    body = client.get("/org/1/facility-visits", params=params)
    assert "private words" not in body.text
    total = body.json()["total"]
    assert (total["check_ins"], total["visitors"], total["repeat_visits"], total["average_minutes"]) == (7, 6, 1, 120)
    assert total["ratings"] is None and total["distribution"] is None  # two raters are too few
    assert [row["name"] for row in body.json()["facilities"]] == ["Centre 1", "Centre 2"]  # never the unapproved port's
    assert body.json()["facilities"][1]["withheld"]  # an empty group reads the same as a protected one
    db.add(visit(2, 16))
    db.commit()
    body = client.get("/org/1/facility-visits", params=params).json()
    assert body["facilities"][0]["check_ins"] == 7 and body["facilities"][1]["withheld"] and body["total"]["withheld"]
    one = client.get("/org/1/facility-visits", params={**params, "facility_id": 1}).json()
    assert [row["name"] for row in one["facilities"]] == ["Centre 1"] and one["total"]["check_ins"] == 7
    assert client.get("/org/1/facility-visits", params={**params, "facility_id": 3}).json()["facilities"] == []


def test_reports_need_the_export_right_and_are_recorded(api):
    client, db = api
    body = {"template": "National Welfare", "format": "pdf", "sections": [1, 0, 0], "end_month": "2025-01", "months": 1}
    made = client.post("/org/1/reports", json=body)
    assert made.status_code == 200, made.text
    seen = client.get("/org/1/activity", params={"end_month": "2025-01"}).json()
    assert made.json()["data"]["overview"] == seen and made.json()["sections"] == [0, 1]  # the report reconciles with the screen
    history = client.get("/org/1/reports").json()
    assert history["total"] == 1 and (history["items"][0]["generated_by"], history["items"][0]["format"]) == ("Asha", "pdf")
    assert client.post("/org/1/reports", json={**body, "sections": [4]}).status_code == 403  # section outside the scope
    assert client.post("/org/1/reports", json={**body, "port_id": 3}).status_code == 403
    scope(db, export_allowed=False)
    assert client.post("/org/1/reports", json=body).status_code == 403 and client.get("/org/1/reports").status_code == 403
    scope(db, export_allowed=True)
    db.query(WelfareMembership).one().role = "VIEWER"
    db.commit()
    assert client.post("/org/1/reports", json=body).status_code == 403 and client.get("/org/1/reports").status_code == 403
    assert db.query(WelfareProfileAudit).count() == 1


def test_crew_ashore_is_a_snapshot_of_now_and_small_groups_are_withheld(api, monkeypatch):
    client, db = api
    now = datetime.now(timezone.utc)
    for port in (1, 2):
        db.add(Vessel(id=port, name=f"Now {port}", imo_number=f"900000{port}", vessel_type="Bulk Carrier", status="active"))
        db.flush()
        db.add(VesselCall(id=10 + port, vessel_id=port, vessel_name=f"Now {port}", port_id=port, status="ARRIVED", started_at=now - timedelta(days=1)))
    db.commit()
    out = {11: 7, 12: 0, 1: 9}  # call 1 sailed long ago: a trip never closed there is not crew ashore now
    monkeypatch.setattr(welfare_activity, "collect", lambda db, calls: (
        [Journey(c.id, 9, frozenset([str(c.id)]), None, None, (), out.get(c.id, 0)) for c in calls], {c.id: None for c in calls}))
    ask = lambda **params: client.get("/org/1/activity", params={"end_month": now.strftime("%Y-%m"), "section": "operations", **params}).json()["ashore_now"]
    assert ask() == {"people": 7, "withheld": False}
    assert ask(port_id=2) == {"people": 0, "withheld": False}
    out[12] = 2
    assert ask() == ask(port_id=2) == {"people": None, "withheld": True}  # the total would give the two away
    assert ask(port_id=1)["people"] == 7
    assert ask(end_month="2025-01") is None


def test_survey_coverage_counts_who_answered_over_everyone_onboard(api, monkeypatch):
    client, db = api
    url, params = "/org/1/survey-coverage", {"end_month": "2025-02", "months": 2}
    assert client.get(url, params=params).status_code == 403
    scope(db, modules=[*ALL["modules"], "participation"], data_categories=[*ALL["data_categories"], "survey"])
    assert client.get(url, params={**params, "port_id": 3}).status_code == 403
    monkeypatch.setattr(welfare_activity, "crew_size", lambda db, call: None if call.id == 2 else (20, 10, False))
    ask = lambda **more: client.get(url, params={**params, **more}).json()
    assert ask() == {"withheld": False, "answered": 0, "onboard": 40, "percent": 0}
    db.add_all([User(id=i, email=f"s{i}@example.invalid", hashed_password="x", welfare_publication_opt_out=i == 29) for i in range(20, 30)])
    db.flush()
    said = lambda user, call: WelfareFeedback(user_id=user, vessel_call_id=call, port_id=1, answers={"went_ashore": "YES"}, message="private words")
    # Two entries by one person are one; opting out removes someone; a call without a crew list is on neither side.
    db.add_all([said(i, 1) for i in (*range(20, 28), 20, 29)] + [said(i, 2) for i in range(20, 28)] + [said(i, 4) for i in range(20, 28)])
    db.commit()
    assert ask() == {"withheld": False, "answered": 8, "onboard": 40, "percent": 20}
    db.add(said(20, 3))
    db.commit()
    assert ask() == {"withheld": True, "answered": None, "onboard": None, "percent": None}
    assert ask(port_id=1)["percent"] == 40
    db.add_all([said(i, 1) for i in range(30, 40)])  # 18 of 20: the two who did not answer would stand out
    db.add_all([User(id=i, email=f"s{i}@example.invalid", hashed_password="x") for i in range(30, 40)])
    db.commit()
    assert ask(port_id=1)["withheld"]
