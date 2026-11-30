"""Real request and revocation serialization in a guarded disposable UUID schema."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from threading import Event

import pytest

from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.orm import Session

from app.db.models.welfare_organization import WelfareOrganization
from app.services import welfare_survey_analytics as service
from test_welfare_publication_postgres import publication_postgres, migrate  # noqa: F401
from test_welfare_survey_analytics import ORG_MODELS, app_for, get, seed_organizations


def prepare(engine):
    migrate(engine)
    for model in ORG_MODELS:
        model.__table__.create(engine)
    with Session(engine) as db:
        seed_organizations(db)


def test_real_requests_share_catalogue_without_private_source_queries(publication_postgres):
    engine = publication_postgres
    prepare(engine)
    statements = []
    def capture(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement.lower())
    event.listen(engine, "before_cursor_execute", capture)
    try:
        with TestClient(app_for(engine, {"id": 1})) as client:
            first = get(client)
            second = get(client, "/organizations/2/survey/participation")
            assert first.status_code == second.status_code == 200
            assert first.json()["summary"]["respondents"] == second.json()["summary"]["respondents"] == 6
            assert get(client, port_id=5).status_code == 403
            assert get(client, "/organizations/1/survey/experience/export").status_code == 200
        assert not any("from welfare_feedback" in sql or "welfare_publication_members" in sql
            or "welfare_publication_sources" in sql for sql in statements)
    finally:
        event.remove(engine, "before_cursor_execute", capture)


def test_scope_revocation_waits_for_authorized_response_then_blocks_next_request(publication_postgres, monkeypatch):
    engine = publication_postgres
    prepare(engine)
    reading, release, revoking = Event(), Event(), Event()
    original = service._projection
    def pause(*args):
        if not reading.is_set():
            reading.set()
            assert release.wait(5)
        return original(*args)
    monkeypatch.setattr(service, "_projection", pause)
    def revoke():
        with Session(engine) as db:
            revoking.set()
            row = db.query(WelfareOrganization).filter_by(id=1).with_for_update().one()
            row.status = "SUSPENDED"
            db.commit()
    with TestClient(app_for(engine, {"id": 1})) as client:
        with ThreadPoolExecutor(max_workers=2) as workers:
            response = workers.submit(get, client)
            assert reading.wait(5)
            mutation = workers.submit(revoke)
            assert revoking.wait(5)
            with pytest.raises(TimeoutError):
                mutation.result(timeout=.2)
            release.set()
            assert response.result(timeout=5).status_code == 200
            mutation.result(timeout=5)
        assert get(client).status_code == 404
