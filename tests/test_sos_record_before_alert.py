from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

from app.api.v1.routes_crew import SOSTriggerIn, trigger_sos
from app.db.models.crew_sos import CrewSos
from app.services.port_time import utc_now


@pytest.mark.parametrize("commit_fails", [True, False])
@pytest.mark.parametrize("accuracy", [None, 12])
def test_sos_email_only_after_commit_and_delivery_is_not_claimed(commit_fails, accuracy, caplog):
    db = MagicMock()
    profile = SimpleNamespace(id=1, full_name="Test Crew")
    db.query.return_value.filter.return_value.first.return_value = profile
    db.query.return_value.filter.return_value.order_by.return_value.first.return_value = None
    db.query.return_value.filter.return_value.all.return_value = []
    user = SimpleNamespace(id=1, role="crew", email="crew@example.test", mobile_number=None)
    booking = SimpleNamespace(
        id=1, booking_id="TEST-1", port="Test Port",
        crew_assignment=SimpleNamespace(emergency_email="ship@example.test"),
        provider=None, aggregator=None,
    )
    history = dict(vessel_call=None, vessel_id=None, agency_id=None,
                   crew_assignment_id=None, port_id=None, context_resolution="test")
    order = []

    def commit():
        order.append("commit")
        if commit_fails:
            raise RuntimeError("Sensitive GPS 17.72 crew@example.test")

    db.commit.side_effect = commit
    with patch("app.api.v1.routes_crew._active_sos_booking_for_trip", return_value=booking), \
         patch("app.services.historical_context.event_context", return_value=history), \
         patch("app.services.sos_delivery_intents.create_intents", side_effect=lambda *args: order.append("queue")), \
         patch("app.services.email.send_sos_alert") as send, \
         patch("app.services.whatsapp.notify_sos_crew_in_danger"), \
         patch("app.services.whatsapp.notify_sos_crew_and_admin"), \
         patch("app.services.whatsapp.notify_sos_aggregator"):
        if commit_fails:
            with pytest.raises(HTTPException) as error:
                trigger_sos(SOSTriggerIn(trip_id="TEST-1", lat=17.72, lng=83.31, location_captured_at=utc_now()), db=db, current_user=user)
            assert order == ["queue", "commit"]
            db.rollback.assert_called_once()
            assert error.value.detail == "Failed to record SOS"
            assert "Sensitive GPS" not in caplog.text
            assert "crew@example.test" not in caplog.text
        else:
            captured = utc_now()
            result = trigger_sos(SOSTriggerIn(trip_id="TEST-1", lat=17.72, lng=83.31, location_captured_at=captured, location_accuracy_m=accuracy), db=db, current_user=user)
            assert order == ["queue", "commit"]
            send.assert_not_called()
            assert "not confirmed" in result["message"]
            saved = next(call.args[0] for call in db.add.call_args_list if isinstance(call.args[0], CrewSos))
            assert saved.location_captured_at == captured
            assert saved.location_accuracy_m == accuracy


@pytest.mark.parametrize("offset", [timedelta(minutes=-10), timedelta(minutes=1)])
def test_stale_or_future_fix_does_not_create_or_send(offset):
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = SimpleNamespace(id=1)
    db.query.return_value.filter.return_value.order_by.return_value.first.return_value = None
    user = SimpleNamespace(id=1, role="crew")
    body = SOSTriggerIn(trip_id="TEST-1", lat=17.72, lng=83.31, location_captured_at=utc_now() + offset)
    with patch("app.services.email.send_sos_alert") as send, pytest.raises(HTTPException) as error:
        trigger_sos(body, db=db, current_user=user)
    assert error.value.status_code == 400
    db.add.assert_not_called()
    db.commit.assert_not_called()
    send.assert_not_called()
