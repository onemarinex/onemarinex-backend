import os
import importlib.util
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock
from unittest.mock import patch
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

import app.db.base  # noqa: F401
from app.db.models.sos_delivery import SosDelivery
from app.services.sos_delivery_store import claim_next, enqueue, finish, mark_interrupted, retry_not_sent, stop_pending
from app.services.sos_delivery_worker import run_pending, send_delivery


def prepare(connection):
    connection.execute(text("CREATE TABLE crew_sos_requests (id INTEGER PRIMARY KEY)"))
    connection.execute(text("INSERT INTO crew_sos_requests VALUES (1)"))
    SosDelivery.__table__.create(connection)


def test_uncertain_delivery_cannot_be_automatically_retried():
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        prepare(connection)
    with Session(engine) as db:
        delivery = enqueue(db, sos_id=1, channel="EMAIL", recipient_key="ship", destination="ship@example.test", message_kind="SHIP")
        db.commit()
        delivery_id = delivery.id
        claimed = claim_next(db)
        attempt_id = claimed.attempt_id
        db.commit()
        assert finish(db, delivery_id, "wrong-attempt", status="ACCEPTED", outcome_code="PROVIDER_ACCEPTED") is False
        assert finish(db, delivery_id, attempt_id, status="UNKNOWN", outcome_code="PROVIDER_UNCONFIRMED") is True
        db.commit()
        assert retry_not_sent(db, delivery_id) is False
        assert claim_next(db) is None
    engine.dispose()


@pytest.mark.parametrize(("zone", "expected"), [
    ("Asia/Kolkata", "05:30:00 PM Asia/Kolkata"),
    (None, "12:00:00 PM UTC"),
    ("error", "12:00:00 PM UTC"),
])
def test_provider_alert_uses_port_time_or_labelled_utc(zone, expected):
    db = MagicMock()
    db.get.return_value = SimpleNamespace(
        id=1, status="ACTIVE", crew_email="crew@example.test", port_id=1, port_name="Fixture",
        created_at=datetime(2026, 1, 1, 12, tzinfo=timezone.utc),
        lat=17.7, lng=83.3, trip_id="fixture", vessel="Fixture vessel",
    )
    db.query.return_value.filter.return_value.order_by.return_value.first.return_value = None
    delivery = SimpleNamespace(sos_id=1, channel="WHATSAPP", destination="+919000000000", message_kind="PROVIDER")
    with patch("app.services.sos_delivery_worker.settings.WHATSAPP_ENABLED", True), \
         patch("app.services.sos_delivery_worker.settings.WHATSAPP_ACCESS_TOKEN", "fixture"), \
         patch("app.services.sos_delivery_worker.settings.WHATSAPP_PHONE_NUMBER_ID", "fixture"), \
         patch("app.services.port_time.strict_port_timezone", return_value=zone, side_effect=RuntimeError if zone == "error" else None), \
         patch("app.services.whatsapp.notify_sos_aggregator", return_value=True) as notify:
        assert send_delivery(db, delivery) == ("ACCEPTED", "PROVIDER_ACCEPTED")
    assert notify.call_args.args[3] == expected


@pytest.mark.parametrize(("phone", "destination"), [
    ("+1 (202) 555-0101", "12025550101"),
    ("0044 20 7946 0958", "442079460958"),
    ("2025550101", None),
    ("919000000000", None),
    ("+1234567890", None),
    ("+012345678901", None),
    ("+1 202 555 0101 ext 2", None),
])
def test_sos_whatsapp_never_guesses_country(phone, destination):
    db = MagicMock()
    db.get.return_value = SimpleNamespace(id=1, status="ACTIVE", crew_email="crew@example.test", lat=None, lng=None)
    db.query.return_value.filter.return_value.order_by.return_value.first.return_value = None
    delivery = SimpleNamespace(sos_id=1, channel="WHATSAPP", destination=phone, message_kind="CREW")
    with patch("app.services.sos_delivery_worker.settings.WHATSAPP_ENABLED", True), \
         patch("app.services.sos_delivery_worker.settings.WHATSAPP_ACCESS_TOKEN", "fixture"), \
         patch("app.services.sos_delivery_worker.settings.WHATSAPP_PHONE_NUMBER_ID", "fixture"), \
         patch("app.services.whatsapp._post_template_message", return_value=True) as send:
        result = send_delivery(db, delivery)
    if destination:
        assert result == ("ACCEPTED", "PROVIDER_ACCEPTED")
        assert send.call_args.args[0] == destination
    else:
        assert result == ("NOT_SENT", "INVALID_DESTINATION")
        send.assert_not_called()


