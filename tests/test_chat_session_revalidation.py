import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

import app.db.base  # noqa: F401
from app.api.v1 import routes_chat
from app.db.models.agent_profile import AgentProfile
from app.db.models.auth_session import AuthSession
from app.db.models.driver import Driver
from app.db.models.chat_moderation_setting import ChatModerationSetting
from app.db.models.user import User
from app.services.auth import create_access_token
from app.services.auth_sessions import create_session, revoke_session
from app.services.chat_eligibility import ChatAccess


def _granted():
    return patch.object(routes_chat, "chat_access", return_value=ChatAccess((), True))


def test_open_crew_connection_stops_receiving_after_role_change(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'chat.sqlite'}")
    User.__table__.create(engine)
    Driver.__table__.create(engine)
    AuthSession.__table__.create(engine)
    AgentProfile.__table__.create(engine)
    ChatModerationSetting.__table__.create(engine)
    with Session(engine) as db:
        user = User(id=1, email="crew@example.com", hashed_password="fixture", role="crew")
        db.add(user)
        db.flush()
        token, _ = create_session(db, user, "user")
        db.commit()
    manager = routes_chat.ConnectionManager()
    socket = MagicMock()
    socket.accept = AsyncMock()
    socket.send_text = AsyncMock()
    socket.close = AsyncMock()
    # Port entitlement is covered in test_chat_port_eligibility; here it is granted.
    with patch.object(routes_chat, "SessionLocal", sessionmaker(bind=engine)), _granted():
        asyncio.run(manager.connect(socket, 5, 1, token))
        assert manager.get_online_count(5) == 1
        socket.send_text.reset_mock()
        with Session(engine) as db:
            db.get(User, 1).role = "agent"
            db.add(AgentProfile(id=1, user_id=1, agency_name="Agency", location="Port", status="Active"))
            db.commit()
        asyncio.run(manager.broadcast_event(5, "chat_message", {"message": "synthetic"}))
        socket.send_text.assert_not_awaited()
        socket.close.assert_awaited_once_with(code=1008)
        assert manager.get_online_count(5) == 0
    engine.dispose()


def test_expired_token_cannot_keep_receiving(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'expired.sqlite'}")
    User.__table__.create(engine)
    AgentProfile.__table__.create(engine)
    with Session(engine) as db:
        db.add(User(id=1, email="agent@example.com", hashed_password="fixture", role="agent"))
        db.add(AgentProfile(id=1, user_id=1, agency_name="Agency", location="Port", status="Active"))
        db.commit()
    manager = routes_chat.ConnectionManager()
    socket = MagicMock()
    socket.accept, socket.send_text, socket.close = AsyncMock(), AsyncMock(), AsyncMock()
    token = create_access_token("agent@example.com", expires_delta=timedelta(seconds=-1))
    with patch.object(routes_chat, "SessionLocal", sessionmaker(bind=engine)):
        asyncio.run(manager.connect(socket, 5, 1, token))
    socket.send_text.assert_not_awaited()
    socket.close.assert_awaited_once_with(code=1008)
    engine.dispose()


def test_pausing_chat_closes_an_existing_crew_socket_before_fanout(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'paused.sqlite'}")
    User.__table__.create(engine)
    Driver.__table__.create(engine)
    AuthSession.__table__.create(engine)
    ChatModerationSetting.__table__.create(engine)
    with Session(engine) as db:
        user = User(id=1, email="crew@example.com", hashed_password="fixture", role="crew")
        db.add(user)
        db.flush()
        token, _ = create_session(db, user, "user")
        db.add(ChatModerationSetting(id=1, crew_chat_enabled=True))
        db.commit()
    manager = routes_chat.ConnectionManager()
    socket = MagicMock()
    socket.accept, socket.send_text, socket.close = AsyncMock(), AsyncMock(), AsyncMock()
    # Port entitlement is covered in test_chat_port_eligibility; here it is granted.
    with patch.object(routes_chat, "SessionLocal", sessionmaker(bind=engine)), _granted():
        asyncio.run(manager.connect(socket, 5, 1, token))
        assert manager.get_online_count(5) == 1
        socket.send_text.reset_mock()
        with Session(engine) as db:
            db.get(ChatModerationSetting, 1).crew_chat_enabled = False
            db.commit()
        asyncio.run(manager.broadcast_event(5, "chat_message", {"message": "synthetic"}))
        socket.send_text.assert_not_awaited()
        socket.close.assert_awaited_once_with(code=1008)
        assert manager.get_online_count(5) == 0
    engine.dispose()


