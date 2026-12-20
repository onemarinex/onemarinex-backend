"""HeyChat port grants and intervals (PD-CANDIDATE-01 / M11-06 / M11-10).

Synthetic SQLite file per test (the existing chat-test pattern); no shared
database, no providers: moderation is patched to a local allow verdict.

Timeline for crew C1 in port 301 (T0 = now - 10 days):
  [T0, T0+2d)      first call, manifest assignment            -> authorized
  [T0+2d, T0+5d)   no assignment                              -> gap
  [T0+5d, open)    second call, SIGN_ON assignment            -> authorized now
Messages: pre (T0-1h), in1 (T0+1m), gap (T0+3d), in2 (T0+6d, replies to gap),
and one in port 302. C2 holds one grant covering the whole timeline.
"""
import asyncio
import os
from uuid import uuid4
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, WebSocketDisconnect
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

import app.db.base  # noqa: F401
from app.api.v1 import routes_chat
from app.db.models.agent_profile import AgentProfile
from app.db.models.auth_session import AuthSession
from app.db.models.chat import ChatMessage
from app.db.models.chat_moderation_setting import ChatModerationSetting
from app.db.models.crew_assignment import CrewAssignment
from app.db.models.crew_profile import CrewProfile
from app.db.models.driver import Driver
from app.db.models.port import Port
from app.db.models.user import User
from app.db.models.vessel import Vessel
from app.db.models.vessel_call import VesselCall
from app.db.models.vessel_crew import VesselCrew
from app.services.auth_sessions import create_session
from app.services.chat_eligibility import chat_access
from app.services.chat_moderation import ModerationResult

NOW = datetime.now(timezone.utc)
T0 = NOW - timedelta(days=10)
TABLES = (User, Driver, AuthSession, AgentProfile, ChatModerationSetting, Port, Vessel,
          VesselCall, CrewProfile, VesselCrew, CrewAssignment, ChatMessage)


def _vessel(db, vid, *, departed):
    db.add(Vessel(id=vid, name=f"V{vid}", imo_number=f"IMO{vid}", vessel_type="Bulk",
                  status="Departed" if departed else "Active",
                  etd=T0 + timedelta(days=2) if departed else NOW + timedelta(days=3)))


def _call(db, cid, vid, port_id, started, *, ended=None):
    db.add(VesselCall(id=cid, vessel_id=vid, port_id=port_id, vessel_name=f"V{vid}",
                      started_at=started, ended_at=ended,
                      status="DEPARTED" if ended else "ACTIVE"))


def _assign(db, aid, cid, profile_id, at, *, source="MANIFEST", ended=None, started=None):
    db.add(CrewAssignment(id=aid, vessel_call_id=cid, crew_profile_id=profile_id,
                          crew_name=f"Crew {profile_id}", source=source, created_at=at,
                          signed_on_at=at if source == "SIGN_ON" else None,
                          started_at=started or at, chat_binding_at=at, ended_at=ended))


