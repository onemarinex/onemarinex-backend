"""SOS-27/28/35, D08-CLOSE stale response, F12-05 and F12-06."""
import asyncio
import os
from datetime import timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

import app.db.base  # noqa: F401
from app.api.v1 import routes_incidents as ri
from app.api.v1.routes_crew import SosCancelIn, cancel_active_sos
from app.api.v1.routes_sos import (
    SosNoteIn, SosStatusUpdateIn, SosTimelineEntryIn, delete_sos_note, delete_sos_timeline_entry,
    edit_sos_note, edit_sos_timeline_entry, update_sos_status,
)
from app.db.base import Base
from app.db.models.crew_sos import CrewSos, CrewSosNote, CrewSosTimelineEvent
from app.db.models.incident import Incident, IncidentNote, IncidentStatus, IncidentType
from app.db.models.sos_delivery import SosDelivery

ADMIN = SimpleNamespace(id=7, role="superadmin", name="Responder")
CREW = SimpleNamespace(id=1, role="crew", name="Crew")


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    for model in (CrewSos, CrewSosTimelineEvent, CrewSosNote, SosDelivery):
        model.__table__.create(engine)
    with Session(engine) as session:
        session.add(CrewSos(id=1, user_id=1, status="ACTIVE"))
        session.commit()
        yield session
    engine.dispose()


def test_status_change_records_actor_identity_revision_and_aware_time(db):
    update_sos_status(1, SosStatusUpdateIn(status="ACKNOWLEDGED", status_version=1), db=db, current_user=ADMIN)
    event = db.query(CrewSosTimelineEvent).one()
    assert (event.actor_user_id, event.actor_role, event.actor_name, event.status_version) == (7, "superadmin", "Responder", 2)
    # SQLite drops tzinfo on read, so check what the handler assigned.
    sos = db.get(CrewSos, 1)
    db.expire_all()
    cancel_active_sos(SosCancelIn(sos_id=1, status_version=2), db=db, current_user=CREW)
    cancel = db.query(CrewSosTimelineEvent).filter_by(event_type="CANCELLED").one()
    assert (cancel.actor_user_id, cancel.actor_role, cancel.status_version) == (1, "crew", 3)
    assert sos.status == "CANCELLED"


def test_handlers_assign_timezone_aware_utc(db, monkeypatch):
    seen = {}
    original = db.commit

    def capture():
        seen["ack"] = db.get(CrewSos, 1).acknowledged_at
        original()

    monkeypatch.setattr(db, "commit", capture)
    update_sos_status(1, SosStatusUpdateIn(status="ACKNOWLEDGED", status_version=1), db=db, current_user=ADMIN)
    assert seen["ack"].tzinfo is not None and seen["ack"].utcoffset().total_seconds() == 0


def test_stale_write_returns_current_authoritative_revision(db):
    update_sos_status(1, SosStatusUpdateIn(status="ACKNOWLEDGED", status_version=1), db=db, current_user=ADMIN)
    with pytest.raises(HTTPException) as staff:
        update_sos_status(1, SosStatusUpdateIn(status="CLOSED", status_version=1, resolution_summary="ok"),
                          db=db, current_user=ADMIN)
    assert staff.value.status_code == 409
    assert staff.value.headers == {"X-SOS-Status": "ACKNOWLEDGED", "X-SOS-Status-Version": "2"}
    with pytest.raises(HTTPException) as crew:
        cancel_active_sos(SosCancelIn(sos_id=1, status_version=1), db=db, current_user=CREW)
    assert crew.value.status_code == 409
    assert crew.value.headers == {"X-SOS-Status": "ACKNOWLEDGED", "X-SOS-Status-Version": "2"}
    assert db.get(CrewSos, 1).status == "ACKNOWLEDGED"


