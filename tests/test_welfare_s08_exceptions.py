"""S08: crew see validated holiday closures and changed hours in facility time."""
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from test_welfare_facility_api import api  # noqa: F401  (shared fixture)

from app.api.v1.routes_auth import get_current_user
from app.db.models.port import Port
from app.db.models.welfare_facility import WelfareFacility, WelfareFacilityPortLink, WelfareFacilityService

HOURS = {"timezone": "Pacific/Kiritimati", "weekly": {"mon": [{"opens": "09:00", "closes": "17:00"}]}}


def _crew_client(api, monkeypatch):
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
    db.add(WelfareFacility(id=1, canonical_name="Centre", facility_type="CENTRE", created_by_user_id=1,
                           updated_by_user_id=1, publication_state="PUBLISHED",
                           verification_state="HEYPORTS_VERIFIED", verified_at=now, verified_by_user_id=1,
                           source_reference="https://example.org/private-source-ref"))
    db.flush()
    db.add(WelfareFacilityPortLink(facility_id=1, port_id=1))
    return client, db


def test_crew_sees_upcoming_closures_shortened_and_overnight_hours(api, monkeypatch):
    client, db = _crew_client(api, monkeypatch)
    # "Today" is the facility's local date (UTC+14), not the server's.
    today = datetime.now(ZoneInfo(HOURS["timezone"])).date()
    day = lambda n: (today + timedelta(days=n)).isoformat()
    exceptions = [
        {"date": day(-10), "intervals": []},  # long past: not shown
        {"date": day(-1), "intervals": [{"opens": "22:00", "closes": "03:00"}]},  # still running overnight
        {"date": day(2), "intervals": []},  # holiday closure
        {"date": day(3), "intervals": [{"opens": "09:00", "closes": "12:00"}]},  # shortened
        {"date": day(4), "intervals": [{"opens": "22:00", "closes": "02:00"}]},  # overnight
    ]
    db.add_all([
        WelfareFacilityService(facility_id=1, service_type="LOUNGE", display_name="Lounge",
                               hours=HOURS, exceptions=exceptions),
        WelfareFacilityService(facility_id=1, service_type="WIFI", display_name="Wi-Fi", hours=HOURS),
        # Missing information: exceptions without hours/time zone cannot be placed in facility time.
        WelfareFacilityService(facility_id=1, service_type="GYM", display_name="Gym", exceptions=exceptions),
        # Unvalidated legacy JSON never reaches crew, but valid weekly hours still do.
        WelfareFacilityService(facility_id=1, service_type="SHOP", display_name="Shop", hours=HOURS,
                               exceptions=[{"date": day(2), "intervals": [], "note": "secret closure reason"}]),
        WelfareFacilityService(facility_id=1, service_type="CHAPEL", display_name="Chapel", hours=HOURS,
                               exceptions=[{"date": day(2), "intervals": []}, {"date": day(2), "intervals": []}]),
    ])
    db.commit()
    response = client.get("/supplies/welfare")
    assert response.status_code == 200
    assert "secret" not in response.text and "private-source-ref" not in response.text
    lounge, wifi, gym, shop, chapel = response.json()["facilities"][0]["services"]
    assert lounge["hours"] == HOURS
    assert lounge["exceptions"] == exceptions[1:]
    assert wifi["exceptions"] == []
    assert gym["hours"] is None and gym["exceptions"] == []
    assert shop["hours"] == HOURS and shop["exceptions"] == []
    assert chapel["hours"] == HOURS and chapel["exceptions"] == []


def test_crew_exceptions_are_bounded(api, monkeypatch):
    client, db = _crew_client(api, monkeypatch)
    start = datetime.now(ZoneInfo(HOURS["timezone"])).date()
    many = [{"date": (start + timedelta(days=n)).isoformat(), "intervals": []} for n in range(200)]
    db.add(WelfareFacilityService(facility_id=1, service_type="LOUNGE", display_name="Lounge",
                                  hours=HOURS, exceptions=many))
    db.commit()
    shown = client.get("/supplies/welfare").json()["facilities"][0]["services"][0]["exceptions"]
    assert shown == many[:60]
    assert all(date.fromisoformat(entry["date"]) >= start for entry in shown)
