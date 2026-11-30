"""Organization facility views expose only authorized, published registry data."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.v1 import routes_welfare_facility_view as routes
from app.api.v1.routes_auth import get_current_user
from app.db.models.port_rule import PortRule
from app.db.models.port import Port
from app.db.models.port_geography import PortGeography
from app.db.models.user import User
from app.db.models.welfare_facility import (WelfareFacility, WelfareFacilityEvidence, WelfareFacilityOperator,
    WelfareFacilityPortLink, WelfareFacilityService)
from app.db.models.welfare_organization import WelfareMembership, WelfareOrganization, WelfareScope, WelfareScopePort
from app.db.session import get_db


@pytest.fixture
def api():
    engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
    for model in (User, Port, PortGeography, PortRule, WelfareOrganization, WelfareMembership, WelfareScope, WelfareScopePort,
                  WelfareFacilityOperator, WelfareFacility, WelfareFacilityPortLink, WelfareFacilityService, WelfareFacilityEvidence):
        model.__table__.create(engine)
    with Session(engine) as db:
        now = datetime.now(timezone.utc)
        db.add_all([User(id=1, email='member@example.invalid', hashed_password='test'),
                    User(id=2, email='other@example.invalid', hashed_password='test'),
                    Port(id=1, name='First', code='first', canonical_key='first'),
                    Port(id=2, name='Second', code='second', canonical_key='second'),
                    WelfareOrganization(id=1, legal_name='First', normalized_name='FIRST', status='ACTIVE', verified_at=now, verified_by_user_id=1),
                    WelfareOrganization(id=2, legal_name='Second', normalized_name='SECOND', status='ACTIVE', verified_at=now, verified_by_user_id=1)])
        db.flush()
        db.add_all([PortGeography(port_id=port, country_code='IN', evidence_reference='reviewed', updated_by_user_id=1) for port in (1, 2)])
        db.add_all([WelfareMembership(organization_id=1, user_id=1, role='VIEWER', enabled=True),
                    WelfareMembership(organization_id=2, user_id=2, role='ADMIN', enabled=True),
                    WelfareScope(organization_id=1, countries=['IN'], modules=['facilities'], data_categories=['facility_registry'], aggregate_levels=['facility'], effective_from=now - timedelta(days=1)),
                    WelfareScope(organization_id=2, countries=['IN'], modules=['facilities'], data_categories=['facility_registry'], aggregate_levels=['facility'], effective_from=now - timedelta(days=1))])
        db.flush()
        db.add_all([WelfareScopePort(organization_id=1, port_id=1), WelfareScopePort(organization_id=2, port_id=2),
                    WelfareFacility(id=1, canonical_name='Published', facility_type='CENTRE', publication_state='PUBLISHED', verification_state='HEYPORTS_VERIFIED', verified_at=now, verified_by_user_id=1, source_reference='https://example.invalid/private', created_by_user_id=1, updated_by_user_id=1),
                    WelfareFacility(id=2, canonical_name='Draft', facility_type='CENTRE', publication_state='DRAFT', created_by_user_id=1, updated_by_user_id=1),
                    WelfareFacility(id=3, canonical_name='Other port', facility_type='CENTRE', publication_state='PUBLISHED', verification_state='HEYPORTS_VERIFIED', verified_at=now, verified_by_user_id=1, source_reference='https://example.invalid/other', created_by_user_id=1, updated_by_user_id=1),
                    WelfareFacility(id=4, canonical_name='Unverified', facility_type='CENTRE', publication_state='PUBLISHED', created_by_user_id=1, updated_by_user_id=1)])
        db.flush()
        db.add_all([WelfareFacilityPortLink(facility_id=1, port_id=1), WelfareFacilityPortLink(facility_id=2, port_id=1),
                    WelfareFacilityPortLink(facility_id=3, port_id=2), WelfareFacilityPortLink(facility_id=4, port_id=1),
                    WelfareFacilityService(facility_id=1, service_type='LOUNGE', display_name='Lounge', hours={'timezone': 'Asia/Kolkata', 'weekly': {'mon': [{'opens': '09:00', 'closes': '17:00'}]}}, tariff='Unevidenced amount'),
                    WelfareFacilityEvidence(facility_id=1, kind='DOCUMENT', storage_reference='https://example.invalid/secret', source_reference='https://example.invalid/source', uploaded_by_user_id=1)])
        db.commit()
        app = FastAPI()
        app.include_router(routes.router, prefix='/organizations/{organization_id}/facilities')
        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1)
        with TestClient(app) as client:
            yield client, db
    engine.dispose()


def test_read_only_view_obeys_organization_and_port_scope(api):
    client, db = api
    base = '/organizations/1/facilities'
    result = client.get(base, params={'port_id': 1})
    assert result.status_code == 200
    assert result.headers['cache-control'] == 'private, no-store'
    detail = client.get(f'{base}/1', params={'port_id': 1})
    assert detail.status_code == 200 and detail.headers['cache-control'] == 'private, no-store'
    assert [row['name'] for row in result.json()] == ['Published']
    assert 'example.invalid' not in result.text
    assert result.json()[0]['services'][0]['hours']['timezone'] == 'Asia/Kolkata'
    assert 'tariff' not in result.json()[0]['services'][0]
    missing = client.get(f'{base}/2', params={'port_id': 1})
    assert missing.status_code == 404 and missing.headers['cache-control'] == 'private, no-store'
    assert client.get(f'{base}/3', params={'port_id': 1}).status_code == 404
    assert client.get(f'{base}/4', params={'port_id': 1}).status_code == 404
    denied = client.get(base, params={'port_id': 2})
    assert denied.status_code == 403 and denied.headers['cache-control'] == 'private, no-store'
    assert client.get('/organizations/2/facilities', params={'port_id': 2}).status_code == 403
    member = db.query(WelfareMembership).filter_by(organization_id=1, user_id=1).one()
    member.enabled = False
    db.commit()
    assert client.get(base, params={'port_id': 1}).status_code == 403
    member.enabled = True
    scope = db.get(WelfareScope, 1)
    scope.modules = []
    db.commit()
    assert client.get(base, params={'port_id': 1}).status_code == 403
    scope.modules = ['facilities']
    db.get(WelfareOrganization, 1).status = 'SUSPENDED'
    db.commit()
    assert client.get(base, params={'port_id': 1}).status_code == 403


def test_access_instructions_include_only_the_selected_authorized_port(api):
    client, db = api
    link = db.query(WelfareFacilityPortLink).filter_by(facility_id=1, port_id=1).one()
    link.terminal = 'West terminal'
    link.access_notes = 'Shore pass required'
    link.entrance_location = 'Gate 2 reception'
    db.add(WelfareFacilityPortLink(facility_id=1, port_id=2, terminal='Restricted terminal',
                                  access_notes='Other port instructions'))
    db.commit()
    for path in ('/organizations/1/facilities', '/organizations/1/facilities/1'):
        result = client.get(path, params={'port_id': 1})
        assert result.status_code == 200
        facility = result.json()[0] if isinstance(result.json(), list) else result.json()
        assert facility['port_links'] == [{'port_id': 1, 'terminal': 'West terminal',
                                          'access_notes': 'Shore pass required',
                                          'entrance_location': 'Gate 2 reception'}]
        assert 'Restricted terminal' not in result.text
        assert 'Other port instructions' not in result.text
