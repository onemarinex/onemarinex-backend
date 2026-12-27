from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from app.api.v1.routes_welfare import SurveyIn, survey_local_to_utc
from zoneinfo import ZoneInfo


def survey(**answers):
    return SurveyIn(assignment_id=1, experience_local=datetime(2026, 9, 3, 10, 30), survey_version=2, **answers)


def test_adaptive_branches_and_paired_amount():
    survey(went_ashore="YES", difficulty="NONE", extra_charge="PAID", amount_paid=20, currency="INR")
    survey(went_ashore="NO", barriers=["transport_unavailable"], severity="HIGH")
    survey(went_ashore="NO", extra_charge="REQUESTED_NOT_PAID", amount_demanded=1000, amount_paid=0, currency="INR")
    survey(went_ashore="DID_NOT_ATTEMPT", extra_charge="PAID", amount_paid=20, currency="INR")
    survey(went_ashore="DID_NOT_ATTEMPT", nonparticipation_reason="REST_CHOICE")
    for answers in (
        {"went_ashore": "YES", "difficulty": "PREVENTED"},
        {"went_ashore": "YES", "difficulty": "NONE", "barriers": ["transport_unavailable"]},
        {"went_ashore": "NO", "satisfaction": 5},
        {"went_ashore": "DID_NOT_ATTEMPT", "barriers": ["transport_unavailable"]},
        {"went_ashore": "YES", "extra_charge": "PAID", "currency": "INR"},
        {"went_ashore": "NO", "outcome": "NO_SIGNIFICANT_IMPACT"},
        {"went_ashore": "NO", "extra_charge": "REQUESTED_NOT_PAID", "amount_paid": 1, "currency": "INR"},
        {"went_ashore": "NO", "extra_charge": "REQUESTED_NOT_PAID", "amount_demanded": 1000},
        {"went_ashore": "NO", "extra_charge": "NOT_REQUESTED", "amount_demanded": 1000, "currency": "INR"},
        {"went_ashore": "YES", "difficulty": "NONE", "outcome": "DELAYED_SHORTENED"},
        {"went_ashore": "YES", "difficulty": "DELAYED", "outcome": "NO_SIGNIFICANT_IMPACT"},
    ):
        with pytest.raises(ValidationError):
            survey(**answers)


def test_payment_amounts_are_excluded_from_publication():
    from types import SimpleNamespace
    from app.services.welfare_disclosure import safe_answers

    row = SimpleNamespace(answers={"went_ashore": "NO", "amount_demanded": 1000, "amount_paid": 0, "currency": "INR"})
    assert safe_answers(row)["went_ashore"] == "LEGACY_UNABLE_OR_DENIED"
    assert not {"amount_demanded", "amount_paid", "currency"} & safe_answers(row).keys()


def test_time_methods_and_legacy_payloads():
    SurveyIn(assignment_id=1, use_current_time=True)
    SurveyIn(assignment_id=1, experience_at=datetime.now(timezone.utc), went_ashore="NO", difficulty="PREVENTED")
    with pytest.raises(ValidationError):
        SurveyIn(assignment_id=1, use_current_time=True, experience_at=datetime.now(timezone.utc))
    with pytest.raises(ValidationError):
        SurveyIn(assignment_id=1, experience_local=datetime.now(timezone.utc))
    with pytest.raises(ValidationError):
        SurveyIn(message="general", use_current_time=True)


def test_local_time_conversion_rejects_dst_gaps_and_ambiguity():
    assert survey_local_to_utc(datetime(2026, 1, 2, 10), ZoneInfo("Asia/Kolkata")) == datetime(2026, 1, 2, 4, 30, tzinfo=timezone.utc)
    with pytest.raises(ValueError):
        survey_local_to_utc(datetime(2026, 3, 8, 2, 30), ZoneInfo("America/New_York"))
    with pytest.raises(ValueError):
        survey_local_to_utc(datetime(2026, 11, 1, 1, 30), ZoneInfo("America/New_York"))


