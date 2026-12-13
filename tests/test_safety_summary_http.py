"""D08-T27. SOS acknowledgement latency and incident resolution are separate metrics."""
from datetime import timedelta

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.v1 import routes_incidents, routes_sos
from app.api.v1.routes_auth import get_current_user
from app.db.base import Base
from app.db.models.agent_profile import AgentProfile
from app.db.models.crew_sos import CrewSos
from app.db.models.incident import Incident, IncidentStatus, IncidentType
from app.db.models.user import User
from app.db.session import get_db
from app.services.port_time import agent_port_day
from context_fixtures import registered_port


def test_acknowledgement_average_and_port_day_resolution_are_independent():
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        port = registered_port(db, name="Visakhapatnam")
        for i in (1, 2):
            db.add(User(id=i, role="agent", email=f"agent{i}@example.invalid", hashed_password="x"))
            db.add(AgentProfile(id=i, user_id=i, agency_name=f"Agency {i}", assigned_port=port.code, location=port.name))
        for i in range(3, 7):
            db.add(User(id=i, role="crew", email=f"crew{i}@example.invalid", hashed_password="x"))
        db.commit()
        actor = db.get(User, 1)
        start, end, _ = agent_port_day(db, actor)
        assert (start.hour, start.minute) == (18, 30)
        for i, agency, seconds in [(1, 1, 120), (2, 1, 360), (3, 1, None), (4, 2, 900)]:
            db.add(CrewSos(id=i, agency_id=agency, user_id=i + 2, created_at=start - timedelta(hours=1),
                           status="ACKNOWLEDGED" if seconds else "ACTIVE",
                           acknowledged_at=start - timedelta(hours=1) + timedelta(seconds=seconds) if seconds else None))
        for i, agency, resolved in [(1, 1, None), (2, 1, start), (3, 1, start - timedelta(seconds=1)),
                                    (4, 1, end), (5, 2, start)]:
            db.add(Incident(id=i, incident_id=f"INC-{i}", agency_id=agency, title="Fixture",
                            description="Local test", type=IncidentType.CREW, resolved_at=resolved,
                            status=IncidentStatus.RESOLVED if resolved else IncidentStatus.ACTIVE))
        db.commit()
        app = FastAPI()
        app.include_router(routes_incidents.router, prefix="/incidents")
        app.include_router(routes_sos.router, prefix="/sos")
        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[get_current_user] = lambda: actor
        with TestClient(app) as client:
            def check(active, opened, resolved):
                response = client.get("/incidents/agent/summary")
                assert response.status_code == 200, response.text
                assert response.json() == dict(active_sos=active, open_incidents=opened,
                                               investigating_incidents=0, resolved_today=resolved,
                                               avg_response_seconds=240)

            check(3, 1, 1)
            close = client.patch("/sos/1/status", json={"status": "CLOSED", "status_version": 1,
                                                        "resolution_summary": "Crew member safe"})
            assert close.status_code == 200, close.text
            check(2, 1, 1)
            resolution = client.patch("/incidents/1/status", json={"status": "RESOLVED"})
            assert resolution.status_code == 200, resolution.text
            check(2, 0, 2)
    engine.dispose()
