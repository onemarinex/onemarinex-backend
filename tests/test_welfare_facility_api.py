from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.v1 import routes_welfare_facilities as routes
from app.api.v1.routes_auth import get_current_user
from app.db.models.port import Port
from app.db.models.user import User
from app.db.models.welfare_facility import (WelfareFacility, WelfareFacilityAudit, WelfareFacilityEvidence,
    WelfareFacilityOperator, WelfareFacilityPortLink, WelfareFacilityService)
from app.db.session import get_db


@pytest.fixture
def api():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    for model in (User, Port, WelfareFacilityOperator, WelfareFacility, WelfareFacilityPortLink,
                  WelfareFacilityService, WelfareFacilityEvidence, WelfareFacilityAudit):
        model.__table__.create(engine)
    with Session(engine) as db:
        db.add_all([User(id=1, email="admin@example.invalid", hashed_password="test"),
                    Port(id=1, name="Example", code="example", canonical_key="example")])
        db.commit()
        app = FastAPI()
        app.include_router(routes.router, prefix="/facilities")
        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1, role="superadmin")
        with TestClient(app) as client:
            yield client, app, db
    engine.dispose()


def test_draft_evidence_verification_publication_and_edit_invalidation(api):
    client, _, _ = api
    body = {"canonical_name": "Welfare centre", "facility_type": "CENTRE", "port_links": [{"port_id": 1, "terminal": "A"}]}
    created = client.post("/facilities", json=body)
    assert created.status_code == 201
    facility_id = created.json()["id"]
    assert created.json()["publication_state"] == "DRAFT"
    assert created.json()["verification_state"] == "UNVERIFIED"
    assert client.post(f"/facilities/{facility_id}/publish", json={"confirm_publish": True}).status_code == 422
    assert client.post(f"/facilities/{facility_id}/evidence", json={"kind": "DOCUMENT", "storage_reference": "http://example.org/document", "source_reference": "https://example.org/source"}).status_code == 422
    evidence = client.post(f"/facilities/{facility_id}/evidence", json={"kind": "DOCUMENT", "storage_reference": "https://example.org/document", "source_reference": "https://example.org/source"})
    assert evidence.status_code == 201
    assert evidence.json()["visibility"] == "PRIVATE"
    assert client.get(f"/facilities/{facility_id}/evidence").json()[0]["review_status"] == "UNREVIEWED"
    other_id = client.post("/facilities", json={**body, "canonical_name": "Other centre"}).json()["id"]
    assert client.post(f"/facilities/{other_id}/verify", json={"evidence_id": evidence.json()["id"], "confirm_reviewed": True}).status_code == 422
    assert client.post(f"/facilities/{facility_id}/verify", json={"evidence_id": evidence.json()["id"], "confirm_reviewed": False}).status_code == 422
    verified = client.post(f"/facilities/{facility_id}/verify", json={"evidence_id": evidence.json()["id"], "confirm_reviewed": True})
    assert verified.json()["verification_state"] == "HEYPORTS_VERIFIED"
    assert client.post(f"/facilities/{facility_id}/publish", json={"confirm_publish": True}).json()["publication_state"] == "PUBLISHED"
    assert client.put(f"/facilities/{facility_id}", json=body).status_code == 409
    assert client.post(f"/facilities/{facility_id}/withdraw", json={"confirm_withdraw": True, "reason": "Correct address"}).status_code == 200
    edited = client.put(f"/facilities/{facility_id}", json={**body, "address": "Updated"})
    assert edited.json()["verification_state"] == "UNVERIFIED"
    assert client.post(f"/facilities/{facility_id}/publish", json={"confirm_publish": True}).status_code == 422
    actions = [event["action"] for event in client.get(f"/facilities/{facility_id}/audit").json()]
    assert actions == ["CREATE_DRAFT", "ADD_EVIDENCE", "VERIFY_INFORMATION", "PUBLISH", "WITHDRAW", "UPDATE_DRAFT"]
    assert client.get(f"/facilities/{facility_id}/audit").json()[4]["reason"] == "Correct address"


def test_permissions_and_input_validation(api):
    client, app, db = api
    body = {"canonical_name": "Welfare centre", "facility_type": "CENTRE", "port_links": [{"port_id": 1}]}
    assert client.post("/facilities", json={**body, "latitude": 10}).status_code == 422
    assert client.post("/facilities", json={**body, "port_links": [{"port_id": 999}]}).status_code == 422
    db.rollback()
    assert client.post("/facilities", json={**body, "port_links": [{"port_id": 1, "terminal": "A"}, {"port_id": 1, "terminal": "a"}]}).status_code == 422
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1, role="crew")
    assert client.post("/facilities", json=body).status_code == 403
    assert client.get("/facilities").status_code == 403


def test_service_change_invalidates_verification_and_stays_with_facility(api):
    client, _, _ = api
    body = {"canonical_name": "Welfare centre", "facility_type": "CENTRE", "port_links": [{"port_id": 1}]}
    facility = client.post("/facilities", json=body).json()["id"]
    other = client.post("/facilities", json={**body, "canonical_name": "Other"}).json()["id"]
    evidence = client.post(f"/facilities/{facility}/evidence", json={"kind": "DOCUMENT", "storage_reference": "https://example.org/document", "source_reference": "https://example.org/source"}).json()["id"]
    client.post(f"/facilities/{facility}/verify", json={"evidence_id": evidence, "confirm_reviewed": True})
    assert client.post(f"/facilities/{facility}/services", json={"service_type": "WIFI", "display_name": "Wi-Fi", "capacity": 5}).status_code == 422
    added = client.post(f"/facilities/{facility}/services", json={"service_type": "WIFI", "display_name": "Wi-Fi"})
    assert added.status_code == 201
    assert client.get(f"/facilities/{facility}").json()["verification_state"] == "UNVERIFIED"
    assert len(client.get(f"/facilities/{facility}/services").json()) == 1
    assert client.put(f"/facilities/{other}/services/{added.json()['id']}", json={"service_type": "WIFI", "display_name": "Other"}).status_code == 404
    assert client.get(f"/facilities/{other}/services").json() == []