def _seed(engine):
    for model in TABLES:
        model.__table__.create(engine)
    with Session(engine) as db:
        for pid in (301, 302):
            db.add(Port(id=pid, name=f"Port {pid}", code=f"p{pid}", canonical_key=f"p{pid}", is_active=True))
        for uid in (1, 2, 3, 4):
            db.add(User(id=uid, email=f"crew{uid}@example.test", hashed_password="x", role="crew"))
            # current_port / selected vessel are user-mutable and must never grant (C1 claims 302).
            db.add(CrewProfile(id=uid, user_id=uid, full_name=f"Crew {uid}", rank="AB", nationality="IN",
                               current_port="302", created_at=T0 - timedelta(days=60)))
        db.add(Driver(id=1, aggregator_id=1, name="Driver", phone="1", vehicle_number="X",
                      email="crew1@example.test", hashed_password="x"))
        _vessel(db, 1, departed=True)
        _vessel(db, 2, departed=False)
        _vessel(db, 3, departed=False)
        _vessel(db, 4, departed=False)
        _call(db, 1, 1, 301, T0 - timedelta(days=1), ended=T0 + timedelta(days=2))
        _call(db, 2, 2, 301, T0 + timedelta(days=4))
        _call(db, 3, 3, 301, T0 - timedelta(days=30))
        _call(db, 4, 4, 302, T0 - timedelta(days=30))
        _assign(db, 1, 1, 1, T0)
        _assign(db, 2, 2, 1, T0 + timedelta(days=5), source="SIGN_ON")
        _assign(db, 3, 4, 1, T0 - timedelta(days=30), source="SELF_SELECTED_UNMANAGED")
        _assign(db, 4, 3, 2, T0 - timedelta(days=30))
        _assign(db, 5, 2, 3, NOW - timedelta(hours=1))  # C3: late joiner
        _assign(db, 6, 3, 4, T0 - timedelta(days=30), ended=NOW - timedelta(days=1))  # C4: lapsed
        messages = {
            "pre": (301, T0 - timedelta(hours=1), None),
            "in1": (301, T0 + timedelta(minutes=1), None),
            "gap": (301, T0 + timedelta(days=3), None),
            "in2": (301, T0 + timedelta(days=6), "gap"),
            "other_port": (302, T0 + timedelta(days=6), None),
        }
        ids = {}
        for key, (port_id, at, parent) in messages.items():
            row = ChatMessage(port_id=port_id, user_id=2, message=key, created_at=at,
                              reply_to_id=ids.get(parent))
            db.add(row)
            db.flush()
            ids[key] = row.id
        tokens = {uid: create_session(db, db.get(User, uid), "user")[0] for uid in (1, 2, 3, 4)}
        tokens["driver"] = create_session(db, db.get(Driver, 1), "driver")[0]
        db.commit()
    return ids, tokens


@pytest.fixture
def world(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'chat.sqlite'}")
    yield (engine, *_seed(engine))
    engine.dispose()


def _end_current_grant(engine):
    with Session(engine) as db:
        db.get(CrewAssignment, 2).ended_at = NOW - timedelta(minutes=5)
        db.commit()


# --- the shared service ----------------------------------------------------

def test_intervals_come_from_attested_assignments_only(world):
    engine, _, _ = world
    with Session(engine) as db:
        access = chat_access(db, db.get(User, 1), 301)
        assert access.active
        starts = [start for start, _ in access.intervals]
        assert starts == [T0, T0 + timedelta(days=5)]
        assert access.intervals[0][1] == T0 + timedelta(days=2)
        assert access.intervals[1][1] is None
        # Profile claims port 302 and a self-selected row exists there: neither grants.
        assert not chat_access(db, db.get(User, 1), 302).intervals


def test_no_backdating_before_the_stored_evidence(world):
    engine, _, _ = world
    with Session(engine) as db:
        assignment = db.get(CrewAssignment, 2)
        assignment.started_at = T0 - timedelta(days=90)  # an earlier claimed start proves nothing
        db.commit()
        assert chat_access(db, db.get(User, 1), 301).intervals[1][0] == T0 + timedelta(days=5)
        db.get(CrewProfile, 1).created_at = T0 + timedelta(days=7)  # profile can't predate its link
        db.commit()
        starts = [start for start, _ in chat_access(db, db.get(User, 1), 301).intervals]
        assert starts == [T0 + timedelta(days=7)]  # first interval ended before the profile existed


def test_access_never_starts_before_chat_binding_at(world):
    engine, ids, tokens = world
    binding = T0 + timedelta(days=6, hours=1)  # after in2 (T0+6d), later than every other start
    with Session(engine) as db:
        db.get(CrewAssignment, 2).chat_binding_at = binding
        db.commit()
        access = chat_access(db, db.get(User, 1), 301)
        assert access.intervals[1][0] == binding
        assert not access.can_see(binding - timedelta(seconds=1))
        assert access.can_see(binding)
        # An unrelated edit must not move the binding (only profile, call or source do).
        db.get(CrewAssignment, 2).emergency_email = "x@example.test"
        db.commit()
        assert chat_access(db, db.get(User, 1), 301).intervals[1][0] == binding
        # Relinking the assignment to the profile restarts the binding at the link time.
        assignment = db.get(CrewAssignment, 2)
        assignment.crew_profile_id = 2
        db.commit()
        assignment.crew_profile_id = 1
        db.commit()
        relinked = chat_access(db, db.get(User, 1), 301).intervals[1][0]
        assert relinked > NOW - timedelta(minutes=1)
    assert [row["id"] for row in _history(_client(engine), tokens[1]).json()] == [ids["in1"]]