def test_only_a_proven_unsent_delivery_can_be_requeued():
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        prepare(connection)
    with Session(engine) as db:
        delivery = enqueue(db, sos_id=1, channel="WHATSAPP", recipient_key="user:1", destination="919000000000", message_kind="CREW")
        db.commit()
        delivery_id = delivery.id
        attempt = claim_next(db).attempt_id
        db.commit()
        assert finish(db, delivery_id, attempt, status="NOT_SENT", outcome_code="NOT_CONFIGURED")
        db.commit()
        assert retry_not_sent(db, delivery_id)
        db.commit()
        second = claim_next(db)
        assert second.attempt_count == 2 and second.attempt_id != attempt
        db.commit()
        assert not finish(db, delivery_id, attempt, status="ACCEPTED", outcome_code="PROVIDER_ACCEPTED")
        assert finish(db, delivery_id, second.attempt_id, status="ACCEPTED", outcome_code="PROVIDER_ACCEPTED")
        db.commit()
        assert not retry_not_sent(db, delivery_id)
    engine.dispose()


def test_worker_commits_each_claim_and_does_not_resend_an_uncertain_attempt(tmp_path, caplog):
    engine = create_engine(f"sqlite:///{tmp_path / 'sos-delivery.sqlite'}")
    with engine.begin() as connection:
        prepare(connection)
    factory = sessionmaker(bind=engine)
    with factory() as db:
        enqueue(db, sos_id=1, channel="EMAIL", recipient_key="ship", destination="ship@example.test", message_kind="SHIP")
        enqueue(db, sos_id=1, channel="EMAIL", recipient_key="support", destination="support@example.test", message_kind="SUPPORT")
        db.commit()
    attempts = []

    def sender(db, delivery):
        with factory() as check:
            assert check.get(SosDelivery, delivery.id).status == "SENDING"
        attempts.append(delivery.recipient_key)
        if delivery.recipient_key == "support":
            raise RuntimeError("synthetic private recipient support@example.test")
        return "ACCEPTED", "PROVIDER_ACCEPTED"

    with patch("app.services.sos_delivery_worker.send_delivery", side_effect=sender):
        run_pending(session_factory=factory)
        run_pending(session_factory=factory)
    assert attempts == ["ship", "support"]
    assert "support@example.test" not in caplog.text
    with factory() as db:
        assert [(row.recipient_key, row.status) for row in db.query(SosDelivery).order_by(SosDelivery.id)] == [
            ("ship", "ACCEPTED"), ("support", "UNKNOWN")
        ]
    engine.dispose()


def test_interrupted_claim_becomes_unknown_and_a_late_result_can_be_recorded():
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        prepare(connection)
    with Session(engine) as db:
        delivery = enqueue(db, sos_id=1, channel="EMAIL", recipient_key="ship", destination="ship@example.test", message_kind="SHIP")
        db.commit()
        delivery_id = delivery.id
        attempt = claim_next(db).attempt_id
        db.commit()
        now = datetime.now(timezone.utc)
        db.get(SosDelivery, delivery_id).claimed_at = now - timedelta(minutes=6)
        db.commit()
        assert mark_interrupted(db, now=now) == 1
        db.commit()
        assert db.get(SosDelivery, delivery_id).status == "UNKNOWN"
        assert not retry_not_sent(db, delivery_id)
        assert finish(db, delivery_id, attempt, status="ACCEPTED", outcome_code="PROVIDER_ACCEPTED")
        db.commit()
        assert db.get(SosDelivery, delivery_id).status == "ACCEPTED"
    engine.dispose()


