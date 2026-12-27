"""Institutional visits are gated, explicit, crew-owned and idempotent."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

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


@pytest.fixture
def api(monkeypatch):
    engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
    for model in (User, CrewProfile, Port, PortGeography, PortRule, VesselCall, CrewAssignment, WelfareFacilityOperator, WelfareFacility,
                  WelfareFacilityPortLink, WelfareFacilityAudit, WelfareFacilityQr, WelfareVisit, WelfareVisitReview, WelfareVisitThrottle):
        model.__table__.create(engine)
    with Session(engine) as db:
        now = datetime.now(timezone.utc)
        db.add_all([User(id=1, email='admin@example.invalid', hashed_password='test', role='superadmin'),
                    User(id=2, email='crew@example.invalid', hashed_password='test', role='crew'),
                    User(id=3, email='other@example.invalid', hashed_password='test', role='crew'),
                    Port(id=1, name='Example', code='example', canonical_key='example'),
                    WelfareFacility(id=1, canonical_name='Centre', facility_type='CENTRE', publication_state='PUBLISHED',
                        verification_state='HEYPORTS_VERIFIED', verified_by_user_id=1, verified_at=now,
                        source_reference='https://example.invalid/evidence', created_by_user_id=1, updated_by_user_id=1)])
        db.flush()
        db.add_all([CrewProfile(id=1, user_id=2, full_name='Crew', rank='Crew', nationality='IN'),
                    CrewProfile(id=2, user_id=3, full_name='Other', rank='Crew', nationality='IN'),
                    WelfareFacilityPortLink(facility_id=1, port_id=1)])
        db.commit()
        app = FastAPI()
        app.include_router(routes.admin_router, prefix='/admin/facilities')
        app.include_router(routes.settings_router, prefix='/admin/facilities')
        app.include_router(routes.crew_router, prefix='/crew/visits')
        app.dependency_overrides[get_db] = lambda: db
        actor = SimpleNamespace(id=1, role='superadmin')
        app.dependency_overrides[get_current_user] = lambda: actor
        monkeypatch.setattr(settings, 'WELFARE_VISITS_ENABLED', False)
        monkeypatch.setattr(routes, 'welfare_qr_enabled', lambda db, port_id: True)
        with TestClient(app) as client:
            yield client, db, actor, monkeypatch
    engine.dispose()


@pytest.mark.parametrize("source", ["MANIFEST", "SIGN_ON"])
def test_linked_manifest_confirms_membership_only_until_departure(api, source):
    _, db, _, _ = api
    db.add(VesselCall(id=1, vessel_name="Ship", port_id=1))
    assignment = CrewAssignment(id=1, vessel_call_id=1, crew_profile_id=1,
                                crew_name="Crew", source=source, vessel_crew_id=10)
    db.add(assignment)
    db.flush()
    assert routes._confirmed_call(db, 1, 1, 1) == 1
    assignment.signed_off_at = assignment.ended_at = datetime.now(timezone.utc)
    db.flush()
    with pytest.raises(HTTPException) as denied:
        routes._confirmed_call(db, 1, 1, 1)
    assert denied.value.status_code == 422


def test_release_gate_is_disabled_by_default(api):
    client, _, _, _ = api
    assert client.post('/admin/facilities/1/qr').status_code == 404
    assert client.get('/crew/visits').status_code == 404


def test_qr_blocker_says_what_to_fix_and_the_port_switch_stops_scans(api):
    client, db, actor, monkeypatch = api
    facility = db.get(WelfareFacility, 1)
    assert 'server' in routes.qr_blocker(db, facility)
    monkeypatch.setattr(settings, 'WELFARE_VISITS_ENABLED', True)
    token = client.post('/admin/facilities/1/qr').json()['token']
    monkeypatch.setattr(routes, 'welfare_qr_enabled', lambda db, port_id: False)
    refused = client.post('/admin/facilities/1/qr', json={'confirm_rotation': True})
    assert refused.status_code == 409 and 'Welfare Settings' in refused.json()['detail']
    actor.id, actor.role = 2, 'crew'
    assert client.post('/crew/visits/resolve', json={'token': token}).status_code == 404
    facility.verification_state = 'UNVERIFIED'
    assert 'verified' in routes.qr_blocker(db, facility)
    facility.publication_state = 'DRAFT'
    assert routes.qr_blocker(db, facility) == 'Publish this facility first.'


def test_explicit_visit_retry_checkout_review_and_ownership(api):
    client, db, actor, monkeypatch = api
    monkeypatch.setattr(settings, 'WELFARE_VISITS_ENABLED', True)
    token = client.post('/admin/facilities/1/qr').json()['token']
    assert db.query(WelfareFacilityQr).one().token_hash != token
    assert client.post('/crew/visits/resolve', json={'token': token}).status_code == 403
    actor.id, actor.role = 2, 'crew'
    assert client.post('/admin/facilities/1/qr').status_code == 403
    resolved = client.post('/crew/visits/resolve', json={'token': token})
    assert resolved.status_code == 200 and resolved.headers['cache-control'] == 'private, no-store'
    assert 'not independently verified' in resolved.json()['notice']
    assert db.query(WelfareVisit).count() == 0
    key = str(uuid4())
    assert client.post('/crew/visits/check-in', json={'token': token, 'request_key': key, 'confirm': False}).status_code == 422
    assert client.post('/crew/visits/check-in', json={'token': token, 'request_key': key, 'confirm': 1}).status_code == 422
    body = {'token': token, 'request_key': key, 'confirm': True}
    opened = client.post('/crew/visits/check-in', json=body)
    assert opened.status_code == 200 and opened.json()['status'] == 'OPEN'
    visit_id = opened.json()['id']
    assert opened.json()['vessel_call_id'] is None
    assert client.post('/crew/visits/check-in', json=body).json()['id'] == visit_id
    assert db.query(WelfareVisit).count() == 1
    again = client.post('/crew/visits/check-in', json={**body, 'request_key': str(uuid4())}).json()
    assert (again['id'], again['already_recorded'], db.query(WelfareVisit).count()) == (visit_id, True, 1)
    assert client.put(f'/crew/visits/{visit_id}/review', json={'rating': 4}).status_code == 409
    seen = lambda: client.post('/crew/visits/resolve', json={'token': token}).json()['open_visit']
    assert resolved.json()['open_visit'] is None
    db.get(WelfareVisit, visit_id).checkin_at = datetime.now(timezone.utc) - timedelta(minutes=80)
    db.commit()
    assert (seen()['id'], seen()['status']) == (visit_id, 'OPEN')  # a scan offers check-out; it never checks out by itself
    actor.id = 3
    assert client.post(f'/crew/visits/{visit_id}/check-out').status_code == 404
    assert client.put(f'/crew/visits/{visit_id}/review', json={'rating': 5}).status_code == 404
    assert client.get('/crew/visits').json() == []
    actor.id = 2
    assert client.post(f'/crew/visits/{visit_id}/check-out').json()['status'] == 'COMPLETED'
    assert client.post(f'/crew/visits/{visit_id}/check-out').json()['id'] == visit_id
    assert client.get('/crew/visits').json()[0]['review'] is None
    assert client.put(f'/crew/visits/{visit_id}/review', json={'rating': 0}).status_code == 422
    assert client.put(f'/crew/visits/{visit_id}/review', json={'rating': 4, 'comment': 'Good'}).json()['review']['rating'] == 4
    assert client.put(f'/crew/visits/{visit_id}/review', json={'rating': 3}).json()['review']['rating'] == 3
    assert db.query(WelfareVisitReview).count() == 1
    assert client.post('/crew/visits/check-in', json=body).json()['id'] == visit_id
    assert client.post('/crew/visits/check-in', json={**body, 'request_key': str(uuid4())}).status_code == 200


def test_qr_rotation_and_unpublication_prevent_new_visits(api):
    client, db, actor, monkeypatch = api
    monkeypatch.setattr(settings, 'WELFARE_VISITS_ENABLED', True)
    first = client.post('/admin/facilities/1/qr').json()['token']
    assert client.post('/admin/facilities/1/qr').status_code == 409
    assert client.post('/admin/facilities/1/qr', json={'confirm_rotation': 1}).status_code == 422
    second = client.post('/admin/facilities/1/qr', json={'confirm_rotation': True}).json()['token']
    actor.id, actor.role = 2, 'crew'
    assert client.post('/crew/visits/resolve', json={'token': first}).status_code == 404
    assert client.post('/crew/visits/resolve', json={'token': second}).status_code == 200
    facility = db.get(WelfareFacility, 1)
    facility.publication_state = 'DRAFT'
    db.commit()
    assert client.post('/crew/visits/check-in', json={'token': second, 'request_key': str(uuid4()), 'confirm': True}).status_code == 404


def test_only_confirmed_current_own_assignment_at_linked_port_can_be_attached(api):
    client, db, actor, monkeypatch = api
    monkeypatch.setattr(settings, 'WELFARE_VISITS_ENABLED', True)
    token = client.post('/admin/facilities/1/qr').json()['token']
    now = datetime.now(timezone.utc)
    db.add_all([Port(id=2, name='Other', code='other', canonical_key='other'),
                VesselCall(id=1, vessel_name='Ship', port_id=1), VesselCall(id=2, vessel_name='Other ship', port_id=2), VesselCall(id=3, vessel_name='Unsigned ship', port_id=1)])
    db.flush()
    db.add_all([CrewAssignment(id=1, vessel_call_id=1, crew_profile_id=1, crew_name='Crew', signed_on_at=now),
                CrewAssignment(id=2, vessel_call_id=3, crew_profile_id=1, crew_name='Crew'),
                CrewAssignment(id=3, vessel_call_id=1, crew_profile_id=2, crew_name='Other', signed_on_at=now),
                CrewAssignment(id=4, vessel_call_id=2, crew_profile_id=1, crew_name='Crew', signed_on_at=now)])
    db.commit()
    actor.id, actor.role = 2, 'crew'
    key = str(uuid4())
    body = {'token': token, 'request_key': key, 'confirm': True}
    for assignment_id in (2, 3, 4, 999):
        assert client.post('/crew/visits/check-in', json={**body, 'assignment_id': assignment_id}).status_code == 422
    created = client.post('/crew/visits/check-in', json={**body, 'assignment_id': 1})
    assert created.status_code == 200 and created.json()['vessel_call_id'] == 1
    assert client.post('/crew/visits/check-in', json={**body, 'assignment_id': 4}).status_code == 409
    for retry in ({**body, 'assignment_id': 1}, body):
        assert client.post('/crew/visits/check-in', json=retry).json()['id'] == created.json()['id']


def test_the_qr_page_names_no_ship_so_the_only_possible_call_is_recorded(api):
    client, db, actor, monkeypatch = api
    monkeypatch.setattr(settings, 'WELFARE_VISITS_ENABLED', True)
    token = client.post('/admin/facilities/1/qr').json()['token']
    actor.id, actor.role = 2, 'crew'

    def scan(key=None):
        visit = client.post('/crew/visits/check-in', json={'token': token, 'request_key': key or str(uuid4()), 'confirm': True})
        assert visit.status_code == 200
        return visit.json()

    def leave(visit):
        assert client.post(f"/crew/visits/{visit['id']}/check-out").status_code == 200

    visit = scan()
    assert visit['vessel_call_id'] is None  # no ship: attendance is still recorded
    leave(visit)
    now = datetime.now(timezone.utc)
    db.add_all([VesselCall(id=n, vessel_name='Ship', port_id=1) for n in (1, 2)])
    db.flush()
    db.add(CrewAssignment(id=1, vessel_call_id=1, crew_profile_id=1, crew_name='Crew', source='MANIFEST', signed_on_at=now))
    db.commit()
    key = str(uuid4())
    visit = scan(key)
    assert (visit['vessel_call_id'], db.get(WelfareVisit, visit['id']).assignment_id) == (1, 1)
    assert scan(key)['id'] == visit['id']  # a retry is the same visit, not a conflict
    leave(visit)
    db.add(CrewAssignment(id=2, vessel_call_id=2, crew_profile_id=1, crew_name='Crew', source='MANIFEST', signed_on_at=now))
    db.commit()
    assert scan()['vessel_call_id'] is None  # two possible ships: never guess


def test_rate_limit_is_durable_and_recovers_after_window(api):
    from datetime import timedelta
    client, db, actor, monkeypatch = api
    monkeypatch.setattr(settings, 'WELFARE_VISITS_ENABLED', True)
    token = client.post('/admin/facilities/1/qr').json()['token']
    actor.id, actor.role = 2, 'crew'
    db.add(WelfareVisitThrottle(crew_profile_id=1, window_start=datetime.now(timezone.utc), attempts=60))
    db.commit()
    limited = client.post('/crew/visits/resolve', json={'token': token})
    assert limited.status_code == 429 and limited.headers['retry-after'] == '60'
    throttle = db.get(WelfareVisitThrottle, 1)
    throttle.window_start = datetime.now(timezone.utc) - timedelta(minutes=2)
    db.commit()
    assert client.post('/crew/visits/resolve', json={'token': token}).status_code == 200
    assert db.get(WelfareVisitThrottle, 1).attempts == 1


def test_migration_is_idempotent_with_new_or_existing_tables(api):
    import importlib.util
    from pathlib import Path
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import inspect, text

    revision_path = Path(__file__).resolve().parents[1] / 'alembic/versions/o1d2e3f4a5b6_welfare_visit_foundation.py'
    spec = importlib.util.spec_from_file_location('welfare_visit_revision', revision_path)
    revision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(revision)
    engine = create_engine('sqlite://')
    with engine.begin() as connection:
        for name in ('users', 'crew_profiles', 'crew_assignments', 'vessel_calls', 'welfare_facilities'):
            connection.execute(text(f'CREATE TABLE {name} (id INTEGER PRIMARY KEY)'))
        revision.op = Operations(MigrationContext.configure(connection))
        revision.upgrade()
        revision.upgrade()
        tables = set(inspect(connection).get_table_names())
        assert {'welfare_facility_qr', 'welfare_facility_visits', 'welfare_facility_visit_reviews', 'welfare_facility_visit_throttle'} <= tables
    engine.dispose()
    db = api[1]
    with db.get_bind().begin() as connection:
        revision.op = Operations(MigrationContext.configure(connection))
        revision.upgrade()


def test_attendance_report_counts_port_local_days_visits_and_people(api):
    client, db, actor, monkeypatch = api
    url = '/admin/facilities/attendance/report?port_id=1&start=2026-12-26&end=2026-12-26'
    assert client.get(url).status_code == 409  # no reviewed time zone, no guessed day
    db.add(PortRule(port_name='Example', timezone='Asia/Kolkata'))
    at = lambda day, hour, minute=0: datetime(2026, 12, day, hour, minute, tzinfo=timezone.utc)
    visit = lambda crew, start, end: WelfareVisit(facility_id=1, crew_profile_id=crew, checkin_request_key=str(uuid4()),
        checkin_at=start, checkout_at=end, status='COMPLETED' if end else 'OPEN')
    # 25 Dec 18:30 UTC is midnight on the 26th in India; 26 Dec 18:30 UTC is already the 27th.
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return at(26, 12)
    monkeypatch.setattr(routes, 'datetime', Clock)
    counted = [visit(1, at(25, 18, 30), at(25, 19, 30)), visit(1, at(26, 5), at(26, 5, 30)), visit(2, at(26, 6), None),
               visit(3, at(25, 20), None), visit(1, at(26, 5, 40), at(26, 17, 40))]  # forgotten: past the limit, and closed at it. Both count as 12 hours.
    db.add_all([*counted, visit(2, at(25, 18, 29), at(25, 18, 40)), visit(1, at(26, 18, 30), at(26, 19))])
    db.flush()
    db.add(WelfareVisitReview(visit_id=counted[0].id, rating=4))
    db.commit()
    report = client.get(url).json()
    figures = {'visits': 5, 'crew': 3, 'still_open': 1, 'average_minutes': round((60 + 30 + 720 + 720) / 4), 'average_rating': 4.0}
    assert report == {'port_timezone': 'Asia/Kolkata', 'total': figures,
                      'facilities': [{'facility_id': 1, 'facility_name': 'Centre', **figures}]}
    assert client.get(url.replace('end=2026-12-26', 'end=2026-12-25')).status_code == 422
    actor.id, actor.role = 2, 'crew'
    assert client.get(url).status_code == 403


def test_a_visit_nobody_checked_out_of_closes_after_twelve_hours_and_the_next_scan_checks_in(api):
    client, db, actor, monkeypatch = api
    monkeypatch.setattr(settings, 'WELFARE_VISITS_ENABLED', True)
    token = client.post('/admin/facilities/1/qr').json()['token']
    actor.id, actor.role = 2, 'crew'
    enter = lambda: client.post('/crew/visits/check-in', json={'token': token, 'request_key': str(uuid4()), 'confirm': True}).json()
    seen = lambda: client.post('/crew/visits/resolve', json={'token': token}).json()['open_visit']
    first = enter()

    def began(ago):
        db.get(WelfareVisit, first['id']).checkin_at = datetime.now(timezone.utc) - ago
        db.commit()
    began(timedelta(hours=11, minutes=59))
    assert seen()['id'] == first['id']
    began(timedelta(hours=30))
    assert seen() is None  # so the page offers check-in
    closed = client.get('/crew/visits').json()[0]
    assert (closed['status'], closed['auto_closed']) == ('COMPLETED', True)
    row = db.get(WelfareVisit, first['id'])
    assert row.checkout_at - row.checkin_at == timedelta(hours=12) and row.stay_minutes(datetime.now(timezone.utc)) == 720
    second = enter()
    assert (second['status'], second['id'] != first['id'], second.get('already_recorded')) == ('OPEN', True, None)
    done = client.post(f"/crew/visits/{second['id']}/check-out").json()
    assert (done['status'], done['auto_closed']) == ('COMPLETED', False)
