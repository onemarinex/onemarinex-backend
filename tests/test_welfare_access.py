"""Welfare scopes are explicit and rechecked on every aggregate request."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.db.base  # noqa: F401
from app.db.models.port_rule import PortRule
from app.db.models.port import Port
from app.db.models.port_geography import PortGeography
from app.db.models.user import User
from app.db.models.welfare_organization import WelfareMembership, WelfareOrganization, WelfareScope, WelfareScopePort
from app.services.welfare_access import may_access_welfare_aggregate


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    for model in (User, Port, PortGeography, PortRule, WelfareOrganization, WelfareMembership, WelfareScope, WelfareScopePort):
        model.__table__.create(engine)
    with Session(engine) as session:
        session.add_all([
            User(id=1, email="demo@example.invalid", hashed_password="not-a-password"),
            Port(id=1, name="Example", code="example", canonical_key="example"),
            Port(id=2, name="Other", code="other", canonical_key="other"),
            WelfareOrganization(id=1, legal_name="Example", normalized_name="EXAMPLE", status="ACTIVE", verified_at=datetime.now(timezone.utc), verified_by_user_id=1),
            WelfareOrganization(id=2, legal_name="Other", normalized_name="OTHER", status="ACTIVE", verified_at=datetime.now(timezone.utc), verified_by_user_id=1),
        ])
        session.flush()
        session.add_all([
            PortGeography(port_id=1, country_code="IN", evidence_reference="reviewed", updated_by_user_id=1),
            PortGeography(port_id=2, country_code="IN", evidence_reference="reviewed", updated_by_user_id=1),
            WelfareMembership(organization_id=1, user_id=1, role="ANALYST", enabled=True),
            WelfareScope(organization_id=1, countries=["IN"], modules=["overview"],
                data_categories=["calls"], aggregate_levels=["port"], export_allowed=True,
                effective_from=datetime.now(timezone.utc) - timedelta(days=1)),
        ])
        session.flush()
        session.add(WelfareScopePort(organization_id=1, port_id=1))
        session.commit()
        yield session
    engine.dispose()


def access(db, **changes):
    args = dict(user_id=1, organization_id=1, module="overview", data_category="calls", aggregate_level="port", port_ids={1})
    args.update(changes)
    return may_access_welfare_aggregate(db, **args)


def test_scope_and_geography_are_required(db):
    assert access(db)
    assert not access(db, port_ids=set())
    assert not access(db, port_ids={1, 2})
    assert not access(db, organization_id=2)
    assert not access(db, module="facilities")
    assert not access(db, data_category="crew")
    assert not access(db, aggregate_level="national")
    db.get(WelfareScope, 1).countries = ["GB"]
    db.commit()
    assert not access(db)


def test_membership_and_organization_are_rechecked(db):
    assert access(db, export=True)
    member = db.query(WelfareMembership).one()
    member.role = "VIEWER"
    db.commit()
    assert access(db)
    assert not access(db, export=True)
    member.enabled = False
    db.commit()
    assert not access(db)
    member.enabled = True
    db.get(WelfareOrganization, 1).status = "SUSPENDED"
    db.commit()
    assert not access(db)


def test_missing_or_expired_scope_fails_closed(db):
    scope = db.get(WelfareScope, 1)
    scope.effective_until = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.commit()
    assert not access(db)
    scope.effective_until = None
    scope.modules = {"overview": True}
    db.commit()
    assert not access(db)


def test_revocation_in_another_session_is_seen(db):
    assert access(db, export=True)
    with Session(db.get_bind()) as other:
        other.query(WelfareMembership).one().enabled = False
        other.commit()
    assert not access(db)


def test_migration_creates_tables_and_can_run_after_startup_create_all():
    import importlib.util
    from pathlib import Path
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    engine = create_engine("sqlite://")
    User.__table__.create(engine)
    Port.__table__.create(engine)
    path = Path(__file__).resolve().parents[1] / "alembic/versions/m9b0c1d2e3f4_welfare_organization_foundation.py"
    spec = importlib.util.spec_from_file_location("welfare_foundation_migration", path)
    revision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(revision)
    with engine.begin() as connection:
        revision.op = Operations(MigrationContext.configure(connection))
        revision.upgrade()
        revision.upgrade()
        assert set(("welfare_organizations", "welfare_memberships", "welfare_scopes", "welfare_scope_ports")).issubset(
            __import__("sqlalchemy").inspect(connection).get_table_names())
    engine.dispose()


def test_activation_requires_recorded_verification(db):
    from sqlalchemy.exc import IntegrityError

    db.add(WelfareOrganization(legal_name="Unverified", normalized_name="UNVERIFIED", status="ACTIVE"))
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()


def test_shore_leave_figures_are_scoped_to_the_port_and_its_local_month(db, monkeypatch):
    from fastapi import HTTPException, Response
    from app.api.v1 import routes_welfare_calls as routes
    from app.db.models.vessel_call import VesselCall

    VesselCall.__table__.create(db.bind)
    db.add(PortRule(port_name="Example", timezone="Asia/Kolkata"))
    left = lambda n, port, at: VesselCall(id=n, vessel_name="Ship", port_id=port, status="SAILED", started_at=at, ended_at=at)
    db.add_all([left(1, 1, datetime(2025, 1, 31, 18, 0, tzinfo=timezone.utc)),  # 23:30 on 31 January at the port
                left(2, 1, datetime(2025, 1, 31, 19, 0, tzinfo=timezone.utc)),  # 00:30 on 1 February
                left(3, 2, datetime(2025, 1, 15, tzinfo=timezone.utc))])
    db.flush()
    seen = {}
    monkeypatch.setattr(routes, "summarise", lambda db, calls, screened: seen.update(calls=[c.id for c in calls], screened=screened) or {"calls": 1})
    args = dict(organization_id=1, response=Response(), month="2025-01", port_id=1, db=db, user=db.get(User, 1))
    assert routes.shore_leave(**args) == {"calls": 1, "live": False} and seen == {"calls": [1], "screened": True}
    assert args["response"].headers["cache-control"] == "private, no-store"
    for change in ({"port_id": 2}, {"organization_id": 2}):
        with pytest.raises(HTTPException) as denied:
            routes.shore_leave(**{**args, **change})
        assert denied.value.status_code == 403


def test_observed_calls_are_scoped_and_do_not_treat_missing_coverage_as_zero(db):
    from fastapi import HTTPException, Response
    from app.api.v1.routes_welfare_calls import observed_calls
    from app.db.models.vessel_call import VesselCall

    VesselCall.__table__.create(db.bind)
    start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    end = datetime(2025, 2, 1, tzinfo=timezone.utc)
    actor = db.query(User).filter_by(id=1).one()
    args = dict(organization_id=1, response=Response(), start=start, end=end,
                port_id=1, db=db, user=actor)
    result = observed_calls(**args)
    assert result["recorded_call_rows"] is None
    assert result["coverage"] == "unknown"
    db.add_all([
        VesselCall(vessel_name="Example", port_id=1, created_at=start, started_at=start, status="ACTIVE"),
        VesselCall(vessel_name="End boundary", port_id=1, created_at=end, started_at=end, status="ACTIVE"),
        VesselCall(vessel_name="Other port", port_id=2, created_at=start, started_at=start, status="ACTIVE"),
    ])
    db.flush()
    result = observed_calls(**args)
    assert result["recorded_call_rows"] == 1
    assert args["response"].headers["cache-control"] == "private, no-store"
    with pytest.raises(HTTPException) as denied:
        observed_calls(**{**args, "port_id": 2})
    assert denied.value.status_code == 403
    with pytest.raises(HTTPException) as invalid:
        observed_calls(**{**args, "start": start.replace(tzinfo=None)})
    assert invalid.value.status_code == 422
