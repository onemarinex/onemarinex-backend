"""D08-T24: publisher-rendered exports retain exact bytes through SOS corrections."""
import asyncio
import hashlib
from io import BytesIO
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from reportlab.pdfgen import canvas
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from starlette.requests import Request

import app.db.base
from app.db.base import Base
from app.api.v1.routes_incidents import (
    create_agent_safety_report_snapshot, get_agent_safety_report_snapshot,
    get_agent_safety_report_pdf, retain_agent_safety_report_pdf,
)
from app.api.v1.routes_sos import SosNoteIn, edit_sos_note
from app.db.models.agent_profile import AgentProfile
from app.db.models.crew_sos import CrewSos, CrewSosNote, CrewSosTimelineEvent
from app.db.models.report_snapshot import ReportSnapshot
from app.db.models.user import User


def pdf(text_value):
    output = BytesIO()
    document = canvas.Canvas(output, invariant=1)
    document.drawString(30, 750, text_value)
    document.save()
    return output.getvalue()


def request(content, digest, *, content_type="application/pdf", options='{"notes":true}'):
    sent = False
    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": content}
    return Request({"type": "http", "method": "PUT", "path": "/",
        "headers": [(b"content-type", content_type.encode()),
                    (b"x-report-payload-sha256", digest.encode()),
                    (b"x-report-render-options", options.encode())]}, receive)


@pytest.fixture
def context():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([User(id=1, role="superadmin", email="admin@example.invalid", hashed_password="x"),
                    User(id=2, role="agent", email="agent@example.invalid", hashed_password="x"),
                    User(id=3, role="agent", email="other@example.invalid", hashed_password="x")])
        db.flush()
        agency = AgentProfile(id=1, user_id=2, agency_name="Original Agency", location="Mumbai")
        db.add_all([agency, AgentProfile(id=2, user_id=3, agency_name="Other Agency", location="Mumbai")])
        db.flush()
        db.add(CrewSos(id=1, user_id=2, agency_id=1, status="ACTIVE", vessel="Original vessel"))
        db.flush()
        db.add(CrewSosNote(id=1, sos_id=1, author_user_id=1, author_name="Admin", note="Original note"))
        db.commit()
        yield db, SimpleNamespace(id=1, role="superadmin", name="Admin"), agency
    engine.dispose()


def create(context):
    db, actor, _ = context
    return create_agent_safety_report_snapshot("sos", 1, db, actor)


def retain(context, snapshot, data, **kwargs):
    db, actor, _ = context
    return asyncio.run(retain_agent_safety_report_pdf(snapshot["snapshot_id"],
        request(data, snapshot["payload_sha256"], **kwargs), db, actor))


def test_old_pdf_and_payload_survive_note_correction_and_branding_change(context):
    db, actor, agency = context
    first = create(context)
    original = pdf("Original note; Original Agency")
    retained = retain(context, first, original)
    assert retained["pdf_artifact_kind"] == "publisher-rendered"
    assert retained["pdf_sha256"] == hashlib.sha256(original).hexdigest()
    assert retained["pdf_render_options"] == {"notes": True}
    assert retain(context, first, original)["pdf_sha256"] == retained["pdf_sha256"]
    edit_sos_note(1, SosNoteIn(note="Corrected note"), db, actor)
    agency.agency_name = "Later Agency Brand"
    db.commit()
    later = create(context)
    assert later["payload_sha256"] != first["payload_sha256"]
    assert first["payload"]["notes"][0]["note"] == "Original note"
    corrected = later["payload"]["notes"][0]
    assert corrected["note"] == "Corrected note"
    assert corrected["last_edited_by_user_id"] == actor.id and corrected["edited_at"]
    new_pdf = pdf("Corrected note; Later Agency Brand")
    retain(context, later, new_pdf)
    old = get_agent_safety_report_pdf(first["snapshot_id"], db, actor)
    assert old.body == original and old.headers["x-report-sha256"] == retained["pdf_sha256"]
    assert get_agent_safety_report_pdf(later["snapshot_id"], db, actor).body == new_pdf
    assert get_agent_safety_report_snapshot(first["snapshot_id"], db, actor)["payload"] == first["payload"]
    event = db.query(CrewSosTimelineEvent).filter_by(event_type="NOTE_EDITED").one()
    assert event.actor_user_id == actor.id and event.event_time is not None
    assert "Before: Original note" in event.detail and "After: Corrected note" in event.detail
    with pytest.raises(HTTPException) as rejected:
        retain(context, first, new_pdf)
    assert rejected.value.status_code == 409
    assert get_agent_safety_report_pdf(first["snapshot_id"], db, actor).body == original