def test_owned_response_and_time_validation_on_database():
    from datetime import timedelta
    from fastapi import HTTPException
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    import app.db.base  # noqa: F401
    from app.api.v1.routes_welfare import own_survey, submit
    from app.db.models.user import User
    from app.db.models.crew_profile import CrewProfile
    from app.db.models.crew_assignment import CrewAssignment
    from app.db.models.vessel_call import VesselCall
    from app.db.models.port import Port
    from app.db.models.port_rule import PortRule
    from app.db.models.port_geography import PortGeography
    from app.db.models.welfare_feedback import WelfareFeedback

    engine = create_engine("sqlite://")
    for model in (User, Port, PortRule, PortGeography, CrewProfile, VesselCall, CrewAssignment, WelfareFeedback):
        model.__table__.create(engine)
    with Session(engine) as db:
        start = datetime.now(timezone.utc) - timedelta(days=3)
        end = start + timedelta(days=1)
        actor = User(id=1, role="crew", email="survey@example.invalid", hashed_password="unused")
        other = User(id=2, role="crew", email="other@example.invalid", hashed_password="unused")
        db.add_all([actor, other, Port(id=1, name="Mumbai", code="mumbai", canonical_key="mumbai"),
                    CrewProfile(id=1, user_id=1, full_name="Crew", rank="AB", nationality="IN"),
                    VesselCall(id=1, vessel_name="Example", port_id=1, port_name="Mumbai", started_at=start, ended_at=end, status="ENDED"),
                    CrewAssignment(id=1, vessel_call_id=1, crew_profile_id=1, crew_name="Crew", source="MANIFEST", started_at=start, ended_at=end),
                    PortGeography(port_id=1, country_code="IN", evidence_reference="reviewed", updated_by_user_id=1)])
        db.commit()
        instant = start + timedelta(hours=2)
        local = instant.astimezone(ZoneInfo("Asia/Kolkata")).replace(tzinfo=None)
        body = SurveyIn(assignment_id=1, experience_local=local, survey_version=2, went_ashore="YES", difficulty="NONE")
        assert submit(body, db, actor)["created"] is True
        assert submit(body, db, actor)["created"] is False
        saved = own_survey(1, db, actor)["response"]
        assert saved["answers"]["timestamp_source"] == "port_local"
        assert saved["answers"]["went_ashore"] == "YES"
        assert saved["answers"]["outcome"] == "NO_SIGNIFICANT_IMPACT"
        submit(SurveyIn(assignment_id=1, experience_local=local, survey_version=2, went_ashore="NO", extra_charge="REQUESTED_NOT_PAID", amount_demanded=1000, amount_paid=0, currency="INR"), db, actor)
        saved = own_survey(1, db, actor)["response"]["answers"]
        assert (saved["amount_demanded"], saved["amount_paid"], saved["currency"]) == (1000, 0, "INR")
        with pytest.raises(HTTPException) as forbidden:
            own_survey(1, db, other)
        assert forbidden.value.status_code == 404
        with pytest.raises(HTTPException) as rejected:
            submit(SurveyIn(assignment_id=1, use_current_time=True, survey_version=2), db, actor)
        assert rejected.value.status_code == 422
        assert db.query(WelfareFeedback).count() == 1
        call = db.get(VesselCall, 1)
        assignment = db.get(CrewAssignment, 1)
        call.ended_at = assignment.ended_at = None
        for status in ("IN_PORT", "DEPARTING", "ARRIVED"):
            call.status = status
            db.commit()
            result = submit(SurveyIn(assignment_id=1, use_current_time=True, survey_version=2), db, actor)
            assert result["created"] is False
        assert db.query(WelfareFeedback).count() == 1
    engine.dispose()


