"""Profile authorization, tenant-bound branding and atomic audit on isolated SQLite."""
import base64
import io
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.v1 import routes_welfare_profile as routes
from app.api.v1.routes_auth import get_current_user
from app.db.models.user import User
from app.db.models.welfare_organization import WelfareMembership, WelfareOrganization, WelfareScope
from app.db.models.welfare_profile import WelfareProfile, WelfareProfileAudit
from app.db.session import get_db


@pytest.fixture
def api():
    engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
    for model in (User, WelfareOrganization, WelfareMembership, WelfareScope, WelfareProfile, WelfareProfileAudit):
        model.__table__.create(engine)
    with Session(engine) as db:
        now = datetime.now(timezone.utc)
        db.add_all([User(id=n, email=f'user{n}@example.invalid', hashed_password='test') for n in range(1, 5)])
        db.add_all([WelfareOrganization(id=n, legal_name=f'Legal Organization {n}', normalized_name=f'LEGAL {n}', status='ACTIVE', verified_at=now, verified_by_user_id=1) for n in (1, 2)])
        db.flush()
        db.add_all([WelfareScope(organization_id=n, countries=['IN'], modules=[], data_categories=[], aggregate_levels=[], effective_from=now-timedelta(days=1)) for n in (1, 2)])
        db.add_all([WelfareMembership(organization_id=1, user_id=1, role='ADMIN', enabled=True),
                    WelfareMembership(organization_id=1, user_id=2, role='ANALYST', enabled=True),
                    WelfareMembership(organization_id=1, user_id=3, role='VIEWER', enabled=True),
                    WelfareMembership(organization_id=2, user_id=4, role='ADMIN', enabled=True)])
        db.commit()
        app = FastAPI()
        app.include_router(routes.router, prefix='/organizations/{organization_id}/profile')
        app.dependency_overrides[get_db] = lambda: db
        actor = SimpleNamespace(id=1)
        app.dependency_overrides[get_current_user] = lambda: actor
        with TestClient(app) as client:
            yield client, db, actor
    engine.dispose()


def image_content(color='red', format='PNG'):
    stream = io.BytesIO()
    Image.new('RGB', (16, 8), color).save(stream, format=format)
    return base64.b64encode(stream.getvalue()).decode()


def test_profile_fields_fallback_validation_and_current_members(api):
    client, db, actor = api
    base = '/organizations/1/profile'
    initial = client.get(base)
    assert initial.headers['cache-control'] == 'private, no-store'
    assert initial.json()['name'] == 'Legal Organization 1'
    assert initial.json()['logo'] is None
    changed = client.put(base, json={'display_name': '  Harbour Welfare  ', 'contact_email': 'contact@example.com', 'website': 'https://example.com'})
    assert changed.status_code == 200, changed.text
    assert changed.json()['name'] == 'Harbour Welfare'
    assert changed.json()['legal_name'] == 'Legal Organization 1'
    assert changed.json()['details']['website'] == 'https://example.com/'
    assert db.query(WelfareProfileAudit).count() == 1
    assert client.put(base, json=changed.json()['details']).status_code == 200
    assert db.query(WelfareProfileAudit).count() == 1
    for bad in ({'legal_name': 'Forged'}, {'status': 'ACTIVE'}, {'contact_email': 'bad'}, {'website': 'javascript:alert(1)'}, {'display_name': 'x'*256}):
        assert client.put(base, json=bad).status_code == 422
    assert client.put(base, json={'display_name': '   '}).json()['name'] == 'Legal Organization 1'
    for role_user in (2, 3):
        actor.id = role_user
        assert client.get(base).status_code == 200
        assert client.put(base, json={'display_name': 'Forbidden'}).status_code == 404
        assert client.put(base+'/logo', json={'content': image_content()}).status_code == 404
        assert client.delete(base+'/logo').status_code == 404
        assert client.get(base+'/activity').status_code == 404
    actor.id = 4
    assert client.get(base).status_code == 404
    assert client.put(base, json={'display_name': 'Other tenant'}).status_code == 404
    assert client.get('/organizations/2/profile').json()['name'] == 'Legal Organization 2'


