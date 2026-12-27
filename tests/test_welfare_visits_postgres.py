"""Opt-in tests against a disposable PostgreSQL database; each run owns its schema."""
import importlib.util
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import Session
from sqlalchemy.engine import make_url

from app.api.v1 import routes_welfare_visits as routes
from app.api.v1.routes_auth import get_current_user
from app.core.config import settings
from app.db.models.crew_assignment import CrewAssignment
from app.db.models.crew_profile import CrewProfile
from app.db.models.port_rule import PortRule
from app.db.models.port_geography import PortGeography
from app.db.models.port import Port
from app.db.models.user import User
from app.db.models.vessel_call import VesselCall
from app.db.models.welfare_facility import WelfareFacility, WelfareFacilityAudit, WelfareFacilityOperator, WelfareFacilityPortLink
from app.db.models.welfare_visit import WelfareFacilityQr, WelfareVisit, WelfareVisitReview, WelfareVisitThrottle
from app.db.session import get_db

URL = os.getenv('WELFARE_TEST_POSTGRES_URL')
if URL:
    parsed = make_url(URL)
    if (parsed.get_backend_name(), parsed.host, parsed.port, parsed.database, parsed.username) not in {
        ('postgresql', '127.0.0.1', 58684, 'welfare_fixture', 'postgres'),
        ('postgresql', '127.0.0.1', 55957, 'company_ops_fixture', 'fixture'),
    }:
        raise RuntimeError('Welfare visit tests require the local welfare_fixture PostgreSQL database.')
pytestmark = pytest.mark.skipif(not URL, reason='Set WELFARE_TEST_POSTGRES_URL to a disposable PostgreSQL fixture')


@pytest.fixture
def pg(monkeypatch):
    schema = 'welfare_visit_test_' + uuid4().hex
    admin = create_engine(URL)
    engine = None
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    try:
        engine = create_engine(URL, connect_args={'options': f'-csearch_path={schema}'})
        with engine.begin() as conn:
            for name in ('vessels', 'agent_profiles', 'vessel_crew'):
                conn.execute(text(f'CREATE TABLE {name} (id INTEGER PRIMARY KEY)'))
            for model in (User, Port, PortGeography, PortRule, VesselCall, CrewProfile, CrewAssignment, WelfareFacilityOperator, WelfareFacility,
                          WelfareFacilityPortLink, WelfareFacilityAudit, WelfareFacilityQr, WelfareVisit, WelfareVisitReview, WelfareVisitThrottle):
                model.__table__.create(conn)
        now = datetime.now(timezone.utc)
        with Session(engine) as db:
            db.add_all([User(id=1, email='admin@example.invalid', hashed_password='test', role='superadmin'),
                        User(id=2, email='crew@example.invalid', hashed_password='test', role='crew'),
                        Port(id=1, name='Example', code='example', canonical_key='example'),
                        WelfareFacility(id=1, canonical_name='Centre', facility_type='CENTRE', publication_state='PUBLISHED',
                            verification_state='HEYPORTS_VERIFIED', verified_by_user_id=1, verified_at=now,
                            source_reference='https://example.invalid/evidence', created_by_user_id=1, updated_by_user_id=1)])
            db.flush()
            db.add_all([CrewProfile(id=1, user_id=2, full_name='Crew', rank='Crew', nationality='IN'),
                        WelfareFacilityPortLink(facility_id=1, port_id=1)])
            db.commit()
        app = FastAPI()
        app.include_router(routes.admin_router, prefix='/admin/facilities')
        app.include_router(routes.crew_router, prefix='/crew/visits')
        def db_session():
            with Session(engine, autoflush=False) as session:
                yield session
        def actor(request: Request):
            return SimpleNamespace(id=1, role='superadmin') if request.headers.get('x-fixture-role') == 'admin' else SimpleNamespace(id=2, role='crew')
        app.dependency_overrides[get_db] = db_session
        app.dependency_overrides[get_current_user] = actor
        monkeypatch.setattr(settings, 'WELFARE_VISITS_ENABLED', True)
        monkeypatch.setattr(routes, 'welfare_qr_enabled', lambda db, port_id: True)
        yield app, engine
    finally:
        if engine is not None:
            engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def test_postgres_concurrent_retries_and_single_open_visit(pg):
    app, engine = pg
    with TestClient(app) as client:
        token = client.post('/admin/facilities/1/qr', headers={'x-fixture-role': 'admin'}).json()['token']
    def race(keys):
        barrier = Barrier(2)
        def submit(key):
            with TestClient(app) as client:
                barrier.wait(timeout=10)
                response = client.post('/crew/visits/check-in', json={'token': token, 'request_key': str(key), 'confirm': True})
                return response.status_code, response.json()
        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(submit, keys))
    key = uuid4()
    same = race([key, key])
    assert [result[0] for result in same] == [200, 200]
    assert same[0][1]['id'] == same[1][1]['id']
    with TestClient(app) as client:
        assert client.post(f"/crew/visits/{same[0][1]['id']}/check-out").status_code == 200
    competing = race([uuid4(), uuid4()])
    assert [result[0] for result in competing] == [200, 200]  # a second scan at the same facility is the same visit
    assert competing[0][1]['id'] == competing[1][1]['id']
    with Session(engine) as db:
        assert db.query(WelfareVisit).filter_by(status='OPEN').count() == 1
        assert db.query(WelfareVisit).count() == 2


def test_postgres_migration_new_and_startup_created_tables(pg):
    _, engine = pg
    path = Path(__file__).resolve().parents[1] / 'alembic/versions/o1d2e3f4a5b6_welfare_visit_foundation.py'
    spec = importlib.util.spec_from_file_location('welfare_visit_pg_revision', path)
    revision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(revision)
    with engine.begin() as conn:
        revision.op = Operations(MigrationContext.configure(conn))
        expected = {'welfare_facility_qr', 'welfare_facility_visits', 'welfare_facility_visit_reviews', 'welfare_facility_visit_throttle'}
        revision.upgrade()
        assert expected <= set(inspect(conn).get_table_names())
        assert conn.execute(text('SELECT current_schema()')).scalar().startswith('welfare_visit_test_')
        for model in (WelfareVisitReview, WelfareVisitThrottle, WelfareVisit, WelfareFacilityQr):
            model.__table__.drop(conn)
        revision.upgrade()
        revision.upgrade()
        assert expected <= set(inspect(conn).get_table_names())
        indexes = {item['name'] for item in inspect(conn).get_indexes('welfare_facility_visits')}
        assert 'uq_welfare_visit_open_crew' in indexes
