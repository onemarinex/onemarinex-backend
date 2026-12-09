"""Publication/erasure proof only in guarded disposable PostgreSQL UUID schemas."""
import os
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from datetime import datetime, timezone
from threading import Event
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.models.user import User
from app.db.models.port import Port
from app.db.models.port_rule import PortRule
from app.db.models.port_geography import PortGeography
from app.db.models.shipping_company import VesselRoleClaim
from app.db.models.welfare_publication import (
    WelfarePublicationCohort, WelfarePublicationEmbargo, WelfarePublicationMember,
    WelfarePublicationMonth, WelfarePublicationPolicy, WelfarePublicationSource, WelfarePublishedResponse,
)
from app.services.welfare_publication import activate, company_published_rows, erase_publication_links, freeze_next_month
from test_welfare_onboarding_migration import revision
from test_welfare_publication_catalogue import MODELS, add_source, at, published, responses, seed_port_clocks


@pytest.fixture
def publication_postgres(monkeypatch):
    url = os.environ.get("WELFARE_PUBLICATION_POSTGRES_URL")
    if not url:
        pytest.skip("Set WELFARE_PUBLICATION_POSTGRES_URL to the designated disposable fixture")
    parsed = make_url(url)
    if (parsed.get_backend_name(), parsed.host, parsed.port, parsed.database, parsed.username) != (
        "postgresql", "127.0.0.1", 55957, "company_ops_fixture", "fixture"
    ):
        pytest.fail("Refusing to run outside the designated disposable local fixture")
    monkeypatch.setattr(settings, "WELFARE_MIN_RESPONDENTS", 5)
    schema = "test_welfare_publication_" + uuid4().hex
    control = create_engine(url)
    with control.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema} -clock_timeout=5000 -cstatement_timeout=10000"})
    try:
        for model in (User, Port, PortRule, PortGeography):
            model.__table__.create(engine)
        with engine.begin() as connection:
            # The source fixture contains the actual publisher's complete mapped
            # fields. Other crew-domain FKs are exercised by their own HTTP suite.
            connection.execute(text("""CREATE TABLE welfare_feedback (
                id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, assignment_id INTEGER,
                vessel_call_id INTEGER, vessel_id INTEGER, port_id INTEGER,
                experience_at TIMESTAMPTZ, answers JSON NOT NULL, message TEXT NOT NULL,
                contact_opt_in BOOLEAN NOT NULL DEFAULT FALSE,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(), updated_at TIMESTAMPTZ NOT NULL DEFAULT now())"""))
        yield engine
    finally:
        engine.dispose()
        with control.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        control.dispose()


def migrate(engine):
    with engine.begin() as connection:
        revision("r4f5a6b7c8d9_welfare_publication_catalogue.py", connection).upgrade()


def prepare(engine):
    migrate(engine)
    with Session(engine) as db:
        seed_port_clocks(db)
        activate(db, at(11))
        db.commit()
        add_source(db, responses(range(1, 7), 12))


def test_create_all_without_migration_cannot_activate(publication_postgres):
    engine = publication_postgres
    for model in MODELS:
        if model.__tablename__ not in ("users", "ports", "port_rules", "port_geography", "welfare_feedback"):
            model.__table__.create(engine)
    with Session(engine) as db:
        with pytest.raises(ValueError, match="immutability migration"):
            activate(db)
        with pytest.raises(ValueError, match="immutability migration"):
            freeze_next_month(db)
        assert db.query(WelfarePublicationPolicy).count() == 0


def test_concurrent_publishers_finalize_month_once(publication_postgres):
    engine = publication_postgres
    prepare(engine)
    started = Event()
    def publish():
        with Session(engine) as db:
            started.set()
            result = freeze_next_month(db, at(1, 1))
            db.commit()
            return result
    with Session(engine) as first:
        assert freeze_next_month(first, at(1, 1)) == at(12, 1)
        with ThreadPoolExecutor(max_workers=1) as workers:
            second = workers.submit(publish)
            assert started.wait(5)
            with pytest.raises(TimeoutError):
                second.result(timeout=.2)
            first.commit()
            assert second.result(timeout=5) is None
    with Session(engine) as db:
        assert db.query(WelfarePublicationMonth).count() == 1
        assert db.query(WelfarePublishedResponse).count() == 1
        assert published(db)["respondents"] == 6


@pytest.mark.parametrize("table, assignment", [
    ("welfare_publication_policy", "minimum_respondents = 1"),
    ("welfare_publication_months", "published_at = now()"),
    ("welfare_publication_cohorts", "weight = 1"),
    ("welfare_published_responses", "message = 'changed'"),
    ("welfare_publication_embargoes", "cohort_id = cohort_id"),
])
@pytest.mark.parametrize("operation", ["UPDATE", "DELETE"])
def test_published_history_immutable_and_migration_retryable(publication_postgres, table, assignment, operation):
    engine = publication_postgres
    prepare(engine)
    with Session(engine) as db:
        freeze_next_month(db, at(1, 1))
        erase_publication_links(db, 1)
        db.commit()
    migrate(engine)
    with Session(engine) as db:
        statement = f"UPDATE {table} SET {assignment}" if operation == "UPDATE" else f"DELETE FROM {table}"
        with pytest.raises(DBAPIError, match="Frozen survey publications cannot be changed"):
            db.execute(text(statement))
        db.rollback()
        assert db.query(WelfarePublicationCohort).one().weight == 6
        assert published(db)["respondents"] == 6