def test_five_outcomes_and_denied_payment_example_are_distinct():
    from app.services.welfare_disclosure import safe_answers, participation_code
    from types import SimpleNamespace
    for outcome in ("YES", "NO", "ATTEMPTED_DENIED", "DID_NOT_ATTEMPT", "PERSONAL_CHOICE"):
        body = SurveyIn(assignment_id=1, use_current_time=True, survey_version=3, went_ashore=outcome)
        assert participation_code(body.model_dump()) == outcome
    body = SurveyIn(assignment_id=1, use_current_time=True, survey_version=3,
        went_ashore="ATTEMPTED_DENIED", barriers=["agent_extra_money"], severity="HIGH",
        extra_charge="REQUESTED_NOT_PAID", amount_demanded=1000, amount_paid=0,
        currency="INR", demanding_party="SHIPPING_AGENT")
    assert body.went_ashore == "ATTEMPTED_DENIED"
    assert body.amount_demanded == 1000 and body.amount_paid == 0
    public = safe_answers(SimpleNamespace(answers=body.model_dump()))
    assert public["went_ashore"] == "ATTEMPTED_DENIED"
    assert not {"amount_demanded", "amount_paid", "currency", "demanding_party"} & public.keys()
    assert participation_code({"went_ashore": "DID_NOT_ATTEMPT", "survey_version": 2}) == "LEGACY_NONATTEMPT_OR_CHOICE"


def test_new_outcome_branches_reject_obsolete_dependent_answers():
    for answers in (
        {"went_ashore": "ATTEMPTED_DENIED", "satisfaction": 5},
        {"went_ashore": "ATTEMPTED_DENIED", "facility_access": "YES"},
        {"went_ashore": "PERSONAL_CHOICE", "barriers": ["pass_denied"]},
        {"went_ashore": "DID_NOT_ATTEMPT", "severity": "HIGH"},
        {"went_ashore": "NO", "extra_charge": "NOT_REQUESTED", "demanding_party": "SHIPPING_AGENT"},
    ):
        with pytest.raises(ValidationError):
            SurveyIn(assignment_id=1, use_current_time=True, survey_version=3, **answers)


def test_participation_and_money_denominators_keep_legacy_and_voluntary_separate():
    from types import SimpleNamespace
    from app.api.v1.routes_welfare import statistics
    now = datetime.now(timezone.utc)
    choices = ["YES", "NO", "ATTEMPTED_DENIED", "DID_NOT_ATTEMPT", "PERSONAL_CHOICE"]
    rows = [SimpleNamespace(id=i, user_id=i, updated_at=now,
        answers={"survey_version": 3, "went_ashore": choice,
                 "extra_charge": "PAID" if i == 1 else "REQUESTED_NOT_PAID"})
        for i, choice in enumerate(choices, 1)]
    rows.append(SimpleNamespace(id=6, user_id=6, updated_at=now,
        answers={"survey_version": 2, "went_ashore": "DID_NOT_ATTEMPT"}))
    rows.append(SimpleNamespace(id=7, user_id=7, updated_at=now,
        answers={"survey_version": 2, "went_ashore": "NO"}))
    result = statistics(rows)
    # Every outcome shares one sample: the five answers that fit a single outcome. Unable is denied plus could not.
    for metric, count in (("went_ashore", 1), ("wanted_but_could_not", 1), ("attempted_and_denied", 1),
                          ("did_not_attempt", 1), ("personal_choice", 1), ("unable_to_go_ashore", 2)):
        assert (result[metric]["numerator"], result[metric]["denominator"]) == (count, 5)
    assert result["extra_charge_requested"]["numerator"] == 5
    assert result["extra_charge_paid"]["numerator"] == 1
    assert result["extra_charge_paid"]["denominator"] == 5
    for metric in ("legacy_nonattempt_or_choice", "legacy_unable_or_denied"):
        assert result[metric]["numerator"] == 1
        assert result[metric]["denominator"] == 7
    assert rows[-1].answers["went_ashore"] == "NO"


def test_version3_nonattempt_is_distinct_from_legacy_personal_choice_outcome():
    with pytest.raises(ValidationError):
        SurveyIn(assignment_id=1, use_current_time=True, survey_version=3,
            went_ashore="DID_NOT_ATTEMPT", nonparticipation_reason="WORK", outcome="PERSONAL_CHOICE")
    legacy = SurveyIn(assignment_id=1, use_current_time=True, survey_version=2,
        went_ashore="DID_NOT_ATTEMPT", outcome="PERSONAL_CHOICE")
    assert legacy.outcome == "PERSONAL_CHOICE"