def test_gap_keeps_history_but_denies_current_access(world):
    engine, _, _ = world
    _end_current_grant(engine)
    with Session(engine) as db:
        access = chat_access(db, db.get(User, 1), 301)
        assert not access.active
        assert len(access.intervals) == 2


def test_non_crew_principals_get_nothing(world):
    engine, _, _ = world
    with Session(engine) as db:
        assert not chat_access(db, db.get(Driver, 1), 301).intervals
        user = db.get(User, 1)
        user.role = "agent"
        assert not chat_access(db, user, 301).intervals


# --- REST ------------------------------------------------------------------

def _client(engine):
    app = FastAPI()
    app.include_router(routes_chat.router)
    factory = sessionmaker(bind=engine)

    def get_db():
        with factory() as db:
            yield db

    app.dependency_overrides[routes_chat.get_db] = get_db
    return TestClient(app)


def _history(client, token, port_id=301):
    return client.get(f"/{port_id}/messages?limit=100", headers={"Authorization": f"Bearer {token}"})


def test_rest_returns_only_authorized_interval_messages(world):
    engine, ids, tokens = world
    response = _history(_client(engine), tokens[1])
    assert response.status_code == 200
    assert [row["id"] for row in response.json()] == [ids["in1"], ids["in2"]]


def test_rest_withholds_reply_preview_of_gap_parent(world):
    engine, ids, tokens = world
    client = _client(engine)
    mine = {row["id"]: row for row in _history(client, tokens[1]).json()}
    assert mine[ids["in2"]]["reply_to"] is None
    theirs = {row["id"]: row for row in _history(client, tokens[2]).json()}
    assert theirs[ids["in2"]]["reply_to"]["id"] == ids["gap"]


def test_rest_denies_during_gap_and_without_grant(world):
    engine, _, tokens = world
    client = _client(engine)
    assert _history(client, tokens[1], 302).status_code == 403  # profile claim only
    _end_current_grant(engine)
    response = _history(client, tokens[1])
    assert response.status_code == 403
    assert "message" not in response.text


def test_rest_rejects_driver_session(world):
    engine, _, tokens = world
    assert _history(_client(engine), tokens["driver"]).status_code == 401


def test_late_joiner_sees_nothing_before_join(world):
    engine, _, tokens = world
    assert _history(_client(engine), tokens[3]).json() == []



def test_channel_list_shows_only_currently_entitled_ports(world):
    engine, _, tokens = world
    client = _client(engine)

    def channels(token):
        return client.get("/channels", headers={"Authorization": f"Bearer {token}"})

    assert [row["id"] for row in channels(tokens[1]).json()] == [301]  # not the self-selected 302
    assert channels(tokens[4]).json() == []
    assert channels(tokens["driver"]).status_code == 401


# --- socket ----------------------------------------------------------------

def _allow():
    verdict = ModerationResult(rejected=False)
    return (patch.object(routes_chat, "moderate_message", AsyncMock(return_value=verdict)),
            patch.object(routes_chat.ModerationLogger, "log_event"))


def _socket_client(engine):
    client = _client(engine)
    return client, patch.object(routes_chat, "SessionLocal", sessionmaker(bind=engine))


@pytest.mark.parametrize("who", ["driver", 4])
def test_socket_rejects_driver_and_lapsed_crew(world, who):
    engine, _, tokens = world
    client, local = _socket_client(engine)
    with local, pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(f"/ws/301?token={tokens[who]}") as ws:
            ws.receive_json()


def test_socket_rejects_crew_in_gap(world):
    engine, _, tokens = world
    _end_current_grant(engine)
    client, local = _socket_client(engine)
    with local, pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(f"/ws/301?token={tokens[1]}") as ws:
            ws.receive_json()


def test_socket_send_and_reply_targets(world):
    engine, ids, tokens = world
    client, local = _socket_client(engine)
    moderation, log = _allow()
    with local, moderation, log, client.websocket_connect(
            "/ws/301", subprotocols=[routes_chat.CHAT_AUTH_SUBPROTOCOL, tokens[1]]) as ws:
        assert ws.accepted_subprotocol == routes_chat.CHAT_AUTH_SUBPROTOCOL
        assert ws.receive_json()["event"] == "user_joined"
        ws.send_json({"type": "message.create", "message": "hello", "reply_to_id": ids["gap"]})
        assert ws.receive_json()["data"]["code"] == "reply_unavailable"
        ws.send_json({"type": "message.create", "message": "hello", "reply_to_id": ids["pre"]})
        assert ws.receive_json()["data"]["code"] == "reply_unavailable"
        ws.send_json({"type": "message.create", "message": "hello", "reply_to_id": ids["in1"]})
        event = ws.receive_json()
        assert event["type"] == "chat_message"
        assert event["data"]["reply_to"]["id"] == ids["in1"]
    with Session(engine) as db:
        assert db.query(ChatMessage).filter(ChatMessage.message == "hello").count() == 1