def test_revoked_session_cannot_receive_on_open_socket(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'revoked.sqlite'}")
    User.__table__.create(engine)
    Driver.__table__.create(engine)
    AuthSession.__table__.create(engine)
    ChatModerationSetting.__table__.create(engine)
    with Session(engine) as db:
        user = User(id=1, email="crew@example.com", hashed_password="fixture", role="crew")
        db.add(user)
        db.flush()
        token, _ = create_session(db, user, "user")
        db.commit()
    manager = routes_chat.ConnectionManager()
    socket = MagicMock()
    socket.accept, socket.send_text, socket.close = AsyncMock(), AsyncMock(), AsyncMock()
    # Port entitlement is covered in test_chat_port_eligibility; here it is granted.
    with patch.object(routes_chat, "SessionLocal", sessionmaker(bind=engine)), _granted():
        asyncio.run(manager.connect(socket, 5, 1, token))
        assert manager.get_online_count(5) == 1
        socket.send_text.reset_mock()
        with Session(engine) as db:
            revoke_session(db.query(AuthSession).one())
            db.commit()
        asyncio.run(manager.broadcast_event(5, "chat_message", {"message": "synthetic"}))
        socket.send_text.assert_not_awaited()
        socket.close.assert_awaited_once_with(code=1008)
    engine.dispose()


def test_paused_chat_rejects_a_new_crew_socket():
    socket = MagicMock()
    socket.close = AsyncMock()
    socket.scope = {"subprotocols": [routes_chat.CHAT_AUTH_SUBPROTOCOL, "fixture-token"]}
    user = MagicMock(id=1, role="crew")
    with patch.object(routes_chat, "get_user_from_token", return_value=user), \
         patch.object(routes_chat, "_crew_chat_enabled", return_value=False):
        asyncio.run(routes_chat.websocket_endpoint(socket, 5, db=MagicMock()))
    socket.close.assert_awaited_once_with(code=1008)


def test_history_requires_a_crew_session():
    app = FastAPI()
    app.include_router(routes_chat.router)
    app.dependency_overrides[routes_chat.get_db] = lambda: MagicMock()
    client = TestClient(app)
    assert client.get("/5/messages").status_code == 401
    app.dependency_overrides[routes_chat.get_current_user] = lambda: MagicMock(role="agent")
    assert client.get("/5/messages").status_code == 403
    app.dependency_overrides[routes_chat.get_current_user] = lambda: MagicMock(role="crew")
    assert client.get("/5/messages").status_code == 403  # crew without a port grant
    with patch.object(routes_chat, "_message_query") as query, _granted(), \
         patch.object(routes_chat, "_crew_chat_enabled", return_value=True):
        query.return_value.filter.return_value.order_by.return_value.limit.return_value.all.return_value = []
        response = client.get("/5/messages")
    assert response.status_code == 200
    assert response.json() == []


def test_non_crew_socket_is_rejected_before_accepting():
    socket = MagicMock()
    socket.close = AsyncMock()
    socket.scope = {"subprotocols": [routes_chat.CHAT_AUTH_SUBPROTOCOL, "fixture-token"]}
    socket.accept = AsyncMock()
    with patch.object(routes_chat, "get_user_from_token", return_value=MagicMock(role="agent")):
        asyncio.run(routes_chat.websocket_endpoint(socket, 5, db=MagicMock()))
    socket.close.assert_awaited_once_with(code=1008)
    socket.accept.assert_not_awaited()
