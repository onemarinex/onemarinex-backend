"""Crew catalog and Home use the same server-owned vessel selection."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.v1 import routes_supplies as routes
from app.services import historical_context


@pytest.fixture
def scoped(monkeypatch):
    profile = SimpleNamespace(id=1, current_port="port_chennai")
    user = SimpleNamespace(role="crew", crew_profile=profile, name="Local crew", id=1)
    session = Mock()
    session.scalar.return_value = {"enabled": True}

    def assignment(key, pid):
        call = SimpleNamespace(port_id=pid, port_name=None, port=None)
        return SimpleNamespace(id=key, vessel_call=call, source="MANIFEST")

    rows = [assignment(7, 101)]
    monkeypatch.setattr(historical_context, "eligible_assignments_for_profile", lambda *_: rows)
    original = routes.require_crew_port

    def find_port(db, port_id=None, port_value=None):
        if port_id is None:
            assert not port_value, "Managed calls cannot fall back to an editable profile port"
            return original(db)
        return SimpleNamespace(id=port_id)

    monkeypatch.setattr(routes, "require_crew_port", find_port)
    api = FastAPI()
    api.include_router(routes.router, prefix="/supplies")
    api.dependency_overrides[routes.get_current_user] = lambda: user
    api.dependency_overrides[routes.get_db] = lambda: session
    with TestClient(api) as client:
        yield client, user, session, rows, assignment


def test_available_without_loading_catalog(scoped):
    client, _, db, _, _ = scoped
    response = client.get("/supplies/availability")
    assert response.json() == {"enabled": True, "welfare": False, "portId": 101}
    assert response.headers["cache-control"] == "no-store"
    db.execute.assert_not_called()
    db.scalar.return_value = None
    assert client.get("/supplies/availability").json() == {"enabled": False, "welfare": False, "portId": 101}


def test_selected_assignment_required_for_ambiguous_port(scoped):
    client, _, _, rows, assignment = scoped
    rows.append(assignment(8, 102))
    assert not client.get("/supplies/availability").json()["enabled"]
    result = client.get("/supplies/availability?crew_assignment_id=8")
    assert result.json() == {"enabled": True, "welfare": False, "portId": 102}
    refused = client.post("/supplies/101/actions/request?crew_assignment_id=8", json={})
    assert refused.status_code == 403


def test_missing_or_foreign_assignments_never_use_profile(scoped):
    client, _, db, rows, assignment = scoped
    for options, query in (([], ""), ([assignment(8, 102)], "?crew_assignment_id=7"),
                           ([assignment(7, None)], "")):
        rows[:] = options
        result = client.get("/supplies/availability" + query)
        assert result.json() == {"enabled": False, "welfare": False, "portId": 0}
        assert client.get("/supplies" + query).status_code in (409, 422)
        assert client.post("/supplies/101/actions/request" + query, json={}).status_code in (409, 422)
    db.execute.assert_not_called()


def test_home_endpoint_is_crew_only(scoped):
    client, user, _, _, _ = scoped
    user.role = "superadmin"
    assert client.get("/supplies/availability").status_code == 403

@pytest.mark.parametrize("supplies,welfare", [(False, False), (True, False), (False, True), (True, True)])
def test_welfare_and_supplies_switches_are_independent(scoped, supplies, welfare):
    client, _, db, _, _ = scoped
    db.scalar.return_value = {"enabled": supplies, "welfare": welfare}
    assert client.get("/supplies/availability").json() == {
        "enabled": supplies, "welfare": welfare, "portId": 101,
    }
    assert routes.welfare_enabled(db, 101) is welfare


@pytest.mark.parametrize("role", ["crew", "agent", "driver", "superadmin"])
def test_admin_preview_guards_catalog_and_media(role):
    from fastapi import Depends
    app = FastAPI()
    app.include_router(routes.router, prefix="/supplies", dependencies=[Depends(routes.require_admin)])
    app.dependency_overrides[routes.get_current_user] = lambda: SimpleNamespace(role=role)
    db = Mock()
    db.scalar.return_value = b"image"
    app.dependency_overrides[routes.get_db] = lambda: db
    client = TestClient(app)
    response = client.get("/supplies/media/" + "a" * 32)
    if role == "superadmin":
        assert response.status_code == 200
    else:
        assert response.status_code == 403
        assert client.get("/supplies").status_code == 403
        assert client.post("/supplies/1/actions/order", json={}).status_code == 403
        db.scalar.assert_not_called()