def test_open_socket_stops_when_grant_ends(world):
    engine, _, tokens = world
    client, local = _socket_client(engine)
    moderation, log = _allow()
    with local, moderation, log, client.websocket_connect(f"/ws/301?token={tokens[1]}") as ws:
        ws.receive_json()
        _end_current_grant(engine)
        ws.send_json({"type": "message.create", "message": "after end"})
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    with Session(engine) as db:
        assert db.query(ChatMessage).filter(ChatMessage.message == "after end").count() == 0


def test_socket_legacy_query_token_still_connects(world):
    engine, _, tokens = world
    client, local = _socket_client(engine)
    with local, client.websocket_connect(f"/ws/301?token={tokens[1]}") as ws:
        assert ws.accepted_subprotocol is None
        assert ws.receive_json()["event"] == "user_joined"


def test_socket_without_credential_is_rejected(world):
    engine, _, _ = world
    client, local = _socket_client(engine)
    with local, pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws/301") as ws:
            ws.receive_json()


def test_client_gone_during_join_broadcast_cleans_up(world):
    """The peer drops before the user_joined send: the endpoint must finish
    without 'WebSocket is not connected' and leave no registered socket."""
    from starlette.websockets import WebSocket
    engine, _, tokens = world
    scope = {"type": "websocket", "path": "/ws/301", "query_string": b"", "headers": [],
             "subprotocols": [routes_chat.CHAT_AUTH_SUBPROTOCOL, tokens[1]]}
    inbox = [{"type": "websocket.connect"}]

    async def receive():
        return inbox.pop(0) if inbox else {"type": "websocket.disconnect", "code": 1006}

    async def send(message):
        if message["type"] == "websocket.send":
            raise OSError("peer gone")

    manager = routes_chat.ConnectionManager()
    with patch.object(routes_chat, "SessionLocal", sessionmaker(bind=engine)), \
            patch.object(routes_chat, "manager", manager), Session(engine) as db:
        asyncio.run(routes_chat.websocket_endpoint(WebSocket(scope, receive, send), 301, db))
    assert manager.active_connections == {} and manager.connection_auth == {}


# --- fanout ----------------------------------------------------------------

def _mock_socket():
    socket = MagicMock()
    socket.accept, socket.send_text, socket.close = AsyncMock(), AsyncMock(), AsyncMock()
    return socket


def _sent(socket):
    import json
    return [json.loads(call.args[0]) for call in socket.send_text.await_args_list]


def test_fanout_selects_recipients_by_interval_and_redacts_replies(world):
    engine, ids, tokens = world
    manager = routes_chat.ConnectionManager()
    sockets = {uid: _mock_socket() for uid in (1, 2, 3, 4)}
    with patch.object(routes_chat, "SessionLocal", sessionmaker(bind=engine)):
        for uid, socket in sockets.items():
            asyncio.run(manager.connect(socket, 301, uid, tokens[uid]))
        sockets[4].close.assert_awaited_with(code=1008)  # lapsed grant: closed, never counted
        for socket in sockets.values():
            socket.send_text.reset_mock()
        with Session(engine) as db:
            message = routes_chat._message_query(db).filter(ChatMessage.id == ids["in2"]).one()
            asyncio.run(manager.broadcast_event(301, "message_updated", message=message))
    assert _sent(sockets[1])[0]["data"]["reply_to"] is None  # gap parent withheld
    assert _sent(sockets[2])[0]["data"]["reply_to"]["id"] == ids["gap"]
    assert _sent(sockets[3]) == []  # created before C3 joined
    assert _sent(sockets[4]) == []