def test_ending_a_case_stops_only_unclaimed_alerts():
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        prepare(connection)
    with Session(engine) as db:
        enqueue(db, sos_id=1, channel="EMAIL", recipient_key="ship", destination="ship@example.test", message_kind="SHIP")
        enqueue(db, sos_id=1, channel="EMAIL", recipient_key="support", destination="support@example.test", message_kind="SUPPORT")
        db.commit()
        sending = claim_next(db)
        sending_id = sending.id
        db.commit()
        assert stop_pending(db, 1) == 1
        db.commit()
        rows = db.query(SosDelivery).order_by(SosDelivery.id).all()
        assert rows[0].id == sending_id and rows[0].status == "SENDING"
        assert rows[1].status == "NOT_SENT" and rows[1].outcome_code == "CASE_ENDED"
        assert not retry_not_sent(db, rows[1].id)
    engine.dispose()


def test_duplicate_logical_recipient_is_rejected():
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        prepare(connection)
    with Session(engine) as db:
        for _ in range(2):
            enqueue(db, sos_id=1, channel="EMAIL", recipient_key="ship", destination="ship@example.test", message_kind="SHIP")
        with pytest.raises(IntegrityError):
            db.commit()
    engine.dispose()


def test_migration_preserves_existing_sos_and_delivery_rows(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE crew_sos_requests (id INTEGER PRIMARY KEY, status TEXT)"))
        connection.execute(text("INSERT INTO crew_sos_requests VALUES (1, 'CLOSED')"))
        path = Path(__file__).parents[1] / "alembic/versions/x0f1a2b3c4d5_sos_deliveries.py"
        spec = importlib.util.spec_from_file_location("sos_delivery_migration", path)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        migration.upgrade()
        migration.upgrade()
        connection.execute(text("INSERT INTO sos_deliveries (sos_id, channel, recipient_key, destination, message_kind, created_at) VALUES (1, 'EMAIL', 'ship', 'ship@example.test', 'SHIP', CURRENT_TIMESTAMP)"))
        migration.downgrade()
        assert connection.execute(text("SELECT status FROM crew_sos_requests WHERE id=1")).scalar() == "CLOSED"
        assert connection.execute(text("SELECT count(*) FROM sos_deliveries")).scalar() == 1
    engine.dispose()


def test_postgres_workers_do_not_claim_the_same_delivery():
    url = os.environ.get("WELFARE_INVITATION_POSTGRES_URL")
    if not url:
        pytest.skip("Designated disposable PostgreSQL fixture is not configured")
    parsed = make_url(url)
    if (parsed.get_backend_name(), parsed.host, parsed.port, parsed.database, parsed.username) != (
        "postgresql", "127.0.0.1", 55957, "company_ops_fixture", "fixture"
    ):
        pytest.fail("Refusing to run outside the designated disposable local fixture")
    schema = f"test_sos_delivery_{uuid4().hex}"
    control = create_engine(url)
    with control.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema} -clock_timeout=5000"})
    locked, release = Event(), Event()
    try:
        with engine.begin() as connection:
            prepare(connection)
        with Session(engine) as db:
            enqueue(db, sos_id=1, channel="EMAIL", recipient_key="ship", destination="ship@example.test", message_kind="SHIP")
            db.commit()

        def first_worker():
            with Session(engine) as db:
                row = claim_next(db)
                locked.set()
                if not release.wait(4):
                    raise AssertionError("Timed out waiting to release the claim")
                db.commit()
                return row.id

        def second_worker():
            with Session(engine) as db:
                row = claim_next(db)
                db.commit()
                return row

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(first_worker)
            assert locked.wait(4)
            try:
                assert pool.submit(second_worker).result(timeout=4) is None
            finally:
                release.set()
            assert first.result(timeout=5) == 1
    finally:
        release.set()
        engine.dispose()
        with control.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        control.dispose()
