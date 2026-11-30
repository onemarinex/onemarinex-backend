"""Organization survey HTTP authorization and shared frozen-cohort contracts."""
import app.db.base  # noqa: F401
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.v1.routes_auth import get_current_user
from app.api.v1 import routes_welfare_survey_analytics as routes
from app.db.session import get_db
from app.db.models.port import Port
from app.db.models.port_rule import PortRule
from app.db.models.port_geography import PortGeography
from app.db.models.user import User
from app.db.models.welfare_feedback import WelfareFeedback
from app.db.models.welfare_organization import WelfareMembership, WelfareOrganization, WelfareScope, WelfareScopePort
from app.db.models.welfare_publication import WelfarePublishedResponse
from app.services.welfare_survey_analytics import scoped_survey_release
from app.services.welfare_publication import activate, freeze_next_month
from test_welfare_publication_catalogue import MODELS, add_source, at, responses

ORG_MODELS = (WelfareOrganization, WelfareMembership, WelfareScope, WelfareScopePort)
BASE = "/organizations/1/survey"
PARAMS = {"start_month": "2026-12", "end_month": "2027-02"}


def seed_organizations(db):
    now = datetime.now(timezone.utc)
    db.add_all([User(id=1, email="owner@example.test", hashed_password="fixture", role="shipping_company"),
        User(id=2, email="other@example.test", hashed_password="fixture")])
    db.flush()
    for port in range(1, 6):
        if db.get(Port, port) is None:
            db.add(Port(id=port, name=f"Reviewed {port}", code=f"reviewed{port}"))
    db.flush()
    db.add_all([PortRule(port_name=f"Reviewed {port}", timezone="Europe/London") for port in range(1, 6)])
    db.add_all([PortGeography(port_id=port, country_code="IN", evidence_reference="reviewed", updated_by_user_id=1) for port in range(1, 6)])
    for organization in (1, 2):
        db.add(WelfareOrganization(id=organization, legal_name=f"Welfare {organization}", normalized_name=f"WELFARE {organization}",
            status="ACTIVE", verified_at=now, verified_by_user_id=1))
        db.flush()
        db.add(WelfareScope(organization_id=organization, countries=["IN"], modules=["participation", "experience"],
            data_categories=["survey"], aggregate_levels=["port"], export_allowed=True,
            effective_from=now-timedelta(days=1)))
        db.add(WelfareMembership(organization_id=organization, user_id=1, role="ANALYST", enabled=True))
        for port in ((1, 2, 3, 4) if organization == 1 else (1,)):
            db.add(WelfareScopePort(organization_id=organization, port_id=port))
    db.commit()
    activate(db, at(11)); db.commit()
    first = responses(range(100, 106), 12)
    second = responses(range(100, 106), 12, 100, port=2)
    lone = responses([200], 12, 200, port=3)
    for row in first + second:
        row.answers.update(difficulty="NONE", satisfaction=5, barriers=[])
    add_source(db, first + second + lone)
    freeze_next_month(db, datetime(2027, 1, 2, tzinfo=timezone.utc)); db.commit()


def app_for(engine, actor):
    app = FastAPI()
    app.include_router(routes.router, prefix="/organizations/{organization_id}/survey")
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=actor["id"], role="shipping_company")
    def session():
        with Session(engine) as db:
            yield db
    app.dependency_overrides[get_db] = session
    return app


@pytest.fixture
def api():
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    for model in MODELS + ORG_MODELS:
        model.__table__.create(engine)
    actor = {"id": 1}
    with Session(engine) as db:
        seed_organizations(db)
        with TestClient(app_for(engine, actor)) as client:
            yield client, db, actor
    engine.dispose()


def get(client, path=BASE+"/participation", **params):
    return client.get(path, params={**PARAMS, **params})


def test_overlapping_organizations_share_frozen_union_and_mixed_workspace_user(api):
    client, db, actor = api
    all_ports = get(client)
    assert all_ports.status_code == 200, all_ports.text
    assert all_ports.headers["cache-control"] == "private, no-store"
    data = all_ports.json()
    assert data["summary"]["respondents"] == 6
    assert data["summary"]["responses"] == 12
    assert data["trends"][0]["month"] == "2026-12"
    assert data["trends"][0]["survey"]["respondents"] == 6
    assert data["trends"][1]["survey"]["respondents"] is None
    assert get(client, "/organizations/2/survey/participation").json()["summary"]["respondents"] == 6
    assert get(client, port_id=1).json()["summary"]["respondents"] == 6
    multi = get(client, port_ids=[1, 2, 1]).json()
    assert multi["summary"]["respondents"] == 6
    assert "satisfaction" not in data["summary"]
    experience = get(client, BASE+"/experience").json()
    assert experience["summary"]["satisfaction"]["percent"] == 100
    assert "obstacles" not in experience["summary"]
    def no_private_ids(value):
        if isinstance(value, dict):
            assert not set(value) & {"id", "user_id", "cohort_id", "source_id", "vessel_call_id", "port_id"}
            for item in value.values(): no_private_ids(item)
        elif isinstance(value, list):
            for item in value: no_private_ids(item)
    no_private_ids(data)