def test_service_hours_are_validated_and_kept_with_local_exceptions(api):
    client, _, _ = api
    facility = client.post('/facilities', json={'canonical_name': 'Centre', 'facility_type': 'CENTRE', 'port_links': [{'port_id': 1}]}).json()['id']
    path = f'/facilities/{facility}/services'
    body = {'service_type': 'LOUNGE', 'display_name': 'Lounge',
            'hours': {'timezone': 'Asia/Kolkata', 'weekly': {'mon': [{'opens': '22:00', 'closes': '02:00'}]}},
            'exceptions': [{'date': '2026-12-25', 'intervals': []}]}
    created = client.post(path, json=body)
    assert created.status_code == 201
    assert created.json()['hours'] == body['hours']
    assert created.json()['exceptions'] == body['exceptions']
    assert client.get(path).json()[0]['hours'] == body['hours']
    evidence = client.post(f'/facilities/{facility}/evidence', json={'kind': 'DOCUMENT', 'storage_reference': 'https://example.org/document', 'source_reference': 'https://example.org/source'}).json()['id']
    client.post(f'/facilities/{facility}/verify', json={'evidence_id': evidence, 'confirm_reviewed': True})
    updated = client.put(f"{path}/{created.json()['id']}", json={**body, 'hours': {**body['hours'], 'weekly': {'fri': [{'opens': '08:00', 'closes': '12:00'}]}}})
    assert updated.status_code == 200
    assert updated.json()['hours']['weekly'] == {'fri': [{'opens': '08:00', 'closes': '12:00'}]}
    assert client.get(f'/facilities/{facility}').json()['verification_state'] == 'UNVERIFIED'
    assert client.post(path, json={**body, 'hours': {**body['hours'], 'timezone': 'Not/AZone'}}).status_code == 422
    assert client.post(path, json={**body, 'hours': {**body['hours'], 'weekly': {'mon': [{'opens': '26:00', 'closes': '02:00'}]}}}).status_code == 422
    overlap = {'mon': [{'opens': '22:00', 'closes': '02:00'}], 'tue': [{'opens': '01:00', 'closes': '03:00'}]}
    assert client.post(path, json={**body, 'hours': {**body['hours'], 'weekly': overlap}}).status_code == 422
    assert client.post(path, json={**body, 'exceptions': body['exceptions'] * 2}).status_code == 422
    conflicting = [{'date': '2026-12-25', 'intervals': [{'opens': '22:00', 'closes': '02:00'}]}, {'date': '2026-12-26', 'intervals': [{'opens': '01:00', 'closes': '04:00'}]}]
    assert client.post(path, json={**body, 'exceptions': conflicting}).status_code == 422
    assert client.post(path, json={**body, 'hours': None}).status_code == 422


def test_facility_register_filters_and_pagination(api):
    client, _, db = api
    db.add(Port(id=2, name='Second', code='second', canonical_key='second'))
    db.commit()
    first = {'canonical_name': 'Seafarers 100% Centre', 'facility_type': 'CENTRE',
             'operational_state': 'OPERATIONAL', 'port_links': [{'port_id': 1, 'terminal': 'North'}, {'port_id': 2, 'terminal': 'South'}]}
    second = {'canonical_name': 'Harbour House', 'facility_type': 'HOUSE',
              'port_links': [{'port_id': 1, 'terminal': 'South'}]}
    first_id = client.post('/facilities', json=first).json()['id']
    second_id = client.post('/facilities', json=second).json()['id']
    ids = lambda params: [row['id'] for row in client.get('/facilities', params=params).json()]
    assert ids({'search': '100%'}) == [first_id]
    assert ids({'search': '%'}) == [first_id]
    assert ids({'search': str(second_id)}) == [second_id]
    assert ids({'port_id': 1, 'terminal': 'South'}) == [second_id]
    assert ids({'port_id': 2, 'terminal': 'South', 'facility_type': 'CENTRE'}) == [first_id]
    assert ids({'operational': 'OPERATIONAL', 'publication': 'DRAFT', 'verification': 'UNVERIFIED'}) == [first_id]
    assert ids({'offset': 1, 'limit': 1}) == [second_id]
    assert client.get('/facilities', params={'updated_since': '2026-01-01T00:00:00'}).status_code == 422
    assert client.get('/facilities', params={'search': '  '}).status_code == 422
    assert client.get('/facilities', params={'publication': 'UNAPPROVED'}).status_code == 422


def test_facility_aliases_are_retained_and_duplicates_rejected(api):
    client, _, _ = api
    body = {'canonical_name': 'Harbour Centre', 'aliases': ['Sailors Centre', 'Harbour House'],
            'facility_type': 'CENTRE', 'port_links': [{'port_id': 1}]}
    result = client.post('/facilities', json=body)
    assert result.status_code == 201
    assert result.json()['aliases'] == body['aliases']
    assert client.get(f"/facilities/{result.json()['id']}").json()['aliases'] == body['aliases']
    assert client.post('/facilities', json={**body, 'aliases': ['harbour centre']}).status_code == 422
    assert client.post('/facilities', json={**body, 'aliases': ['Name', 'name']}).status_code == 422
