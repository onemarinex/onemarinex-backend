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
    survey(went_ashore="DID_NOT_ATTEMPT", nonparticipation_reason="REST_CHOICE")
    for answers in (
        {"went_ashore": "YES", "difficulty": "PREVENTED"},
        {"went_ashore": "YES", "difficulty": "NONE", "barriers": ["transport_unavailable"]},
        {"went_ashore": "NO", "satisfaction": 5},
        {"went_ashore": "DID_NOT_ATTEMPT", "barriers": ["transport_unavailable"]},
        {"went_ashore": "YES", "extra_charge": "PAID", "currency": "INR"},
        {"went_ashore": "NO", "outcome": "NO_SIGNIFICANT_IMPACT"},
        {"went_ashore": "NO", "extra_charge": "REQUESTED_NOT_PAID"},
        {"went_ashore": "YES", "difficulty": "NONE", "outcome": "DELAYED_SHORTENED"},
        {"went_ashore": "YES", "difficulty": "DELAYED", "outcome": "NO_SIGNIFICANT_IMPACT"},
    ):
        with pytest.raises(ValidationError):
            survey(**answers)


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
        for status in ("IN_PORT", "DEPARTING"):
            call.status = status
            db.commit()
            result = submit(SurveyIn(assignment_id=1, use_current_time=True, survey_version=2), db, actor)
            assert result["created"] is False
        assert db.query(WelfareFeedback).count() == 1
    engine.dispose()
