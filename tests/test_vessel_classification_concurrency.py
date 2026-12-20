"""VC-91. Real PostgreSQL concurrent Super Admin correction and cab submission."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from threading import Event
from types import SimpleNamespace
from uuid import uuid4
import os

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session
from app.db.base import Base
from app.db.models.cab_booking import CabBooking
from app.db.models.vessel_call import VesselCall
from app.api.v1 import routes_superadmin as admin
from app.api.v1 import routes_crew as api
from test_call_cab_quotes import env, fixture, request as quote  # noqa: F401


@pytest.fixture
def local_engine(monkeypatch):
    url = os.environ.get("WELFARE_INVITATION_POSTGRES_URL")
    if not url:
        pytest.skip("Local PostgreSQL fixture required")
    addr = make_url(url)
    assert (addr.host, addr.port, addr.database, addr.username) == (
        "127.0.0.1", 55957, "company_ops_fixture", "fixture")
    schema = "test_vc91_" + uuid4().hex
    control = create_engine(url)
    with control.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema} -clock_timeout=5000"})
    try:
        Base.metadata.create_all(engine)
        monkeypatch.setattr(fixture, "engine", engine)
        yield engine
    finally:
        engine.dispose()
        with control.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        control.dispose()


def test_vc91_serialized_classification_correction(local_engine, request):
    e = request.getfixturevalue("env")
    e.call.vessel_classification = "COASTAL"
    call_id = e.call.id
    e.db.commit()
    e.case.trans.commit()
    e.case.trans = e.case.connection.begin()
    body = quote(e, "coordinated_transfer")
    waiting = Event()
    change = admin.ClassificationChange(call_ids=[call_id], expected_classification="COASTAL",
                                        vessel_classification="FOREIGN_GOING", reason="New classification")

    def correct():
        with Session(local_engine) as db:
            @event.listens_for(db.connection(), "before_cursor_execute")
            def observe(conn, cursor, statement, params, context, many):
                if "FROM vessels" in statement and "FOR UPDATE" in statement:
                    waiting.set()
            return admin.classify_calls(change, db, SimpleNamespace(role="superadmin", id=999))

    fare = api._resolve_server_side_fare.side_effect
    with ThreadPoolExecutor(max_workers=1) as pool:
        def race(*args, **kwargs):
            nonlocal pending
            pending = pool.submit(correct)
            assert waiting.wait(3)
            with pytest.raises(TimeoutError):
                pending.result(timeout=0.2)
            return fare(*args, **kwargs)
        pending = None
        api._resolve_server_side_fare.side_effect = race
        result = api.book_cab(body, db=e.db, current_user=e.user)
        e.case.trans.commit()
        e.case.trans = e.case.connection.begin()
        assert pending.result(timeout=5)["results"][0]["saved"]
    with Session(local_engine) as db:
        saved = db.query(CabBooking).filter_by(booking_id=result.booking_id).one()
        assert saved.quote_snapshot["vessel_classification"] == "COASTAL"
        assert saved.estimated_price == 2000
        assert db.get(VesselCall, call_id).vessel_classification == "FOREIGN_GOING"