def test_fanout_drops_driver_token_socket(world):
    engine, _, tokens = world
    manager = routes_chat.ConnectionManager()
    socket = _mock_socket()
    with patch.object(routes_chat, "SessionLocal", sessionmaker(bind=engine)):
        # Even claiming the crew user's id, a driver session never satisfies crew eligibility.
        asyncio.run(manager.connect(socket, 301, 1, tokens["driver"]))
        asyncio.run(manager.broadcast_event(301, "chat_message", {"message": "x"}))
    socket.send_text.assert_not_awaited()
    socket.close.assert_awaited_with(code=1008)


# --- real timestamptz comparison on the designated disposable PostgreSQL ----

def test_postgres_interval_filter_in_private_schema():
    url = os.environ.get("WELFARE_INVITATION_POSTGRES_URL")
    if not url:
        pytest.skip("Designated disposable PostgreSQL fixture is not configured")
    parsed = make_url(url)
    if (parsed.get_backend_name(), parsed.host, parsed.port, parsed.database, parsed.username) != (
        "postgresql", "127.0.0.1", 55957, "company_ops_fixture", "fixture"
    ):
        pytest.fail("Refusing to run outside the designated disposable local fixture")
    schema = f"test_chat_eligibility_{uuid4().hex}"
    control = create_engine(url)
    with control.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    try:
        with engine.begin() as connection:  # stub FK target only
            connection.execute(text("CREATE TABLE aggregator_profiles (id INTEGER PRIMARY KEY)"))
            connection.execute(text("INSERT INTO aggregator_profiles (id) VALUES (1)"))
        ids, tokens = _seed(engine)
        client = _client(engine)
        assert [row["id"] for row in _history(client, tokens[1]).json()] == [ids["in1"], ids["in2"]]
        _end_current_grant(engine)
        assert _history(client, tokens[1]).status_code == 403
    finally:
        engine.dispose()
        with control.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        control.dispose()


def test_late_profile_binding_starts_access_when_the_profile_is_linked(world):
    engine, _, tokens = world
    with Session(engine) as db:
        assignment = db.get(CrewAssignment, 3)
        assignment.source = "SIGN_ON"
        db.commit()
        assert not chat_access(db, db.get(User, 1), 302).active
        assignment.signed_on_at = datetime.now(timezone.utc)
        db.commit()
        granted = chat_access(db, db.get(User, 1), 302)
        assert granted.active
        assert not granted.can_see(NOW - timedelta(minutes=1))
        assert granted.can_see(datetime.now(timezone.utc))
    response = _client(engine).get("/channels", headers={"Authorization": f"Bearer {tokens[1]}"})
    assert response.status_code == 200
    assert {port["id"] for port in response.json()} == {301, 302}


def test_revoked_session_cannot_read_history_or_open_a_new_connection(world):
    from app.services.auth_sessions import revoke_session

    engine, _, tokens = world
    with Session(engine) as db:
        revoke_session(db.query(AuthSession).filter_by(user_id=1).one())
        db.commit()
    client, local = _socket_client(engine)
    assert _history(client, tokens[1]).status_code == 401
    with local, pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws/301", subprotocols=[routes_chat.CHAT_AUTH_SUBPROTOCOL, tokens[1]]):
            pass



def test_pausing_posts_preserves_only_currently_authorized_history(world):
    engine, ids, tokens = world
    client = _client(engine)
    with Session(engine) as db:
        db.merge(ChatModerationSetting(id=1, crew_chat_enabled=False))
        db.commit()
    assert [row["id"] for row in _history(client, tokens[1]).json()] == [ids["in1"], ids["in2"]]
    assert _history(client, tokens[1], 302).status_code == 403
    _end_current_grant(engine)
    assert _history(client, tokens[1]).status_code == 403


def test_legacy_assignment_without_binding_keeps_earlier_history(world):
    """Option B (owner): rows that predate chat_binding_at hold NULL and their
    window starts at the assignment's own start, so pre-deploy chat stays visible."""
    engine, ids, tokens = world
    with Session(engine) as db:
        expected = chat_access(db, db.get(User, 1), 301).intervals[1][0]
        db.execute(text("UPDATE crew_assignments SET chat_binding_at = NULL WHERE id = 2"))
        db.commit()
        db.expire_all()
        assert db.get(CrewAssignment, 2).chat_binding_at is None
        # The fixture binds at the assignment start, so dropping the binding keeps the same window.
        assert chat_access(db, db.get(User, 1), 301).intervals[1][0] == expected
