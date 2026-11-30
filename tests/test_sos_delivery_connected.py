"""SOS to queue to worker, only on the designated disposable fixture."""
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from app.api.v1 import routes_crew, routes_sos
from app.db.models.sos_delivery import SosDelivery
from app.services.sos_delivery_worker import run_pending
import test_company_operations_http as operations
from test_concurrent_assignment_e2e import _context, _crew, _trip


@pytest.mark.parametrize("result", ["ACCEPTED", "NOT_SENT"])
def test_sos_delivery_is_recorded_and_recovered_with_synthetic_providers(result):
    fixture = operations.OperationsHTTP()
    fixture.setUp()
    try:
        fixture.client.app.include_router(routes_crew.router, prefix="/api/v1/crew")
        fixture.client.app.include_router(routes_sos.router, prefix="/api/v1/sos")
        user, profile = _crew(fixture.db, "Synthetic crew")
        _agent, _agency, _vessel, _manifest, assignment = _context(fixture.db, profile, "Fixture Agency", "Fixture Vessel")
        booking = _trip(fixture.db, profile, assignment)
        fixture.db.commit()
        headers = fixture.headers(user)
        response = fixture.client.post("/api/v1/crew/trigger-sos", headers=headers, json={
            "trip_id": booking.booking_id, "lat": 17.7, "lng": 83.3,
            "location_captured_at": datetime.now(timezone.utc).isoformat(),
            "client_request_id": "fixture-request-001",
        })
        assert response.status_code == 200, response.text
        sos_id = response.json()["id"]
        fixture.db.expire_all()
        rows = fixture.db.query(SosDelivery).filter_by(sos_id=sos_id).all()
        assert rows and all(row.status == "PENDING" for row in rows)
        assert {row.message_kind for row in rows} >= {"SHIP", "SUPPORT", "CREW"}

        def send_email(**kwargs):
            return kwargs["recipient"] == assignment.emergency_email

        with patch("app.services.email.is_configured", return_value=True), \
             patch("app.services.email.send_sos_alert", side_effect=send_email), \
             patch("app.services.sos_delivery_worker.settings.WHATSAPP_ENABLED", False):
            run_pending()
            run_pending()
        status = fixture.client.get(f"/api/v1/sos/{sos_id}/delivery-status", headers=headers)
        assert status.status_code == 200, status.text
        counts = status.json()["counts"]
        assert counts["ACCEPTED"] == 1 and counts["UNKNOWN"] == 1 and counts["NOT_SENT"] >= 1
        assert assignment.emergency_email not in status.text

        fixture.db.expire_all()
        unknown = fixture.db.query(SosDelivery).filter_by(sos_id=sos_id, status="UNKNOWN").one()
        unsent = fixture.db.query(SosDelivery).filter_by(sos_id=sos_id, status="NOT_SENT").first()
        admin_headers = fixture.headers(fixture.sa)
        assert fixture.client.post(f"/api/v1/sos/{sos_id}/deliveries/{unknown.id}/retry", headers=admin_headers).status_code == 409
        assert fixture.client.post(f"/api/v1/sos/{sos_id}/deliveries/{unsent.id}/retry", headers=admin_headers).status_code == 204
        confirm = f"/api/v1/sos/{sos_id}/deliveries/{unknown.id}/confirm-result"
        receipt = {"result": result, "reference": "fixture-confirmation"}
        assert fixture.client.post(confirm, headers=headers, json=receipt).status_code == 403
        for _ in range(2):
            assert fixture.client.post(confirm, headers=admin_headers, json=receipt).status_code == 204
        fixture.db.refresh(unknown)
        assert (unknown.status, unknown.provider_reference, unknown.attempt_count) == (result, receipt["reference"], 1)
        assert fixture.client.post(f"/api/v1/sos/{sos_id}/deliveries/{unknown.id}/retry", headers=admin_headers).status_code == 409
        fixture.db.expire_all()
        crew_delivery = fixture.db.query(SosDelivery).filter_by(sos_id=sos_id, message_kind="CREW").one()
        crew_delivery.status = "NOT_SENT"
        crew_delivery.outcome_code = "INVALID_DESTINATION"
        crew_delivery.destination = "12345"
        fixture.db.commit()
        retry = f"/api/v1/sos/{sos_id}/deliveries/{crew_delivery.id}/retry"
        assert fixture.client.post(retry, headers=admin_headers).status_code == 409
        user.mobile_number = "+12025550123"
        fixture.db.commit()
        assert fixture.client.post(retry, headers=admin_headers).status_code == 204
        with patch("app.services.whatsapp.httpx.post") as provider, \
             patch("app.services.sos_delivery_worker.settings.WHATSAPP_ENABLED", True), \
             patch("app.services.sos_delivery_worker.settings.WHATSAPP_ACCESS_TOKEN", "fixture-token"), \
             patch("app.services.sos_delivery_worker.settings.WHATSAPP_PHONE_NUMBER_ID", "fixture-id"):
            provider.return_value.status_code = 200
            provider.return_value.json.return_value = {"messages": [{"id": "wamid.fixture-reference"}]}
            run_pending()
            run_pending()
            provider.assert_called_once()
            assert provider.call_args.kwargs["json"]["to"] == "12025550123"
        fixture.db.refresh(crew_delivery)
        assert (crew_delivery.status, crew_delivery.provider_reference) == ("ACCEPTED", "wamid.fixture-reference")
    finally:
        fixture.tearDown()


def test_case_closure_waits_for_inflight_send_and_stops_remaining_jobs():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    import pytest
    from sqlalchemy.exc import OperationalError
    from app.db.models.crew_sos import CrewSos
    from app.db.session import SessionLocal
    from app.services.sos_delivery_store import stop_pending

    fixture = operations.OperationsHTTP()
    fixture.setUp()
    sending, release = Event(), Event()
    try:
        case = CrewSos(status="ACTIVE")
        fixture.db.add(case)
        fixture.db.flush()
        from app.services.sos_delivery_store import enqueue
        for kind in ("SHIP", "SUPPORT"):
            enqueue(fixture.db, sos_id=case.id, channel="EMAIL", recipient_key=kind.lower(),
                    destination="fixture@example.test", message_kind=kind)
        fixture.db.commit()
        case_id = case.id

        def hold_send(db, delivery):
            sending.set()
            assert release.wait(10)
            return "ACCEPTED", "PROVIDER_ACCEPTED"

        with patch("app.services.sos_delivery_worker.send_delivery", side_effect=hold_send), ThreadPoolExecutor(1) as pool:
            future = pool.submit(run_pending, limit=1)
            try:
                assert sending.wait(5)
                with SessionLocal() as other, pytest.raises(OperationalError) as busy:
                    other.query(CrewSos).filter_by(id=case_id).with_for_update(nowait=True).one()
                assert busy.value.orig.pgcode == "55P03"
            finally:
                release.set()
            future.result(timeout=10)
        with SessionLocal() as other:
            locked = other.query(CrewSos).filter_by(id=case_id).with_for_update().one()
            locked.status = "CLOSED"
            assert stop_pending(other, case_id) == 1
            other.commit()
        with patch("app.services.sos_delivery_worker.send_delivery") as send:
            run_pending()
            send.assert_not_called()
    finally:
        release.set()
        fixture.tearDown()