def test_mutable_sources_never_change_published_analytics(api):
    client, db, actor = api
    before = get(client).json()
    db.query(WelfareFeedback).delete()
    db.commit()
    assert get(client).json() == before
    actor["id"] = 2
    assert get(client).status_code == 404


def test_empty_and_unpublished_single_response_have_identical_protected_metrics(api):
    client, db, actor = api
    one = get(client, port_id=3).json()
    empty = get(client, port_id=4).json()
    assert one["summary"] == empty["summary"]
    assert one["trends"] == empty["trends"]
    assert one["summary"]["status"] == "insufficient_sample"
    assert one["summary"]["respondents"] is None


@pytest.mark.parametrize("change", ["module", "category", "level", "country", "port", "suspended", "disabled", "expired"])
def test_current_access_and_reviewed_geography_fail_closed(api, change):
    client, db, actor = api
    scope = db.get(WelfareScope, 1)
    if change == "module": scope.modules = ["experience"]
    elif change == "category": scope.data_categories = ["calls"]
    elif change == "level": scope.aggregate_levels = ["national"]
    elif change == "country": scope.countries = ["GB"]
    elif change == "port": db.get(PortGeography, 1).country_code = "GB"
    elif change == "suspended": db.get(WelfareOrganization, 1).status = "SUSPENDED"
    elif change == "disabled": db.query(WelfareMembership).filter_by(organization_id=1).one().enabled = False
    else: scope.effective_until = datetime.now(timezone.utc)-timedelta(seconds=1)
    db.commit()
    response = get(client, port_id=1)
    assert response.status_code in (403, 404)
    assert "respondents" not in response.json()
    assert get(client, BASE+"/participation/export", port_id=1).status_code in (403, 404)


def test_invalid_ports_intervals_modules_and_export_rights(api):
    client, db, actor = api
    assert get(client, port_id=5).status_code == 403
    assert get(client, port_ids=[]).status_code == 200  # An omitted query means all approved ports.
    assert get(client, port_id=1, port_ids=[2]).status_code == 422
    assert get(client, start_month="2026-12-01").status_code == 422
    assert get(client, end_month="2026-11").status_code == 422
    assert get(client, "/organizations/1/survey/unknown").status_code == 422
    assert get(client, BASE+"/participation/export", format="pdf").status_code == 422
    export = get(client, BASE+"/participation/export")
    assert export.status_code == 200 and "text/csv" in export.headers["content-type"]
    assert "2026-12" in export.text and "UTC" not in export.text
    member = db.query(WelfareMembership).filter_by(organization_id=1).one()
    member.role = "VIEWER"; db.commit()
    assert get(client).status_code == 200
    assert get(client, BASE+"/participation/export").status_code == 403
    member.role = "ANALYST"
    db.get(WelfareScope, 1).export_allowed = False
    db.commit()
    assert get(client, BASE+"/participation/export").status_code == 403


def test_private_report_fingerprint_changes_with_scope_not_source_edits(api):
    client, db, actor = api
    args = dict(organization_id=1, user_id=1, module="participation", **PARAMS, export=True)
    before, digest = scoped_survey_release(db, **args)
    db.rollback()
    db.query(WelfareFeedback).delete(); db.commit()
    after, stable = scoped_survey_release(db, **args)
    assert before == after and digest == stable
    db.rollback()
    db.query(WelfareScopePort).filter_by(organization_id=1, port_id=4).delete(); db.commit()
    _, changed = scoped_survey_release(db, **args)
    assert changed != digest


def test_csv_neutralizes_spreadsheet_formulas_in_public_port_names(api):
    client, db, actor = api
    db.get(Port, 1).name = '=HYPERLINK("https://example.test")'
    db.commit()
    response = get(client, BASE+"/participation/export", port_id=1)
    assert response.status_code == 200
    import csv, io
    rows = list(csv.reader(io.StringIO(response.text)))
    port_rows = [row for row in rows if row and "HYPERLINK" in row[0]]
    assert port_rows and all(row[0].startswith("'=") for row in port_rows)
