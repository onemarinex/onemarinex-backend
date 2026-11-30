from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import app.db.base  # noqa: F401
from app.api.v1.routes_crew import SOSTriggerIn, trigger_sos
from app.db.models.crew_profile import CrewProfile
from app.db.models.crew_sos import CrewSos
from app.db.models.user import User
from app.services.port_time import utc_now


def test_same_request_returns_original_case_and_does_not_dispatch():
    engine = create_engine("sqlite:///:memory:")
    for model in (User, CrewProfile, CrewSos):
        model.__table__.create(engine)
    with Session(engine) as db:
        db.add(User(id=1, email="crew@example.com", hashed_password="fixture", role="crew"))
        db.add(CrewProfile(id=1, user_id=1, full_name="Crew", rank="Officer", nationality="IN"))
        db.add(CrewSos(id=7, user_id=1, trip_id="trip-1", client_request_id="request-123", status="ACTIVE"))
        db.commit()
        user = SimpleNamespace(id=1, role="crew")
        body = SOSTriggerIn(trip_id="trip-1", lat=18, lng=84, location_captured_at=utc_now(), client_request_id="request-123")
        result = trigger_sos(body, db=db, current_user=user)
        assert result["id"] == 7 and result["case_status"] == "ACTIVE"
        with pytest.raises(HTTPException) as mismatch:
            trigger_sos(body.model_copy(update={"trip_id": "trip-2"}), db=db, current_user=user)
        assert mismatch.value.status_code == 409
        with pytest.raises(HTTPException) as duplicate:
            trigger_sos(body.model_copy(update={"client_request_id": "request-456"}), db=db, current_user=user)
        assert duplicate.value.status_code == 409
        assert db.query(CrewSos).count() == 1
        db.get(CrewSos, 7).status = "CLOSED"
        db.commit()
        assert trigger_sos(body, db=db, current_user=user)["case_status"] == "CLOSED"
    engine.dispose()


def test_database_allows_only_one_open_case_per_owner_and_unique_request():
    engine = create_engine("sqlite:///:memory:")
    CrewSos.__table__.create(engine)
    with Session(engine) as db:
        db.add(CrewSos(user_id=1, status="ACTIVE", client_request_id="request-123"))
        db.commit()
        db.add(CrewSos(user_id=1, status="ACKNOWLEDGED", client_request_id="request-456"))
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()
        db.query(CrewSos).one().status = "CLOSED"
        db.commit()
        db.add(CrewSos(user_id=1, status="ACTIVE", client_request_id="request-123"))
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()
        db.add(CrewSos(user_id=1, status="ACTIVE", client_request_id="request-456"))
        db.commit()
        assert db.query(CrewSos).count() == 2
    engine.dispose()
