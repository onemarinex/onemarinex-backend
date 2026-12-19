"""S11: only public image references reach crew, on both Excel and manual entry paths."""
from datetime import datetime, timezone
from io import BytesIO
from types import SimpleNamespace

import openpyxl
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from test_welfare_facility_api import api  # noqa: F401  (shared fixture)

from app.api.v1.routes_auth import get_current_user
from app.api.v1.routes_welfare_facilities import public_image_url
from app.db.models.port import Port
from app.db.models.welfare_facility import (WelfareFacility, WelfareFacilityEvidence,
                                            WelfareFacilityPortLink)
from app.services.supplies_images import PREFIX, gallery
from scripts import import_supplies as catalog

PRIVATE_KEY, PUBLIC_KEY = "a" * 32, "b" * 32
NOT_PUBLIC = [
    "http://example.com/a.png", "https://user:pass@example.com/a.png", "https://:pass@example.com/a.png",
    "https://user@example.com/a.png", "https://localhost/a.png", "https://localhost./a.png",
    "https://127.0.0.1/a.png", "https://127.1/a.png", "https://10.0.0.1/a.png", "https://192.168.1.4/a.png",
    "https://169.254.169.254/latest", "https://[::1]/a.png", "https://[::ffff:10.0.0.1]/a.png",
    "https://intranet/a.png", "https://printer.local/a.png", "https://db.internal/a.png",
    "https://router.home.arpa/a.png", "data:image/png;base64,AAAA", "javascript:alert(1)",
    "https://example.com/a b.png", "//example.com/a.png", "/api/v1/supplies/media/" + PUBLIC_KEY,
    PREFIX + PRIVATE_KEY, "https://example.com/" + "a" * 2048,
]


@pytest.mark.parametrize("url", NOT_PUBLIC)
def test_shared_policy_rejects_non_public_references(url):
    with pytest.raises(ValueError):
        public_image_url(url)


def test_shared_policy_accepts_public_https():
    assert public_image_url("https://cdn.example.org/p/1.jpg?w=400") == "https://cdn.example.org/p/1.jpg?w=400"


def row(image):
    return [1, "SKU-1", "Snacks", "Biscuits", "100 g", "50", image, "In stock", "Active", 1]


@pytest.mark.parametrize("url", NOT_PUBLIC)
def test_excel_rows_use_the_same_policy(url):
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Products"
    sheet.append(catalog.HEADERS)
    sheet.append(row(url))
    data = BytesIO()
    book.save(data)
    data.seek(0)
    with pytest.raises(ValueError, match="Row 2"):
        catalog.read(data)


def test_manual_entry_keeps_checked_uploads_and_rejects_private_hosts():
    # Manual entry passes images through gallery() first, which verifies uploaded keys are public.
    assert catalog.parse_values(row(PREFIX + PUBLIC_KEY))[6] == PREFIX + PUBLIC_KEY
    assert catalog.parse_values(row("https://cdn.example.org/a.png"))[6] == "https://cdn.example.org/a.png"
    for url in ("https://10.0.0.1/a.png", "https://localhost/a.png", "https://:p@example.com/a.png"):
        with pytest.raises(ValueError):
            catalog.parse_values(row(url))


@pytest.fixture
def media_db():
    engine = create_engine("sqlite://")
    with Session(engine) as db:
        db.execute(text("CREATE TABLE supplies_media(id text PRIMARY KEY, private boolean NOT NULL)"))
        db.execute(text("INSERT INTO supplies_media VALUES (:a, 1), (:b, 0)"), dict(a=PRIVATE_KEY, b=PUBLIC_KEY))
        yield db
    engine.dispose()


def test_gallery_admits_only_public_uploads(media_db):
    assert gallery(media_db, [PREFIX + PUBLIC_KEY, "https://cdn.example.org/a.png"]) == [
        PREFIX + PUBLIC_KEY, "https://cdn.example.org/a.png"]
    for value in (PREFIX + PRIVATE_KEY, PREFIX + "c" * 32, PREFIX + PUBLIC_KEY + "?x", "https://10.0.0.1/a.png"):
        with pytest.raises(HTTPException) as exc:
            gallery(media_db, [value])
        assert exc.value.status_code == 422
        assert PRIVATE_KEY not in exc.value.detail


def test_welfare_registry_rejects_catalog_media_and_evidence_references(api):
    client, _, _ = api
    body = {"canonical_name": "Centre", "facility_type": "CENTRE"}
    assert client.post("/facilities", json={**body, "public_image_urls": [PREFIX + PRIVATE_KEY]}).status_code == 422
    facility = client.post("/facilities", json=body).json()["id"]
    evidence = "https://files.example.org/evidence.jpg"
    assert client.post(f"/facilities/{facility}/evidence", json={
        "kind": "MEDIA", "storage_reference": evidence, "source_reference": "https://example.org/s"}).status_code == 201
    assert client.put(f"/facilities/{facility}", json={**body, "public_image_urls": [evidence]}).status_code in (409, 422)


def test_crew_welfare_drops_legacy_private_images_and_never_lists_evidence(api, monkeypatch):
    from app.api.v1 import routes_crew_welfare as directory, routes_supplies
    from app.services import historical_context
    client, app, db = api
    app.include_router(directory.router, prefix="/supplies")
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=1, role="crew", crew_profile=SimpleNamespace(id=1))
    port = db.get(Port, 1)
    monkeypatch.setattr(historical_context, "eligible_assignments_for_profile",
                        lambda *_: [SimpleNamespace(id=5, vessel_call=SimpleNamespace(port_id=1))])
    monkeypatch.setattr(routes_supplies, "require_crew_port", lambda db, port_id: port)
    monkeypatch.setattr(directory, "welfare_enabled", lambda db, pid: True)
    now = datetime.now(timezone.utc)
    # Rows written before the policy existed may hold anything; crew output is filtered on read.
    db.add(WelfareFacility(id=1, canonical_name="Centre", facility_type="CENTRE", created_by_user_id=1,
                           updated_by_user_id=1, publication_state="PUBLISHED",
                           verification_state="HEYPORTS_VERIFIED", verified_at=now, verified_by_user_id=1,
                           source_reference="https://example.org/private-source-ref",
                           public_image_urls=NOT_PUBLIC + ["https://cdn.example.org/ok.jpg"]))
    db.flush()
    db.add_all([WelfareFacilityPortLink(facility_id=1, port_id=1),
                WelfareFacilityEvidence(facility_id=1, kind="MEDIA", uploaded_by_user_id=1,
                                        storage_reference="https://files.example.org/private-evidence.jpg",
                                        source_reference="https://files.example.org/private-source")])
    db.commit()
    response = client.get("/supplies/welfare")
    assert response.status_code == 200
    assert response.json()["facilities"][0]["public_image_urls"] == ["https://cdn.example.org/ok.jpg"]
    assert "private-evidence" not in response.text and "private-source" not in response.text
    assert PRIVATE_KEY not in response.text and "supplies.invalid" not in response.text