def test_note_and_entry_changes_append_before_after_audit(db):
    db.add(CrewSosNote(id=5, sos_id=1, author_user_id=7, author_name="Responder", note="first text"))
    db.add(CrewSosTimelineEvent(id=9, sos_id=1, source="superadmin", event_type="update", label="Driver called"))
    db.commit()
    edit_sos_note(5, SosNoteIn(note="second text"), db=db, current_user=ADMIN)
    delete_sos_note(5, db=db, current_user=ADMIN)
    edit_sos_timeline_entry(9, SosTimelineEntryIn(label="Driver arrived"), db=db, current_user=ADMIN)
    delete_sos_timeline_entry(9, db=db, current_user=ADMIN)
    audit = db.query(CrewSosTimelineEvent).filter_by(source="audit").order_by(CrewSosTimelineEvent.id).all()
    assert [a.event_type for a in audit] == ["NOTE_EDITED", "NOTE_DELETED", "TIMELINE_EDITED", "TIMELINE_DELETED"]
    assert "Before: first text" in audit[0].detail and "After: second text" in audit[0].detail
    assert "Removed text: second text" in audit[1].detail
    assert "Driver called" in audit[2].detail and "Driver arrived" in audit[2].detail
    assert "Driver arrived" in audit[3].detail
    assert all((a.actor_user_id, a.actor_role) == (7, "superadmin") for a in audit)


def test_closed_case_rejects_note_change_without_audit_row(db):
    db.add(CrewSosNote(id=5, sos_id=1, author_user_id=7, note="text"))
    db.get(CrewSos, 1).status = "CLOSED"
    db.commit()
    with pytest.raises(HTTPException) as locked:
        edit_sos_note(5, SosNoteIn(note="late"), db=db, current_user=ADMIN)
    assert locked.value.status_code == 409
    db.rollback()
    assert db.query(CrewSosTimelineEvent).count() == 0
    assert db.get(CrewSosNote, 5).note == "text"


def test_incident_note_author_is_the_authenticated_caller(monkeypatch):
    added = []

    class FakeDb:
        def add(self, row): added.append(row)
        def commit(self): pass
        def refresh(self, row): pass

    async def fake_get_incident(*args, **kwargs):
        return SimpleNamespace(id=3)

    monkeypatch.setattr(ri, "get_incident", fake_get_incident)
    asyncio.run(ri.add_incident_note(3, ri.IncidentNoteBase(note="seen", author_name="Someone Else"),
                                     db=FakeDb(), current_user=ADMIN))
    assert (added[0].author_user_id, added[0].author_name) == (7, "Responder")


def test_incident_status_waiter_sees_committed_terminal_state():
    """F12-06 on PostgreSQL: two Sessions; the second already holds a stale ACTIVE copy."""
    url = os.environ.get("DATABASE_URL", "")
    parsed = make_url(url) if url else None
    if not parsed or parsed.get_backend_name() != "postgresql" or parsed.host not in {"127.0.0.1", "localhost"}:
        pytest.skip("Needs a disposable local PostgreSQL DATABASE_URL")
    schema = f"test_f12_06_{uuid4().hex}"
    control = create_engine(url)
    with control.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema} -clock_timeout=5000"})
    try:
        Base.metadata.create_all(engine)
        with Session(engine) as seed:
            seed.add(Incident(id=1, incident_id="INC-1", type=list(IncidentType)[0],
                              title="t", description="d", status=IncidentStatus.ACTIVE))
            seed.commit()
        with Session(engine) as stale, Session(engine) as winner:
            assert stale.get(Incident, 1).status == IncidentStatus.ACTIVE  # identity map now holds ACTIVE
            asyncio.run(ri.update_incident_status(1, ri.StatusUpdate(status=IncidentStatus.RESOLVED),
                                                  db=winner, current_user=ADMIN))
            with pytest.raises(HTTPException) as late:
                asyncio.run(ri.update_incident_status(1, ri.StatusUpdate(status=IncidentStatus.INVESTIGATING),
                                                      db=stale, current_user=ADMIN))
            assert late.value.status_code == 409
        with Session(engine) as check:
            assert check.get(Incident, 1).status == IncidentStatus.RESOLVED
    finally:
        engine.dispose()
        with control.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        control.dispose()
