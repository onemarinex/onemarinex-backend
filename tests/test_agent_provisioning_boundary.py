from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

from app.api.v1.registration import AgentRegistrationIn, register_agent
from app.api.v1.routes_agents import AgentProfileUpdate, update_agent_profile


def test_public_agent_registration_has_no_database_effect():
    db = MagicMock()
    body = AgentRegistrationIn(email="agent@example.com", password="fixture-password", full_name="Agent",
                               mobile_number="5550100401", agency_name="Agency", location="Port", assigned_port="port_a")
    with pytest.raises(HTTPException) as error:
        register_agent(body, db=db)
    assert error.value.status_code == 403
    db.query.assert_not_called()
    db.add.assert_not_called()
    db.commit.assert_not_called()


def test_agent_cannot_move_port_or_make_other_changes_in_the_same_request():
    db = MagicMock()
    profile = SimpleNamespace(assigned_port="port_a", location="Original")
    user = SimpleNamespace(id=1, role="agent", name="Original", agent_profile=profile)
    db.query.return_value.filter.return_value.populate_existing.return_value.with_for_update.return_value.first.return_value = user
    with pytest.raises(HTTPException) as error:
        update_agent_profile(AgentProfileUpdate(assigned_port="port_b", name="Changed"), db=db, current_user=user)
    assert error.value.status_code == 403
    assert (profile.assigned_port, user.name) == ("port_a", "Original")
    db.commit.assert_not_called()


def test_agent_can_edit_other_fields_without_changing_port():
    db = MagicMock()
    profile = SimpleNamespace(assigned_port="port_a", location="Original")
    user = SimpleNamespace(id=1, role="agent", name="Original", agent_profile=profile)
    db.query.return_value.filter.return_value.populate_existing.return_value.with_for_update.return_value.first.return_value = user
    with patch("app.api.v1.routes_agents.get_agent_profile", return_value={"name": "Updated"}):
        result = update_agent_profile(AgentProfileUpdate(assigned_port="port_a", name="Updated"), db=db, current_user=user)
    assert result["name"] == "Updated"
    assert profile.assigned_port == "port_a"
    db.commit.assert_called_once()