def test_logo_normalization_replace_remove_and_metadata_only_audit(api):
    client, db, actor = api
    base = '/organizations/1/profile'
    content = image_content(format='JPEG')
    result = client.put(base+'/logo', json={'content': content})
    assert result.status_code == 200, result.text
    logo = result.json()['logo']
    assert logo.startswith('data:image/png;base64,')
    binary = base64.b64decode(logo.split(',')[1])
    with Image.open(io.BytesIO(binary)) as normalized:
        assert normalized.format == 'PNG' and normalized.mode == 'RGBA'
        assert normalized.size == (16, 8)
    audit = db.query(WelfareProfileAudit).one()
    assert audit.action == 'LOGO_UPDATED' and audit.current['has_logo'] is True
    assert set(audit.current) == {'has_logo', 'sha256'}
    assert content not in str(audit.current)
    assert client.put(base+'/logo', json={'content': content}).status_code == 200
    assert db.query(WelfareProfileAudit).count() == 1
    assert client.put(base+'/logo', json={'content': image_content('blue')}).status_code == 200
    assert db.query(WelfareProfileAudit).count() == 2
    actor.id = 4
    assert client.get('/organizations/2/profile').json()['logo'] is None
    assert client.put(base+'/logo', json={'content': content}).status_code == 404
    actor.id = 1
    removed = client.delete(base+'/logo')
    assert removed.status_code == 204 and removed.headers['cache-control'] == 'private, no-store'
    assert client.get(base).json()['logo'] is None
    assert db.query(WelfareProfileAudit).order_by(WelfareProfileAudit.id.desc()).first().action == 'LOGO_REMOVED'
    assert client.delete(base+'/logo').status_code == 204
    assert db.query(WelfareProfileAudit).count() == 3
    activity = client.get(base+'/activity?limit=1&offset=1').json()
    assert activity['total'] == 3 and len(activity['items']) == 1
    assert activity['items'][0]['action'] == 'LOGO_UPDATED'


def test_invalid_logo_never_mutates_profile_or_audit(api):
    client, db, _ = api
    for content in ('not-base64', '', base64.b64encode(b'<svg/>').decode(), image_content(format='GIF'), base64.b64encode(b'x'*2000001).decode()):
        response = client.put('/organizations/1/profile/logo', json={'content': content})
        assert response.status_code == 422
    assert db.get(WelfareProfile, 1) is None
    assert db.query(WelfareProfileAudit).count() == 0


@pytest.mark.parametrize('condition', ['disabled', 'suspended', 'expired', 'future', 'missing_member'])
def test_old_session_loses_all_profile_access(api, condition):
    client, db, actor = api
    now = datetime.now(timezone.utc)
    member = db.query(WelfareMembership).filter_by(organization_id=1, user_id=1).one()
    scope = db.get(WelfareScope, 1)
    if condition == 'disabled': member.enabled = False
    if condition == 'suspended': db.get(WelfareOrganization, 1).status = 'SUSPENDED'
    if condition == 'expired': scope.effective_until = now-timedelta(seconds=1)
    if condition == 'future': scope.effective_from = now+timedelta(days=1)
    if condition == 'missing_member': db.delete(member)
    db.commit()
    base = '/organizations/1/profile'
    for method, path, body in [('GET', base, None), ('PUT', base, {'display_name': 'No'}), ('PUT', base+'/logo', {'content': image_content()}), ('DELETE', base+'/logo', None), ('GET', base+'/activity', None)]:
        response = client.request(method, path, json=body)
        assert response.status_code == 404
        assert response.headers['cache-control'] == 'private, no-store'
    assert db.query(WelfareProfileAudit).count() == 0


def test_company_logo_helper_import_remains_compatible():
    from app.api.v1.routes_company_administration import clean_logo, LogoIn
    from app.services.branding_images import clean_logo as shared_clean, LogoIn as SharedLogo
    assert clean_logo is shared_clean and LogoIn is SharedLogo
    assert clean_logo(image_content()).startswith(b'\x89PNG')


def test_shared_logo_cleaner_strips_exif_metadata():
    from app.services.branding_images import clean_logo
    image = Image.new('RGB', (16, 8), 'red')
    exif = Image.Exif()
    exif[270] = 'private-original-description'
    stream = io.BytesIO()
    image.save(stream, format='JPEG', exif=exif)
    cleaned = clean_logo(base64.b64encode(stream.getvalue()).decode())
    with Image.open(io.BytesIO(cleaned)) as normalized:
        assert not normalized.getexif()
        assert 'exif' not in normalized.info
    assert b'private-original-description' not in cleaned


def test_profile_and_audit_roll_back_together(api, monkeypatch):
    from sqlalchemy.exc import IntegrityError
    client, db, _ = api
    def broken_audit(db, *args):
        db.add(WelfareProfileAudit(organization_id=1, actor_id=1, action=None, previous={}, current={}))
    monkeypatch.setattr(routes, 'audit', broken_audit)
    with pytest.raises(IntegrityError):
        client.put('/organizations/1/profile', json={'display_name': 'Must roll back'})
    db.rollback()
    assert db.get(WelfareProfile, 1) is None
    assert db.query(WelfareProfileAudit).count() == 0


def test_shared_logo_cleaner_strips_embedded_color_profile():
    from app.services.branding_images import clean_logo
    stream = io.BytesIO()
    Image.new('RGB', (16, 8), 'red').save(stream, format='PNG', icc_profile=b'original-profile-metadata')
    cleaned = clean_logo(base64.b64encode(stream.getvalue()).decode())
    with Image.open(io.BytesIO(cleaned)) as normalized:
        assert 'icc_profile' not in normalized.info
