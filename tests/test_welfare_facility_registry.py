"""Institutional facilities are separate, evidence-based registry records."""
import importlib.util
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, event, inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import app.db.base  # noqa: F401
from app.db.models.port import Port
from app.db.models.user import User
from app.db.models.welfare_facility import (
    WelfareFacility, WelfareFacilityAudit, WelfareFacilityEvidence, WelfareFacilityOperator,
    WelfareFacilityPortLink, WelfareFacilityService,
)

MODELS = (WelfareFacilityOperator, WelfareFacility, WelfareFacilityPortLink,
          WelfareFacilityService, WelfareFacilityEvidence, WelfareFacilityAudit)


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    event.listen(engine, "connect", lambda connection, _: connection.execute("PRAGMA foreign_keys=ON"))
    for model in (User, Port, *MODELS):
        model.__table__.create(engine)
    with Session(engine) as session:
        session.add(User(id=1, email="admin@example.invalid", hashed_password="unused"))
        session.add_all([Port(id=1, name="First", code="first", canonical_key="first"),
                         Port(id=2, name="Second", code="second", canonical_key="second")])
        session.commit()
        yield session
    engine.dispose()


def test_institutional_defaults_and_multiple_links(db):
    operator = WelfareFacilityOperator(name="Example operator")
    db.add(operator)
    db.flush()
    facility = WelfareFacility(canonical_name="Example centre", facility_type="CENTRE", operator_id=operator.id,
                               created_by_user_id=1, updated_by_user_id=1)
    db.add(facility)
    db.flush()
    assert facility.public_image_urls == []
    assert (facility.operational_state, facility.publication_state, facility.verification_state) == ("UNKNOWN", "DRAFT", "UNVERIFIED")
    db.add_all([WelfareFacilityPortLink(facility_id=facility.id, port_id=1, terminal="A"),
                WelfareFacilityPortLink(facility_id=facility.id, port_id=1, terminal="B"),
                WelfareFacilityPortLink(facility_id=facility.id, port_id=2),
                WelfareFacilityService(facility_id=facility.id, service_type="WIFI", display_name="Wi-Fi")])
    db.commit()
    assert db.query(WelfareFacilityPortLink).count() == 3
    assert db.query(WelfareFacilityService).one().pricing_model == "UNKNOWN"
    db.add(WelfareFacilityPortLink(facility_id=facility.id, port_id=1, terminal="A"))
    with pytest.raises(IntegrityError):
        db.commit()


def test_verified_facility_requires_evidence_and_coordinates_must_be_paired(db):
    base = dict(canonical_name="Example", facility_type="CENTRE", created_by_user_id=1, updated_by_user_id=1)
    db.add(WelfareFacility(**base, verification_state="HEYPORTS_VERIFIED"))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()
    db.add(WelfareFacility(**base, latitude=12.0))
    with pytest.raises(IntegrityError):
        db.commit()


def test_migration_is_idempotent_with_or_without_startup_tables(monkeypatch):
    path = Path(__file__).resolve().parents[1] / "alembic/versions/n0c1d2e3f4a5_welfare_facility_registry.py"
    spec = importlib.util.spec_from_file_location("welfare_facility_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    for startup_created in (False, True):
        engine = create_engine("sqlite://")
        User.__table__.create(engine)
        Port.__table__.create(engine)
        if startup_created:
            for model in MODELS:
                model.__table__.create(engine)
        with engine.begin() as connection:
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
            migration.upgrade()
            migration.upgrade()
            inspector = inspect(connection)
            assert {model.__tablename__ for model in MODELS} <= set(inspector.get_table_names())
            for model in MODELS:
                expected = {column.name for column in model.__table__.columns}
                # This test replays only n0c1d2e3f4a5. The public gallery was
                # introduced later in d4f6b8c0e2a4 and on current ORM startup.
                if model is WelfareFacility and not startup_created:
                    expected.remove("public_image_urls")
                assert expected == {column["name"] for column in inspector.get_columns(model.__tablename__)}
        engine.dispose()
