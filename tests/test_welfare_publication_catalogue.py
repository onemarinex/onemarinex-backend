"""Permanent weighted cohorts, frozen ordering and erasable publication links."""
import app.db.base  # noqa: F401

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.models.user import User
from app.db.models.port import Port
from app.db.models.port_rule import PortRule
from app.db.models.port_geography import PortGeography
from app.db.models.welfare_feedback import WelfareFeedback
from app.db.models.welfare_publication import (
    WelfarePublicationCohort, WelfarePublicationEmbargo, WelfarePublicationMember,
    WelfarePublicationMonth, WelfarePublicationPolicy, WelfarePublicationSource, WelfarePublishedResponse,
)
from app.api.v1.routes_welfare import statistics
from app.services.welfare_publication import activate, erase_publication_links, freeze_next_month

MODELS = (User, Port, PortRule, PortGeography, WelfareFeedback, WelfarePublicationPolicy, WelfarePublicationMonth,
    WelfarePublicationCohort, WelfarePublishedResponse, WelfarePublicationMember,
    WelfarePublicationSource, WelfarePublicationEmbargo)


def at(month, day=15):
    return datetime(2026 if month >= 11 else 2027, month, day, tzinfo=timezone.utc)


def responses(people, month, offset=0, port=1, answer="YES"):
    return [SimpleNamespace(id=offset+n, user_id=who, experience_at=at(month), updated_at=at(month),
        vessel_call_id=1, port_id=port, vessel_id=1, answers={"went_ashore": answer}, message="Good service")
        for n, who in enumerate(people, 1)]


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setattr(settings, "WELFARE_MIN_RESPONDENTS", 5)
    engine = create_engine("sqlite://")
    for model in MODELS:
        model.__table__.create(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def add_source(db, rows):
    for row in rows:
        if db.get(User, row.user_id) is None:
            db.add(User(id=row.user_id, email=f"{row.user_id}@example.test", hashed_password="fixture"))
            db.flush()
        db.add(WelfareFeedback(id=row.id, user_id=row.user_id, vessel_call_id=row.vessel_call_id,
            port_id=row.port_id, vessel_id=row.vessel_id, experience_at=row.experience_at,
            updated_at=row.updated_at, answers=row.answers, message=row.message, contact_opt_in=False))
    db.commit()


def seed_port_clocks(db):
    if db.get(Port, 1) is None:
        db.add_all([Port(id=n, name=f"Fixture {n}", code=f"fixture{n}") for n in (1, 2)])
        db.add_all([PortRule(port_name=f"Fixture {n}", timezone="Europe/London") for n in (1, 2)])
        db.commit()


def begin(db):
    seed_port_clocks(db)
    activate(db, at(11, 1))
    db.commit()


def freeze(db, now):
    result = freeze_next_month(db, now)
    db.commit()
    return result


def published(db):
    rows = db.query(WelfarePublishedResponse).all()
    ids = {row.id for row in rows}
    keys = ["population", "detail"] + ["question:"+k for k in
        ("went_ashore", "difficulty", "barriers", "facility_access", "outcome", "nonparticipation_reason", "satisfaction", "extra_charge")]
    keys += ["rate:"+k for k in ("difficulty", "extra_charge", "went_ashore", "satisfaction")]
    return statistics(rows, True, {key: ids for key in keys})


def test_activation_closed_boundaries_and_immutable_aggregate_values(db):
    with pytest.raises(ValueError, match="explicitly activated"):
        freeze_next_month(db, at(1, 1))
    begin(db)
    assert activate(db, at(12)).first_month.replace(tzinfo=timezone.utc) == at(12, 1)
    add_source(db, responses(range(1, 6), 11, 10) + responses(range(1, 6), 12, 20))
    assert freeze(db, at(12)) is None
    assert freeze(db, at(1, 1)) == at(12, 1)
    assert published(db)["respondents"] == 5
    assert db.query(WelfarePublishedResponse).count() == 1
    db.get(WelfareFeedback, 21).answers = {"went_ashore": "NO"}
    db.get(WelfareFeedback, 21).experience_at = at(1)
    db.commit()
    add_source(db, responses([99], 12, 90))
    assert freeze(db, at(1, 1)) is None
    assert published(db)["unable_to_go_ashore"]["numerator"] == 0
    assert freeze(db, at(2, 1)) == at(1, 1)
    assert db.query(WelfarePublishedResponse).count() == 1  # Source amendment cannot republish.


def test_missing_original_member_withholds_cohort_and_unrelated_people_continue(db):
    begin(db)
    add_source(db, responses(range(1, 7), 12))
    freeze(db, at(1, 1))
    add_source(db, responses(range(1, 6), 1, 100) + responses(range(20, 25), 1, 200, port=2))
    freeze(db, at(2, 1))
    assert db.query(WelfarePublicationCohort).count() == 2
    assert db.query(WelfarePublicationMember).count() == 11
    assert db.query(WelfarePublicationSource).count() == 11
    assert published(db)["respondents"] == 11
    assert db.query(WelfarePublishedResponse).filter_by(month=at(1, 1), port_id=1).count() == 0


def test_full_cohort_returns_and_union_counts_once(db):
    begin(db)
    add_source(db, responses(range(1, 7), 12))
    freeze(db, at(1, 1))
    add_source(db, responses(range(1, 7), 1, 100, answer="NO"))
    freeze(db, at(2, 1))
    result = published(db)
    assert result["respondents"] == 6 and result["responses"] == 12
    assert result["legacy_unable_or_denied"]["numerator"] == 6
    assert db.query(WelfarePublicationCohort).count() == 1


def test_singleton_order_or_duplicate_occurrence_withholds_entire_cell(db):
    begin(db)
    rows = responses(range(1, 7), 12) + responses(range(1, 7), 12, 100, answer="NO")
    rows[0].updated_at = at(12, 20)
    add_source(db, rows)
    freeze(db, at(1, 1))
    assert db.query(WelfarePublishedResponse).count() == 0
    assert db.query(WelfarePublicationMember).count() == 0
    assert db.query(WelfarePublicationSource).count() == 0


def test_erasure_removes_private_links_and_source_without_changing_past_totals(db):
    begin(db)
    add_source(db, responses(range(1, 7), 12))
    freeze(db, at(1, 1))
    original = published(db)
    cohort = db.get(WelfarePublicationMember, 1).cohort_id
    erase_publication_links(db, 1)
    db.commit()
    assert db.get(User, 1).welfare_publication_opt_out
    assert db.query(WelfareFeedback).filter_by(user_id=1).count() == 0
    assert db.query(WelfarePublicationSource).filter_by(user_id=1).count() == 0
    assert db.get(WelfarePublicationMember, 1) is None
    assert db.get(WelfarePublicationEmbargo, cohort) is not None
    assert db.query(WelfarePublicationMember).filter_by(cohort_id=cohort).count() == 5
    assert published(db) == original
    # Retained users stay in their original embargoed cohort. The erased account
    # cannot be reintroduced as a fresh participant, even with new feedback.
    add_source(db, responses(range(1, 7), 1, 100) + responses(range(20, 25), 1, 200, port=2))
    freeze(db, at(2, 1))
    assert db.query(WelfarePublicationCohort).count() == 2
    assert db.query(WelfarePublishedResponse).filter_by(month=at(1, 1), port_id=1).count() == 0
    assert db.query(WelfarePublishedResponse).filter_by(month=at(1, 1), port_id=2).one().weight == 5


def test_erasure_before_activation_still_excludes_user(db):
    add_source(db, responses([1], 12))
    erase_publication_links(db, 1)
    db.commit()
    begin(db)
    add_source(db, responses(range(1, 6), 12, 100))
    freeze(db, at(1, 1))
    assert db.query(WelfarePublishedResponse).count() == 0


def test_immutable_schema_has_no_person_source_call_or_precise_timestamp_columns(db):
    columns = {column["name"] for column in inspect(db.get_bind()).get_columns("welfare_published_responses")}
    assert not columns & {"user_id", "source_id", "updated_at", "experience_at", "vessel_call_id"}
    assert columns == {"id", "cohort_id", "month", "port_id", "vessel_id", "sequence", "answers", "message", "port_timezone", "period_start", "period_end"}


def test_changed_threshold_does_not_silently_change_policy(db, monkeypatch):
    begin(db)
    monkeypatch.setattr(settings, "WELFARE_MIN_RESPONDENTS", 6)
    with pytest.raises(ValueError, match="policy changed"):
        freeze_next_month(db, at(1, 1))
