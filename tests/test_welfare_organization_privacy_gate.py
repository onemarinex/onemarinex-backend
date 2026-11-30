"""Known privacy gates: do not expose organization aggregates until these pass."""
from datetime import datetime, timezone
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.api.v1.routes_welfare import QUESTIONS, statistics
from app.services.welfare_disclosure import eligible_rows
from app.core.config import settings


def rows(count):
    instant = datetime(2026, 9, 1, tzinfo=timezone.utc)
    return [SimpleNamespace(id=n, user_id=n, experience_at=instant, updated_at=instant,
                            port_id=1, vessel_id=1, message="", answers={"went_ashore": "YES"})
            for n in range(1, count + 1)]


def test_independent_publication_universes_are_not_a_safe_release_policy(monkeypatch):
    monkeypatch.setattr(settings, "WELFARE_MIN_RESPONDENTS", 5)
    def publish(universe):
        # All fixture answers are identical, so every per-question publication
        # set is the same as the independently evaluated population set.
        eligible = {row.id for row in eligible_rows(universe, variant=lambda _: "respondent")}
        publication = {"population": eligible, **{f"question:{key}": eligible for key in QUESTIONS},
                       **{f"rate:{key}": eligible for key in ("difficulty", "extra_charge", "went_ashore", "satisfaction")}}
        return statistics(universe, suppress=True, publication_ids=publication)

    company_rows = rows(5)
    organization_rows = rows(6)
    # A vessel changed company tenure within this month: one response occurred
    # after the first company's approved interval, but remains in the same cell.
    organization_rows[-1].experience_at = datetime(2026, 9, 20, tzinfo=timezone.utc)
    company = publish(company_rows)
    organization = publish(organization_rows)
    # Regression evidence for why production no longer uses this old helper
    # independently per workspace. Both totals expose the singleton difference.
    assert company["respondents"] == 5
    assert organization["respondents"] == 6


def test_common_catalogue_has_weighted_cohorts_without_person_subdivisions(monkeypatch):
    from app.db.models.welfare_publication import WelfarePublicationCohort, WelfarePublishedResponse
    from app.services.welfare_publication import activate, freeze_next_month
    from test_welfare_publication_catalogue import MODELS, add_source, responses, seed_port_clocks
    monkeypatch.setattr(settings, "WELFARE_MIN_RESPONDENTS", 5)
    engine = create_engine("sqlite://")
    for model in MODELS:
        model.__table__.create(engine)
    try:
        with Session(engine) as db:
            seed_port_clocks(db)
            activate(db, datetime(2026, 11, 15, tzinfo=timezone.utc))
            add_source(db, responses(range(1, 7), 12))
            freeze_next_month(db, datetime(2027, 1, 1, tzinfo=timezone.utc))
            db.commit()
            published = db.query(WelfarePublishedResponse).all()
            assert len(published) == 1
            assert published[0].weight == 6
            assert db.query(WelfarePublicationCohort).one().weight == 6
            # A source-identity/tenure subset of five cannot select five
            # individual response rows: immutable publications contain no such rows.
            assert "user_id" not in WelfarePublishedResponse.__table__.columns
    finally:
        engine.dispose()


def test_empty_and_subthreshold_scopes_are_indistinguishable(monkeypatch):
    monkeypatch.setattr(settings, "WELFARE_MIN_RESPONDENTS", 5)
    empty = statistics([], suppress=True)
    small = statistics(rows(1), suppress=True)
    assert empty == small
