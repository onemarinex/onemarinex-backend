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
    # Routine publication needs no evidence, but never claims verification.
    republished = client.post(f"/facilities/{facility_id}/publish", json={"confirm_publish": True})
    assert (republished.json()["publication_state"], republished.json()["verification_state"]) == ("PUBLISHED", "UNVERIFIED")
    unlinked = client.post("/facilities", json={**body, "port_links": []}).json()["id"]
    assert client.post(f"/facilities/{unlinked}/publish", json={"confirm_publish": True}).status_code == 422
    actions = [event["action"] for event in client.get(f"/facilities/{facility_id}/audit").json()]
    assert actions == ["CREATE_DRAFT", "ADD_EVIDENCE", "VERIFY_INFORMATION", "PUBLISH", "WITHDRAW", "UPDATE_DRAFT", "PUBLISH"]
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


def test_public_image_gallery_is_distinct_from_evidence_and_preserved_on_legacy_edit(api):
    client, _, _ = api
    image = "https://supplies.example/welfare.svg"
    second = "https://supplies.example/second.jpg"
    body = {"canonical_name": "Seafarers centre", "facility_type": "CENTRE"}
    created = client.post("/facilities", json={**body, "public_image_urls": [image, second, image]})
    assert created.status_code == 201
    assert created.json()["public_image_urls"] == [image, second]
    path = "/facilities/" + str(created.json()["id"])
    assert client.get(path + "/evidence").json() == []
    evidence = {"kind": "MEDIA", "storage_reference": image, "source_reference": "https://example.org/record"}
    assert client.post(path + "/evidence", json=evidence).status_code == 422
    private = "https://example.org/internal.jpg"
    assert client.post(path + "/evidence", json={**evidence, "storage_reference": private}).status_code == 201
    assert client.put(path, json={**body, "public_image_urls": [private]}).status_code == 422
    assert client.put(path, json=body).json()["public_image_urls"] == [image, second]
    result = client.put(path, json={**body, "public_image_urls": []})
    assert result.json()["public_image_urls"] == []
    assert client.get(path).json()["public_image_urls"] == []


@pytest.mark.parametrize("url", ["http://example.com/image.jpg", "https://127.0.0.1/a",
                                 "https://user:pass@example.com/a", "https://localhost/a",
                                 "data:image/png;base64,abc", "https://example.org/" + "a" * 2048])
def test_registry_rejects_non_public_image_urls(api, url):
    client, _, _ = api
    body = {"canonical_name": "Centre", "facility_type": "CENTRE", "public_image_urls": [url]}
    assert client.post("/facilities", json=body).status_code == 422


def test_crew_directory_only_projects_public_fields_at_its_assigned_port(api, monkeypatch):
    from app.api.v1 import routes_crew_welfare as directory
    from app.services import historical_context
    from app.api.v1 import routes_supplies
    from datetime import datetime, timezone

    client, app, db = api
    app.include_router(directory.router, prefix="/supplies")
    user = SimpleNamespace(id=1, role="crew", crew_profile=SimpleNamespace(id=1))
    app.dependency_overrides[get_current_user] = lambda: user
    port = db.get(Port, 1)
    assignment = SimpleNamespace(id=5, vessel_call=SimpleNamespace(port_id=port.id))
    monkeypatch.setattr(historical_context, "eligible_assignments_for_profile", lambda *_: [assignment])
    monkeypatch.setattr(routes_supplies, "require_crew_port", lambda db, port_id: port)
    monkeypatch.setattr(directory, "welfare_enabled", lambda db, pid: False)
    assert client.get("/supplies/welfare").status_code == 403
    monkeypatch.setattr(directory, "welfare_enabled", lambda db, pid: pid == 1)
    assert client.get("/supplies/welfare?crew_assignment_id=6").status_code == 409
    user.role = "superadmin"
    assert client.get("/supplies/welfare").status_code == 403
    user.role = "crew"
    now = datetime.now(timezone.utc)
    db.add(Port(id=2, name="Other", is_active=True))
    db.add(WelfareFacilityOperator(id=10, name="Internal operator", contact_details={"phone": "secret"}))
    db.flush()
    for idx, name in enumerate(["Published", "Other port", "Draft", "Suspended",
                                "Unverified", "Archived", "Partner verified"], start=1):
        db.add(WelfareFacility(
            id=idx, canonical_name=name, facility_type="CENTRE", created_by_user_id=1,
            updated_by_user_id=1, operator_id=10,
            publication_state={"Draft": "DRAFT", "Suspended": "SUSPENDED"}.get(name, "PUBLISHED"),
            verification_state={"Unverified": "UNVERIFIED", "Partner verified": "SWFS_VERIFIED"}.get(
                name, "HEYPORTS_VERIFIED"),
            archived_at=now if name == "Archived" else None, verified_at=now, verified_by_user_id=1,
            source_reference="https://example.org/secret", public_image_urls=[
                "https://example.org/public.jpg", "http://example.org/legacy", {"secret": "private"}],
        ))
        db.flush()
        db.add(WelfareFacilityPortLink(facility_id=idx, port_id=2 if idx == 2 else 1, terminal="Gate A"))
    db.add_all([
        WelfareFacilityPortLink(facility_id=1, port_id=2, terminal="secret terminal"),
        WelfareFacilityEvidence(facility_id=1, kind="MEDIA", storage_reference="https://example.org/secret",
                                uploaded_by_user_id=1),
        WelfareFacilityService(facility_id=1, service_type="WIFI", display_name="Wi-Fi", tariff="secret",
                               pricing_model="FREE", hours={"timezone": "Asia/Kolkata", "weekly": {}}),
        WelfareFacilityService(facility_id=1, service_type="LOUNGE", display_name="Lounge",
                               hours={"internal_notes": "secret"}),
        WelfareFacilityService(facility_id=2, service_type="WIFI", display_name="secret"),
    ])
    db.commit()
    response = client.get("/supplies/welfare?port_id=2&crew_assignment_id=5")
    assert response.status_code == 200
    assert "no-store" in response.headers["cache-control"]
    assert response.json()["portId"] == 1
    assert "secret" not in response.text and "operator" not in response.text
    assert "tariff" not in response.text and "source_reference" not in response.text
    facilities = response.json()["facilities"]
    assert {f["name"] for f in facilities} == {"Published", "Partner verified", "Unverified"}
    published = next(f for f in facilities if f["name"] == "Published")
    assert published["public_image_urls"] == ["https://example.org/public.jpg"]
    assert [l["terminal"] for l in published["port_links"]] == ["Gate A"]
    assert published["services"][0]["hours"]["timezone"] == "Asia/Kolkata"
    assert published["services"][1]["hours"] is None