@pytest.mark.parametrize("different_order, expected", [(False, 18), (True, 6)])
def test_joint_ordered_history(publication_postgres, different_order, expected):
    engine = publication_postgres
    prepare(engine)
    with Session(engine) as db:
        freeze_next_month(db, at(1, 1))
        db.commit()
        rows = responses(range(1, 7), 1, 100) + responses(range(1, 7), 1, 200, answer="NO")
        for row in rows[6:]:
            row.updated_at = at(1, 16)
        if different_order:
            rows[0].updated_at = at(1, 17)
        add_source(db, rows)
        freeze_next_month(db, at(2, 1))
        db.commit()
        assert published(db)["responses"] == expected
        assert published(db)["respondents"] == 6


def test_erasure_serializes_with_publisher_without_reclassifying_survivors(publication_postgres):
    engine = publication_postgres
    prepare(engine)
    with Session(engine) as db:
        freeze_next_month(db, at(1, 1)); db.commit()
        add_source(db, responses(range(1, 7), 1, 100) + responses(range(20, 25), 1, 200, port=2))
    started = Event()
    def publish():
        with Session(engine) as db:
            started.set()
            freeze_next_month(db, at(2, 1))
            db.commit()
    with Session(engine) as eraser:
        erase_publication_links(eraser, 1)
        with ThreadPoolExecutor(max_workers=1) as workers:
            pending = workers.submit(publish)
            assert started.wait(5)
            with pytest.raises(TimeoutError):
                pending.result(timeout=.2)
            eraser.commit()
            pending.result(timeout=5)
    with Session(engine) as db:
        assert db.get(User, 1).welfare_publication_opt_out
        assert db.get(WelfarePublicationMember, 1) is None
        assert db.query(WelfarePublicationSource).filter_by(user_id=1).count() == 0
        assert db.query(WelfarePublicationMember).filter_by(cohort_id=1).count() == 5
        assert db.query(WelfarePublicationCohort).count() == 2
        assert db.query(WelfarePublishedResponse).filter_by(month=at(1, 1), port_id=1).count() == 0
        assert db.query(WelfarePublishedResponse).filter_by(month=at(1, 1), port_id=2).one().weight == 5


def test_erasure_waits_for_inflight_release_and_preserves_its_totals(publication_postgres):
    engine = publication_postgres
    prepare(engine)
    with Session(engine) as db:
        freeze_next_month(db, at(1, 1)); db.commit()
        add_source(db, responses(range(1, 7), 1, 100, answer="NO"))
    started = Event()
    def erase():
        with Session(engine) as db:
            started.set()
            erase_publication_links(db, 1)
            db.commit()
    with Session(engine) as publisher:
        freeze_next_month(publisher, at(2, 1))
        with ThreadPoolExecutor(max_workers=1) as workers:
            pending = workers.submit(erase)
            assert started.wait(5)
            with pytest.raises(TimeoutError):
                pending.result(timeout=.2)
            publisher.commit()
            pending.result(timeout=5)
    with Session(engine) as db:
        result = published(db)
        assert result["respondents"] == 6 and result["responses"] == 12
        assert result["legacy_unable_or_denied"]["numerator"] == 6
        assert db.query(WelfarePublicationEmbargo).count() == 1
        assert db.get(WelfarePublicationMember, 1) is None


def test_full_month_tenure_and_unique_imo_remain_required(publication_postgres):
    engine = publication_postgres
    prepare(engine)
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE shipping_companies (id INTEGER PRIMARY KEY)"))
        connection.execute(text("CREATE TABLE company_fleet_imports (id INTEGER PRIMARY KEY)"))
        connection.execute(text("CREATE TABLE vessels (id INTEGER PRIMARY KEY, imo_number VARCHAR(100))"))
        connection.execute(text("""CREATE FUNCTION canonical_fleet_imo(value text) RETURNS text LANGUAGE SQL IMMUTABLE
            AS $$ SELECT NULLIF(regexp_replace(value, '[^0-9]', '', 'g'), '') $$"""))
    VesselRoleClaim.__table__.create(engine)
    with Session(engine) as db:
        freeze_next_month(db, at(1, 1)); db.commit()
        db.execute(text("INSERT INTO shipping_companies VALUES (1), (2), (3)"))
        db.execute(text("INSERT INTO vessels VALUES (1, '1234567')"))
        db.add_all([
            VesselRoleClaim(company_id=1, vessel_id=1, role="ISM_MANAGER", status="APPROVED", effective_start=at(12, 1), effective_end=at(12, 20)),
            VesselRoleClaim(company_id=2, vessel_id=1, role="ISM_MANAGER", status="APPROVED", effective_start=at(12, 1), effective_end=at(1, 1)),
            VesselRoleClaim(company_id=3, imo_number="IMO 1234567", role="ISM_MANAGER", status="APPROVED", effective_start=at(12, 1), effective_end=at(1, 1)),
        ])
        db.commit()
        assert company_published_rows(db, 1).all() == []  # Covers source date, not complete month.
        assert company_published_rows(db, 2).one().weight == 6
        assert company_published_rows(db, 3).one().weight == 6
        db.execute(text("INSERT INTO vessels VALUES (2, 'IMO 1234567')")); db.commit()
        assert company_published_rows(db, 3).all() == []  # Independent IMO now ambiguous.
        assert company_published_rows(db, 2).one().weight == 6  # Explicit link unchanged.
