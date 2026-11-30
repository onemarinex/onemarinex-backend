from unittest.mock import patch

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.db.base  # noqa: F401
from app.api.v1 import deps, routes_agents, routes_auth, routes_chat, routes_orders, routes_quotes, routes_rfqs, routes_users
from app.db.models.agent_profile import AgentProfile
from app.db.models.auth_session import AuthSession
from app.db.models.driver import Driver
from app.db.models.user import User
from app.services.auth_sessions import create_session, resolve_session


def test_agent_email_change_revokes_the_existing_session():
    engine = create_engine("sqlite:///:memory:")
    User.__table__.create(engine)
    Driver.__table__.create(engine)
    AgentProfile.__table__.create(engine)
    AuthSession.__table__.create(engine)
    with Session(engine) as db:
        user = User(id=1, email="agent@example.com", hashed_password="fixture", role="agent")
        db.add(user)
        db.add(AgentProfile(id=1, user_id=1, agency_name="Agency", location="Port", status="Active"))
        db.flush()
        access, refresh = create_session(db, user, "user")
        db.commit()
        with patch.object(routes_agents, "get_agent_profile", return_value={}):
            routes_agents.update_agent_profile(routes_agents.AgentProfileUpdate(email="new-agent@example.com"), db=db, current_user=user)
        assert resolve_session(db, access, "user") is None
        assert resolve_session(db, refresh, "user", "refresh") is None
        user.email = "agent@example.com"
        db.commit()
        assert resolve_session(db, access, "user") is None
    engine.dispose()


def test_existing_agent_session_and_refresh_respect_current_status():
    engine = create_engine("sqlite:///:memory:")
    User.__table__.create(engine)
    Driver.__table__.create(engine)
    AgentProfile.__table__.create(engine)
    AuthSession.__table__.create(engine)
    with Session(engine) as db:
        user = User(id=1, email="agent@example.com", hashed_password="fixture", role="agent")
        db.add(user)
        db.add(AgentProfile(id=1, user_id=1, agency_name="Agency", location="Port", status="Active"))
        db.commit()
        access, refresh = create_session(db, user, "user")
        db.commit()
        resolvers = [
            lambda: routes_auth.get_current_user(db=db, authorization=f"Bearer {access}"),
            lambda: deps.get_current_user(db=db, authorization=f"Bearer {access}"),
            lambda: routes_users.get_current_user(db=db, token=access),
            lambda: routes_orders.get_current_user(db=db, authorization=f"Bearer {access}"),
            lambda: routes_quotes.get_current_user(db=db, authorization=f"Bearer {access}"),
            lambda: routes_rfqs.get_current_user(db=db, authorization=f"Bearer {access}"),
        ]
        for resolve in resolvers:
            assert resolve().id == user.id
        assert routes_chat.get_user_from_token(access, db).id == user.id
        refreshed = routes_auth.refresh_token(routes_auth.RefreshIn(refresh_token=refresh), db=db)
        assert refreshed.role == "agent"
        refresh = refreshed.refresh_token

        db.get(AgentProfile, 1).status = "Inactive"
        db.commit()
        for resolve in resolvers:
            with pytest.raises(HTTPException) as error:
                resolve()
            assert error.value.status_code == 403
        with pytest.raises(HTTPException) as error:
            routes_auth.refresh_token(routes_auth.RefreshIn(refresh_token=refresh), db=db)
        assert error.value.status_code == 403
        assert routes_chat.get_user_from_token(access, db) is None
        with patch.object(routes_auth, "_check_credential", return_value=True):
            with pytest.raises(HTTPException) as error:
                routes_auth.login(routes_auth.LoginIn(email=user.email, password="fixture"), db=db)
            assert error.value.status_code == 403
            with pytest.raises(HTTPException) as error:
                routes_auth.login_unified(routes_auth.LoginIn(email=user.email, password="fixture"), db=db)
            assert error.value.status_code == 403
    engine.dispose()