def test_version3_demand_currency_does_not_require_optional_amounts():
    body = SurveyIn(assignment_id=1, use_current_time=True, survey_version=3,
        went_ashore="ATTEMPTED_DENIED", extra_charge="REQUESTED_NOT_PAID", currency="INR")
    assert body.amount_paid is None and body.amount_demanded is None
    for payment in ("NOT_REQUESTED", "PREFER_NOT_TO_SAY"):
        with pytest.raises(ValidationError):
            SurveyIn(assignment_id=1, use_current_time=True, survey_version=3,
                went_ashore="NO", extra_charge=payment, currency="INR")
    with pytest.raises(ValidationError):
        SurveyIn(assignment_id=1, use_current_time=True, survey_version=2,
            went_ashore="NO", extra_charge="REQUESTED_NOT_PAID", currency="INR")


def test_latest_ambiguous_answer_does_not_fall_back_to_older_outcome():
    from types import SimpleNamespace
    from datetime import timedelta
    from app.api.v1.routes_welfare import statistics
    now = datetime.now(timezone.utc)
    rows = [SimpleNamespace(id=1, user_id=1, vessel_call_id=1, updated_at=now-timedelta(days=1),
        answers={"survey_version": 3, "went_ashore": "NO"}),
        SimpleNamespace(id=2, user_id=1, vessel_call_id=1, updated_at=now,
        answers={"survey_version": 2, "went_ashore": "NO"})]
    result = statistics(rows)
    assert result["unable_to_go_ashore"]["denominator"] == 0
    assert result["unable_to_go_ashore"]["numerator"] == 0
    assert result["legacy_unable_or_denied"]["numerator"] == 1


def test_the_specification_survey_examples():
    """Master welfare specification, 25 Dec 2026, sections 12-14 and 27."""
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from app.api.v1.routes_welfare import CODES, statistics

    at = datetime(2026, 12, 25, tzinfo=timezone.utc)

    def response(number, person=None, call=1, hours=0, **answers):
        return SimpleNamespace(id=number, user_id=person or number, vessel_call_id=call, updated_at=at + timedelta(hours=hours),
                               answers={"survey_version": 3, **answers})

    def answered(key, *groups):
        values = [value for count, value in groups for _ in range(count)]
        return statistics([response(n, **{key: value}) for n, value in enumerate(values, 1)])

    access = answered("went_ashore", (12, "YES"), (3, "ATTEMPTED_DENIED"), (1, "NO"), (2, "DID_NOT_ATTEMPT"), (2, "PERSONAL_CHOICE"))
    assert [access[key]["percent"] for key in ("went_ashore", "unable_to_go_ashore", "attempted_and_denied")] == [60, 20, 15]
    outcomes = ("went_ashore", "attempted_and_denied", "wanted_but_could_not", "did_not_attempt", "personal_choice")
    assert sum(access[key]["numerator"] for key in outcomes) == 20
    assert answered("difficulty", (14, "NONE"), (4, "DELAYED"), (2, "PREVENTED"))["obstacles"]["percent"] == 30
    charges = answered("extra_charge", (15, "NOT_REQUESTED"), (2, "REQUESTED_NOT_PAID"), (3, "PAID"), (5, "PREFER_NOT_TO_SAY"))
    assert (charges["extra_charge_requested"]["percent"], charges["extra_charge_paid"]["percent"]) == (25, 15)
    satisfaction = answered("satisfaction", (6, 4), (2, 2), (2, None))["satisfaction"]
    assert (satisfaction["percent"], satisfaction["denominator"]) == (75, 8)

    # An edit replaces the whole submission: the barrier and the rating it dropped do not come back.
    code = sorted(CODES)[0]
    edited = statistics([response(1, person=7, barriers=[code], satisfaction=5), response(2, person=7, hours=1, barriers=[])])
    assert edited["barriers"] == [] and edited["satisfaction"]["denominator"] == 0
    # The same person on two calls is two answers, but one respondent.
    twice = statistics([response(1, person=7, barriers=[code]), response(2, person=7, call=2, barriers=[code])])
    assert (twice["respondents"], twice["responses"], twice["barriers"][0]["respondents"], twice["barriers"][0]["percent"]) == (1, 2, 2, 100)
