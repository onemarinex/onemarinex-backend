from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.db.base  # noqa: F401
from app.api.v1.routes_sos import SosStatusUpdateIn, get_sos_timeline, list_sos_requests, update_sos_status
from app.db.models.agent_profile import AgentProfile
from app.db.models.crew_sos import CrewSos, CrewSosTimelineEvent
from app.db.models.user import User


def test_suspended_agent_loses_access_to_owned_sos():
    engine = create_engine("sqlite:///:memory:")
    for model in (User, AgentProfile, CrewSos, CrewSosTimelineEvent):
        model.__table__.create(engine)
    with Session(engine) as db:
        db.add(User(id=1, email="agent@example.com", hashed_password="fixture", role="agent"))
        db.add(AgentProfile(id=1, user_id=1, agency_name="Agency", location="Port", status="Active"))
        db.add(CrewSos(id=1, agency_id=1, status="ACTIVE"))
        db.commit()
        actor = SimpleNamespace(id=1, role="agent", name="Agent")
        assert [case["id"] for case in list_sos_requests(db=db, current_user=actor)] == [1]
        db.get(AgentProfile, 1).status = "Inactive"
        db.commit()
        assert list_sos_requests(db=db, current_user=actor) == []
        with pytest.raises(HTTPException) as read:
            get_sos_timeline(1, db=db, current_user=actor)
        assert read.value.status_code == 404
        with pytest.raises(HTTPException) as write:
            update_sos_status(1, SosStatusUpdateIn(status="ACKNOWLEDGED", status_version=1), db=db, current_user=actor)
        assert write.value.status_code == 404
        assert db.get(CrewSos, 1).status == "ACTIVE"
        assert db.query(CrewSosTimelineEvent).count() == 0
    engine.dispose()
