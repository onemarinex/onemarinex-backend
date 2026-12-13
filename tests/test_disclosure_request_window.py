from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import pytest
from fastapi import HTTPException
from app.api.v1 import routes_company_disclosure as routes

def instant(day):
    return datetime(2026, 6, day, tzinfo=timezone.utc)

def test_monthly_request_can_enclose_call_but_disjoint_window_writes_nothing():
    call = SimpleNamespace(id=4, started_at=instant(10), ended_at=instant(20))
    company = SimpleNamespace(id=2)
    actor = SimpleNamespace(id=3)
    db = MagicMock()
    db.query.return_value.filter_by.return_value.first.return_value = None
    with patch.object(routes, "selected_call", return_value=call):
        body = routes.AskIn(source_kind="CALL", source_id=4, fields=["rides.reference"],
            reason="Review monthly operations", event_start=instant(1), event_end=instant(30))
        routes.ask(body, db, (company, None), actor)
        request = db.add.call_args_list[0].args[0]
        assert request.event_start == instant(1)
        assert request.event_end == instant(30)
        assert request.vessel_call_id == 4
        db.reset_mock()
        body = body.model_copy(update={"event_end": instant(9)})
        with pytest.raises(HTTPException) as failure:
            routes.ask(body, db, (company, None), actor)
        assert failure.value.status_code == 422
        db.add.assert_not_called()
        db.commit.assert_not_called()


def test_recipients_require_confirmed_origin_and_covering_tenure():
    db = MagicMock()
    call = SimpleNamespace(id=4, vessel_id=8)
    source = SimpleNamespace(vessel_call_id=4, created_at=instant(15))
    db.get.return_value = call
    db.query.return_value.filter_by.return_value.order_by.return_value = [
        SimpleNamespace(id=1, legal_name="Eligible", status="VERIFIED"),
        SimpleNamespace(id=2, legal_name="Other vessel", status="VERIFIED"),
    ]
    with patch.object(routes, "case_source", return_value=source), patch.object(routes, "classify", return_value=next(iter(routes.CONFIRMED))), patch.object(routes, "covering_claim", side_effect=lambda db, **kw: kw["company_id"] == 1):
        assert routes.escalation_recipients("SOS", 3, db, None) == [
            {"id": 1, "legal_name": "Eligible", "status": "VERIFIED"}]
    with patch.object(routes, "case_source", return_value=source), patch.object(routes, "classify", return_value="UNRESOLVED"):
        assert routes.escalation_recipients("SOS", 3, db, None) == []
