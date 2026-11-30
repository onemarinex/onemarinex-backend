from types import SimpleNamespace
from unittest.mock import patch
from datetime import datetime, timedelta, timezone
import os
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

import app.db.base  # noqa: F401
from app.api.v1 import routes_notifications as routes
from app.db.models.crew_sos import CrewSos
from app.db.models.crew_assignment import CrewAssignment
from app.db.models.crew_profile import CrewProfile
from app.db.models.agent_profile import AgentProfile
from app.db.models.notification import Notification
from app.db.models.notification_read import NotificationRead
from app.db.models.user import User
from app.db.models.vessel import Vessel
from app.db.models.vessel_call import VesselCall


def test_recipient_context_tracks_current_assignments_and_agency():
    engine = create_engine("sqlite:///:memory:")
    for model in (User, CrewProfile, AgentProfile, Vessel, VesselCall, CrewAssignment):
        model.__table__.create(engine)
    with Session(engine) as db:
        now = datetime.now(timezone.utc)
        db.add_all([
            User(id=1, email="crew@example.test", hashed_password="fixture", role="crew"),
            User(id=2, email="agent@example.test", hashed_password="fixture", role="agent"),
            CrewProfile(id=1, user_id=1, full_name="Crew", rank="Officer", nationality="IN"),
            AgentProfile(id=20, user_id=2, agency_name="Agency", location="Port", assigned_port="port", status="Active"),
            Vessel(id=5, agent_id=2, name="Ship", imo_number="IMO-5", vessel_type="Cargo", status="Active"),
            VesselCall(id=10, vessel_id=5, agency_id=20, port_name="port", vessel_name="Ship", status="ACTIVE", started_at=now - timedelta(hours=1)),
            CrewAssignment(id=1, crew_profile_id=1, vessel_call_id=10, crew_name="Crew", started_at=now - timedelta(hours=1)),
        ])
        db.commit()
        crew = SimpleNamespace(id=1, role="crew")
        assert routes._recipient_context(db, crew) == ("port", "Ship", {5}, {10}, None)
        assert routes._recipient_context(db, SimpleNamespace(id=2, role="agent")) == ("port", None, set(), set(), 20)
        db.get(CrewAssignment, 1).ended_at = now
        db.commit()
        assert routes._recipient_context(db, crew) == (None, None, set(), set(), None)
    engine.dispose()


def test_sos_feed_uses_exact_call_and_agency_for_list_count_and_read():
    engine = create_engine("sqlite:///:memory:")
    for model in (User, CrewSos, Notification, NotificationRead):
        model.__table__.create(engine)
    with Session(engine) as db:
        db.add(CrewSos(id=1, user_id=1, vessel_call_id=10, agency_id=20, status="ACTIVE"))
        db.add(Notification(id=1, sos_id=1, created_by=1, title="SOS", message="Sensitive", port_name="same", vessel="same"))
        db.commit()

        def visible(user, calls=(), agent=None):
            with patch.object(routes, "_recipient_context", return_value=("same", "same", set(), set(calls), agent)):
                return [n.id for n in routes._visible_notifications(db, user)]

        assert visible(SimpleNamespace(id=2, role="crew"), calls=[10]) == [1]
        assert visible(SimpleNamespace(id=3, role="crew"), calls=[11]) == []
        assert visible(SimpleNamespace(id=1, role="crew"), calls=[10]) == []
        assert visible(SimpleNamespace(id=4, role="agent"), agent=20) == [1]
        assert visible(SimpleNamespace(id=5, role="agent"), agent=21) == []
        wrong = SimpleNamespace(id=3, role="crew")
        with patch.object(routes, "_recipient_context", return_value=("same", "same", set(), {11}, None)):
            assert routes.get_unread_count(db=db, current_user=wrong) == {"count": 0}
            with pytest.raises(HTTPException) as error:
                routes.mark_notification_read(1, db=db, current_user=wrong)
            assert error.value.status_code == 404
        right = SimpleNamespace(id=2, role="crew")
        with patch.object(routes, "_recipient_context", return_value=("same", "same", set(), {10}, None)):
            assert routes.get_unread_count(db=db, current_user=right) == {"count": 1}
            assert routes.mark_notification_read(1, db=db, current_user=right) == {"status": "ok"}
            assert routes.get_unread_count(db=db, current_user=right) == {"count": 0}
        db.add(Notification(id=2, title="Notice", message="General", port_name="same", vessel="same"))
        db.add(Notification(id=3, title="SOS", message="Orphan", port_name="same", vessel="same", audience_type="sos"))
        db.commit()
        assert set(visible(right, calls=[10])) == {1, 2}
        assert visible(wrong, calls=[11]) == [2]
    engine.dispose()


def test_sos_feed_real_postgres_assignment_scope():
    url = os.environ.get("WELFARE_INVITATION_POSTGRES_URL")
    if not url:
        pytest.skip("Designated disposable PostgreSQL fixture is not configured")
    parsed = make_url(url)
    if (parsed.get_backend_name(), parsed.host, parsed.port, parsed.database, parsed.username) != (
        "postgresql", "127.0.0.1", 55957, "company_ops_fixture", "fixture"
    ):
        pytest.fail("Refusing to run outside the designated disposable local fixture")
    engine = create_engine(url)
    with engine.connect() as connection:
        transaction = connection.begin()
        with Session(bind=connection) as db:
            suffix = uuid4().hex
            agent = User(email=f"agent-{suffix}@example.test", hashed_password="fixture", role="agent")
            owner = User(email=f"owner-{suffix}@example.test", hashed_password="fixture", role="crew")
            crew = User(email=f"crew-{suffix}@example.test", hashed_password="fixture", role="crew")
            other = User(email=f"other-{suffix}@example.test", hashed_password="fixture", role="crew")
            db.add_all([agent, owner, crew, other]); db.flush()
            agency = AgentProfile(user_id=agent.id, agency_name="Agency", location="Port", status="Active")
            profile = CrewProfile(user_id=crew.id, full_name="Crew", rank="Officer", nationality="IN")
            vessel = Vessel(agent_id=agent.id, name="Ship", imo_number=f"IMO-{suffix}", vessel_type="Cargo", status="Active")
            db.add_all([agency, profile, vessel]); db.flush()
            call = VesselCall(vessel_id=vessel.id, agency_id=agency.id, vessel_name="Ship", status="ACTIVE", started_at=datetime.now(timezone.utc) - timedelta(hours=1))
            db.add(call); db.flush()
            assignment = CrewAssignment(crew_profile_id=profile.id, vessel_call_id=call.id, crew_name="Crew")
            sos = CrewSos(user_id=owner.id, vessel_call_id=call.id, agency_id=agency.id, status="ACTIVE")
            db.add_all([assignment, sos]); db.flush()
            notice = Notification(sos_id=sos.id, created_by=owner.id, title="SOS", message="Sensitive", audience_type="sos")
            db.add(notice); db.flush()
            def sees(user):
                return routes._visible_notifications_query(db, user).filter(Notification.id == notice.id).count() == 1
            assert sees(crew) and sees(agent)
            assert not sees(owner) and not sees(other)
            assignment.ended_at = datetime.now(timezone.utc)
            db.flush()
            assert not sees(crew)
        transaction.rollback()
    engine.dispose()
