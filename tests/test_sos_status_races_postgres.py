"""D08-T10/T11: competing authenticated SOS transitions on separate PostgreSQL sessions."""
import os
from concurrent.futures import ThreadPoolExecutor
from queue import Queue
from threading import Event
from time import monotonic, sleep
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.api.v1 import routes_crew, routes_sos
from app.db.base import Base
from app.db.models.agent_profile import AgentProfile
from app.db.models.crew_sos import CrewSos, CrewSosTimelineEvent
from app.db.models.sos_delivery import SosDelivery
from app.db.models.user import User
from app.db.session import get_db
from app.services.auth_sessions import create_session
from app.services.sos_delivery_store import enqueue


@pytest.fixture
def database():
    url = os.environ.get("WELFARE_INVITATION_POSTGRES_URL")
    if not url:
        pytest.skip("Disposable PostgreSQL fixture required")
    u = make_url(url)
    if (u.get_backend_name(), u.host, u.port, u.database, u.username) != (
        "postgresql", "127.0.0.1", 55957, "company_ops_fixture", "fixture"
    ) or u.query:
        pytest.fail("Refusing to use a database outside the local fixture")
    schema = "sos_race_" + uuid4().hex
    control = create_engine(url)
    with control.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema} -clock_timeout=15000"})
    try:
        Base.metadata.create_all(engine)
        yield engine
    finally:
        engine.dispose()
        with control.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        control.dispose()


@pytest.mark.parametrize("terminal,ack_role,terminal_role", [
    pytest.param("CLOSED", "superadmin", "agent", id="D08-T10"),
    pytest.param("CANCELLED", "agent", "crew", id="D08-T11"),
])
@pytest.mark.parametrize("ack_first", [False, True], ids=["terminal-first", "ack-first"])
def test_sos_status_race(database, terminal, ack_role, terminal_role, ack_first):
    with Session(database) as db:
        users = {r: User(email=f"{r}@example.invalid", role=r, hashed_password="x")
                 for r in ("agent", "superadmin", "crew")}
        db.add_all(users.values())
        db.flush()
        ids = {r: user.id for r, user in users.items()}
        agent = AgentProfile(user_id=ids["agent"], agency_name="Agency", location="Port")
        db.add(agent)
        db.flush()
        sos = CrewSos(user_id=ids["crew"], agency_id=agent.id, status="ACTIVE", status_version=4)
        db.add(sos)
        db.flush()
        case_id = sos.id
        intent = enqueue(db, sos_id=case_id, channel="EMAIL", recipient_key="ship",
                         destination="ship@example.invalid", message_kind="SHIP")
        db.flush()
        intent_id = intent.id
        headers = {r: {"Authorization": "Bearer " + create_session(db, user, "user")[0]}
                   for r, user in users.items()}
        db.commit()

    # Pause the winning transaction after it acquires the SOS row. Confirm
    # PostgreSQL actually blocks the other request before letting it commit.
    ready, release = Event(), Event()
    pids = Queue()

    def hold_commit(session):
        if not release.is_set():
            ready.set()
            assert release.wait(15)

    def request_session():
        with Session(database) as db:
            if not release.is_set():
                pids.put(db.scalar(text("SELECT pg_backend_pid()")))
                event.listen(db, "before_commit", hold_commit)
            yield db

    app = FastAPI()
    app.include_router(routes_crew.router, prefix="/crew")
    app.include_router(routes_sos.router, prefix="/sos")
    app.dependency_overrides[get_db] = request_session
    ack = "ACKNOWLEDGED"
    roles = {ack: ack_role, terminal: terminal_role}
    summary = "QA passenger confirmed safe"

    def submit(action, version):
        auth = headers[roles[action]]
        with TestClient(app) as client:
            if action == "CANCELLED":
                return client.post("/crew/sos/cancel", headers=auth,
                                   json={"sos_id": case_id, "status_version": version})
            body = {"status": action, "status_version": version}
            if action == "CLOSED":
                body["resolution_summary"] = summary
            return client.patch(f"/sos/{case_id}/status", headers=auth, json=body)

    def check_history(*actions):
        with Session(database) as db:
            row = db.get(CrewSos, case_id)
            assert (row.status, row.status_version) == (actions[-1], 4 + len(actions))
            assert (row.acknowledged_at is not None) == (ack in actions)
            assert (row.closed_at is not None) == ("CLOSED" in actions)
            assert (row.cancelled_at is not None) == ("CANCELLED" in actions)
            delivery = db.query(SosDelivery).filter_by(sos_id=case_id).one()
            assert (delivery.id, delivery.attempt_count) == (intent_id, 0)
            assert (delivery.status, delivery.outcome_code) == (
                ("NOT_SENT", "CASE_ENDED") if terminal in actions else ("PENDING", None)
            )
            events = db.query(CrewSosTimelineEvent).filter_by(sos_id=case_id).order_by(CrewSosTimelineEvent.id)
            assert [(e.event_type, e.status_version, e.actor_role, e.actor_user_id, e.detail)
                    for e in events] == [
                (a, v, roles[a], ids[roles[a]], summary if a == "CLOSED" else None)
                for v, a in enumerate(actions, 5)
            ]

    winner, loser = (ack, terminal) if ack_first else (terminal, ack)
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(submit, winner, 4)
        try:
            assert ready.wait(10)
            owning_pid = pids.get(timeout=5)
            second = workers.submit(submit, loser, 4)
            waiting_pid = pids.get(timeout=5)
            assert owning_pid != waiting_pid
            with database.connect() as observer:
                deadline = monotonic() + 8
                while owning_pid not in observer.scalar(text("SELECT pg_blocking_pids(:pid)"), {"pid": waiting_pid}):
                    assert monotonic() < deadline, "Second request did not wait on the winning row lock"
                    sleep(0.02)
        finally:
            release.set()
        accepted, rejected = first.result(timeout=10), second.result(timeout=10)
    assert accepted.status_code == 200, accepted.text
    assert rejected.status_code == 409, rejected.text
    assert "Refresh" in rejected.json()["detail"]
    assert rejected.headers["X-SOS-Status"] == winner
    assert rejected.headers["X-SOS-Status-Version"] == "5"
    check_history(winner)
    if ack_first:
        with TestClient(app) as client:
            if terminal_role == "crew":
                current = client.get("/crew/sos/active", headers=headers["crew"]).json()
            else:
                current = client.get("/sos/admin", headers=headers["agent"]).json()[0]
        assert (current["id"], current["status"], current["status_version"]) == (case_id, ack, 5)
        refreshed = submit(terminal, current["status_version"])
        assert refreshed.status_code == 200, refreshed.text
    final_version = 6 if ack_first else 5
    if terminal == "CLOSED":
        assert submit(terminal, final_version).status_code == 200
    conflict = submit(ack, final_version)
    assert conflict.status_code == 409
    assert conflict.headers["X-SOS-Status"] == terminal
    assert conflict.headers["X-SOS-Status-Version"] == str(final_version)
    check_history(*([ack, terminal] if ack_first else [terminal]))