def test_pdf_access_and_publisher_binding_match_snapshot_scope(context):
    db, actor, _ = context
    snapshot = create(context)
    data = pdf("Original note")
    with pytest.raises(HTTPException) as wrong_hash:
        retain(context, {**snapshot, "payload_sha256": "0" * 64}, data)
    assert wrong_hash.value.status_code == 409
    assert db.get(ReportSnapshot, snapshot["snapshot_id"]).pdf_bytes is None
    retain(context, snapshot, data)
    own_agent = SimpleNamespace(id=2, role="agent")
    other_agent = SimpleNamespace(id=3, role="agent")
    assert get_agent_safety_report_pdf(snapshot["snapshot_id"], db, own_agent).body == data
    with pytest.raises(HTTPException) as wrong_actor:
        asyncio.run(retain_agent_safety_report_pdf(snapshot["snapshot_id"], request(data, snapshot["payload_sha256"]), db, own_agent))
    assert wrong_actor.value.status_code == 403
    with pytest.raises(HTTPException) as wrong_scope:
        get_agent_safety_report_pdf(snapshot["snapshot_id"], db, other_agent)
    assert wrong_scope.value.status_code == 404
    with pytest.raises(HTTPException) as wrong_role:
        get_agent_safety_report_pdf(snapshot["snapshot_id"], db, SimpleNamespace(id=2, role="crew"))
    assert wrong_role.value.status_code == 403


@pytest.mark.parametrize("data,kwargs,code", [(b"not a PDF", {}, 422), (b"%PDF-1.3\n%%EOF", {"content_type": "text/plain"}, 415),
    (b"%PDF-1.3\n%%EOF", {"options": '{"notes":"true"}'}, 422), (b"%PDF-1.3\n%%EOF", {"options": '{"unexpected":true}'}, 422)])
def test_invalid_artifacts_are_not_retained(context, data, kwargs, code):
    db, *_ = context
    snapshot = create(context)
    with pytest.raises(HTTPException) as denied:
        retain(context, snapshot, data, **kwargs)
    assert denied.value.status_code == code
    assert db.get(ReportSnapshot, snapshot["snapshot_id"]).pdf_bytes is None


def test_unretained_old_payload_is_available_without_guessed_pdf(context):
    db, actor, _ = context
    snapshot = create(context)
    assert not snapshot["pdf_available"]
    with pytest.raises(HTTPException) as unavailable:
        get_agent_safety_report_pdf(snapshot["snapshot_id"], db, actor)
    assert unavailable.value.status_code == 409
    assert get_agent_safety_report_snapshot(snapshot["snapshot_id"], db, actor)["payload"] == snapshot["payload"]


def test_orm_cannot_rewrite_payload_or_retained_bytes(context):
    db, *_ = context
    snapshot = create(context)
    retain(context, snapshot, pdf("Original"))
    row = db.get(ReportSnapshot, snapshot["snapshot_id"])
    row.pdf_bytes = pdf("Replacement")
    with pytest.raises(ValueError, match="immutable"):
        db.flush()
    db.rollback()
    row = db.get(ReportSnapshot, snapshot["snapshot_id"])
    row.payload = {"rewritten": True}
    with pytest.raises(ValueError, match="immutable"):
        db.flush()
