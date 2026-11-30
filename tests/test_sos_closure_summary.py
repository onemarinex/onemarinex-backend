from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

from app.api.v1.routes_sos import SosStatusUpdateIn, update_sos_status


@pytest.mark.parametrize("role", ["agent", "superadmin"])
@pytest.mark.parametrize("summary", [None, "", "   "])
def test_closure_without_summary_makes_no_changes(role, summary):
    db = MagicMock()
    sos = SimpleNamespace(id=1, status="ACTIVE", status_version=1, closed_at=None)
    db.query.return_value.filter.return_value.with_for_update.return_value.populate_existing.return_value.first.return_value = sos
    with patch("app.api.v1.routes_sos._agent_may_handle", return_value=True):
        with pytest.raises(HTTPException) as error:
            update_sos_status(1, SosStatusUpdateIn(status="CLOSED", status_version=1, resolution_summary=summary),
                              db=db, current_user=SimpleNamespace(role=role, name="Responder"))
    assert error.value.status_code == 422
    assert sos.status == "ACTIVE" and sos.closed_at is None
    db.add.assert_not_called()
    db.commit.assert_not_called()


@pytest.mark.parametrize("role", ["agent", "superadmin"])
def test_closure_records_summary_and_actor(role):
    db = MagicMock()
    sos = SimpleNamespace(id=1, status="ACTIVE", status_version=1, closed_at=None)
    db.query.return_value.filter.return_value.with_for_update.return_value.populate_existing.return_value.first.return_value = sos
    with patch("app.api.v1.routes_sos._agent_may_handle", return_value=True):
        update_sos_status(1, SosStatusUpdateIn(status="CLOSED", status_version=1, resolution_summary="  Crew safe  "),
                          db=db, current_user=SimpleNamespace(role=role, name="Responder"))
    event = db.add.call_args.args[0]
    assert sos.status == "CLOSED" and sos.closed_at is not None
    assert sos.status_version == 2
    assert event.detail == "Crew safe" and event.actor_name == "Responder"
    db.commit.assert_called_once()
