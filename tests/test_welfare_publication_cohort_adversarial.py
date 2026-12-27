"""Weighted cohort reducers must never count an aggregate event as one person."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.api.v1.routes_welfare import statistics
from app.core.config import settings
from app.services.welfare_disclosure import QUESTIONS


@pytest.fixture(autouse=True)
def five_person_threshold(monkeypatch):
    monkeypatch.setattr(settings, "WELFARE_MIN_RESPONDENTS", 5)


def event(identifier, cohort, weight, month=1, sequence=0, port=1, **answers):
    answers.setdefault("survey_version", 3)
    at = datetime(2027, month, 1, tzinfo=timezone.utc)
    return SimpleNamespace(id=identifier, cohort_id=cohort, user_id=cohort, weight=weight,
        month=at, experience_at=at, sequence=sequence, updated_at=at + timedelta(microseconds=sequence),
        port_id=port, vessel_id=1, vessel_call_id=None, answers=answers, message="")


def published(rows):
    ids = {row.id for row in rows}
    keys = ["population", "detail"] + ["question:" + key for key in QUESTIONS]
    keys += ["rate:" + key for key in ("difficulty", "extra_charge", "went_ashore", "satisfaction")]
    return statistics(rows, True, {key: ids for key in keys})


def test_distinct_union_and_occurrence_counts_use_original_cohort_weights():
    rows = [event(1, 101, 5, sequence=1, went_ashore="NO"),
            event(2, 101, 5, sequence=2, went_ashore="NO"),
            event(3, 202, 7, sequence=3, went_ashore="YES")]
    result = published(rows)
    assert result["respondents"] == 12
    assert result["responses"] == 17
    # Twelve people, seventeen answers: the first group answered for two calls.
    assert result["unable_to_go_ashore"]["numerator"] == 10
    assert result["unable_to_go_ashore"]["denominator"] == 17
    assert result["unable_to_go_ashore"]["percent"] == 58.8
    assert result["questions"]["went_ashore"]["distribution"] == [
        {"answer": "NO", "respondents": 10}, {"answer": "YES", "respondents": 7}]


def test_a_returning_cohort_answers_once_for_each_call_and_stays_one_group_of_people():
    january = event(1, 101, 5, month=1, sequence=99, went_ashore="NO")
    february = event(2, 101, 5, month=2, sequence=1, went_ashore="YES")
    other = event(3, 202, 7, month=2, sequence=0, went_ashore="NO")
    assert published([january])["unable_to_go_ashore"]["numerator"] == 5
    assert published([february, other])["unable_to_go_ashore"]["numerator"] == 7
    union = published([other, january, february])
    assert union["respondents"] == 12 and union["responses"] == 17
    assert union["unable_to_go_ashore"]["numerator"] == 12
    assert union["questions"]["went_ashore"]["applicable_respondents"] == 17


def test_latest_applicable_answer_uses_shared_rank_and_skips_missing_answers():
    rows = [event(1, 101, 5, sequence=1, went_ashore="YES", difficulty="DELAYED"),
            event(2, 101, 5, sequence=9, went_ashore="NO"),
            event(3, 202, 7, sequence=3, went_ashore="YES", difficulty="NONE")]
    result = published(list(reversed(rows)))
    assert result["unable_to_go_ashore"]["numerator"] == 5
    assert result["obstacles"]["numerator"] == 5
    assert result["obstacles"]["denominator"] == 12
    assert result["questions"]["difficulty"]["distribution"] == [
        {"answer": "DELAYED", "respondents": 5}, {"answer": "NONE", "respondents": 7}]


def test_barriers_count_each_call_once_over_everyone_who_answered():
    rows = [event(1, 101, 5, sequence=1, barriers=["transport_unavailable"]),
            event(2, 101, 5, sequence=2, barriers=["transport_unavailable"]),
            event(3, 101, 5, month=2, barriers=[]),
            event(4, 202, 7, month=2, barriers=[])]
    result = published(rows)
    barrier = next(row for row in result["barriers"] if row["code"] == "transport_unavailable")
    assert (barrier["respondents"], barrier["sample"], barrier["percent"]) == (10, 22, 45.5)
    assert result["questions"]["barriers"]["distribution"] == [{"answer": "transport_unavailable", "respondents": 10}]
    assert result["questions"]["barriers"]["applicable_respondents"] == 22


def test_overlapping_port_filters_share_cohort_identity_without_expansion():
    first = event(1, 101, 5, port=1, went_ashore="YES")
    second = event(2, 101, 5, port=2, sequence=1, went_ashore="YES")
    other = event(3, 202, 7, port=2, sequence=2, went_ashore="NO")
    assert published([first])["respondents"] == 5
    assert published([second, other])["respondents"] == 12
    union = published([first, second, other])
    assert union["respondents"] == 12
    assert union["responses"] == 17
    assert union["unable_to_go_ashore"]["numerator"] == 7


def test_one_aggregate_event_at_threshold_is_available_without_personal_rows():
    result = published([event(1, 101, 5, went_ashore="YES", satisfaction=5)])
    assert result["status"] == "available"
    assert result["respondents"] == 5 and result["responses"] == 5
    assert result["satisfaction"]["numerator"] == 5
    assert result["satisfaction"]["denominator"] == 5


def test_duplicate_multiselect_codes_never_count_same_cohort_twice():
    result = published([event(1, 101, 5, barriers=["transport_unavailable", "transport_unavailable"])])
    question = result["questions"]["barriers"]
    assert question["applicable_respondents"] == 5
    assert question["distribution"] == [{"answer": "transport_unavailable", "respondents": 5}]
    assert result["barriers"][0]["respondents"] == 5
