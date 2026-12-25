from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.api.v1.routes_superadmin import AgentStatusIn, change_agent_status, list_agents_superadmin
from app.db.models.agent_profile import AgentProfile
from app.db.models.shipping_company import CompanyAuditEvent
from app.db.models.user import User
from app.services.auth import require_active_account


def test_superadmin_suspends_and_reactivates_agent_with_retained_audit():
    engine = create_engine("sqlite://")
    for model in (User, AgentProfile, CompanyAuditEvent):
        model.__table__.create(engine)
    with Session(engine) as db:
        agent = User(email="agent@example.test", role="agent", hashed_password="x")
        admin = User(email="admin@example.test", role="superadmin", hashed_password="x")
        db.add_all([agent, admin])
        db.flush()
        profile = AgentProfile(user_id=agent.id, agency_name="Agency", location="Port", status="Active")
        db.add(profile)
        db.commit()
        body = AgentStatusIn(status="Inactive", expected_status="Active", evidence_reference="Owner review 42")
        with pytest.raises(HTTPException) as denied:
            change_agent_status(agent.id, body, db, agent)
        assert denied.value.status_code == 403
        assert db.query(CompanyAuditEvent).count() == 0
        result = change_agent_status(agent.id, body, db, admin)
        assert result["status"] == "Inactive"
        assert list_agents_superadmin(db, admin)[0]["status"] == "Inactive"
        with pytest.raises(HTTPException) as inactive:
            require_active_account(db, agent)
        assert inactive.value.status_code == 403
        event = db.query(CompanyAuditEvent).one()
        assert event.actor_user_id == admin.id and event.target_id == profile.id
        assert event.before_state["status"] == "Active"
        assert event.after_state["status"] == "Inactive"
        assert event.evidence_reference == "Owner review 42"
        with pytest.raises(HTTPException) as stale:
            change_agent_status(agent.id, body, db, admin)
        assert stale.value.status_code == 409
        assert db.query(CompanyAuditEvent).count() == 1
        change_agent_status(agent.id, AgentStatusIn(status="Active", expected_status="Inactive",
            evidence_reference="Owner reapproval 43"), db, admin)
        require_active_account(db, agent)
        assert db.query(CompanyAuditEvent).count() == 2
        assert db.get(AgentProfile, profile.id) is profile
    with pytest.raises(ValidationError):
        AgentStatusIn(status="Inactive", expected_status="Active", evidence_reference="       ")
