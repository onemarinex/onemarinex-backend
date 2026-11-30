from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.db.base  # noqa: F401
from app.api.v1.routes_crew import SosCancelIn, cancel_active_sos
from app.api.v1.routes_sos import SosStatusUpdateIn, update_sos_status
from app.db.models.crew_sos import CrewSos, CrewSosTimelineEvent
from app.db.models.sos_delivery import SosDelivery


def test_cancellation_targets_one_case_and_records_one_event():
    engine = create_engine("sqlite:///:memory:")
    CrewSos.__table__.create(engine)
    CrewSosTimelineEvent.__table__.create(engine)
    SosDelivery.__table__.create(engine)
    user = SimpleNamespace(id=1, role="crew", name="Crew member")
    with Session(engine) as db:
        db.add_all([CrewSos(id=1, user_id=1, status="ACTIVE"), CrewSos(id=2, user_id=1, status="CLOSED")])
        db.commit()
        assert cancel_active_sos(SosCancelIn(sos_id=1, status_version=1), db=db, current_user=user)["status"] == "cancelled"
        db.get(CrewSos, 2).status = "ACTIVE"
        db.commit()
        with pytest.raises(HTTPException) as error:
            cancel_active_sos(SosCancelIn(sos_id=1, status_version=1), db=db, current_user=user)
        assert error.value.status_code == 409
        assert db.get(CrewSos, 1).status == "CANCELLED"
        assert db.get(CrewSos, 1).status_version == 2
        assert db.get(CrewSos, 2).status == "ACTIVE"
        events = db.query(CrewSosTimelineEvent).all()
        assert len(events) == 1
        assert (events[0].sos_id, events[0].event_type, events[0].actor_name) == (1, "CANCELLED", "Crew member")
        with pytest.raises(HTTPException) as denied:
            cancel_active_sos(SosCancelIn(sos_id=2, status_version=1), db=db, current_user=SimpleNamespace(id=2, role="crew"))
        assert denied.value.status_code == 404
        assert db.get(CrewSos, 2).status == "ACTIVE"
    engine.dispose()


def test_stale_crew_and_staff_actions_do_not_overwrite_newer_status():
    engine = create_engine("sqlite:///:memory:")
    CrewSos.__table__.create(engine)
    CrewSosTimelineEvent.__table__.create(engine)
    SosDelivery.__table__.create(engine)
    with Session(engine) as db:
        db.add(CrewSos(id=1, user_id=1, status="ACTIVE"))
        db.commit()
        staff = SimpleNamespace(role="superadmin", name="Responder")
        crew = SimpleNamespace(id=1, role="crew", name="Crew")
        update_sos_status(1, SosStatusUpdateIn(status="ACKNOWLEDGED", status_version=1), db=db, current_user=staff)
        with pytest.raises(HTTPException) as stale_crew:
            cancel_active_sos(SosCancelIn(sos_id=1, status_version=1), db=db, current_user=crew)
        assert stale_crew.value.status_code == 409
        assert db.get(CrewSos, 1).status == "ACKNOWLEDGED"
        cancel_active_sos(SosCancelIn(sos_id=1, status_version=2), db=db, current_user=crew)
        with pytest.raises(HTTPException) as stale_staff:
            update_sos_status(1, SosStatusUpdateIn(status="CLOSED", status_version=2,
                              resolution_summary="Crew safe"), db=db, current_user=staff)
        assert stale_staff.value.status_code == 409
        assert db.get(CrewSos, 1).status == "CANCELLED"
        assert db.get(CrewSos, 1).status_version == 3
        assert [event.event_type for event in db.query(CrewSosTimelineEvent).order_by(CrewSosTimelineEvent.id)] == ["ACKNOWLEDGED", "CANCELLED"]
    engine.dispose()
