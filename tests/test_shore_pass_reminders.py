"""F11-05 / M11-05 / M16-07: reminder dedup is separate from delivery outcome.

Isolated: in-memory SQLite, fixed UTC clock, and the WhatsApp module's HTTP
boundary replaced, so nothing is sent and no shared database is touched.
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.db.base  # noqa: F401
from app.db.models.crew_profile import CrewProfile
from app.db.models.shore_pass import ShorePass
from app.db.models.shore_pass_reminder import ShorePassReminder
from app.db.models.user import User
from app.services import shore_pass_reminders as job
from app.services import whatsapp

T = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
CONFIGURED = SimpleNamespace(WHATSAPP_ENABLED=True, WHATSAPP_ACCESS_TOKEN="t", WHATSAPP_PHONE_NUMBER_ID="p",
                             WHATSAPP_API_VERSION="v0", WHATSAPP_DEFAULT_COUNTRY_CODE="91")


@pytest.fixture
def factory():
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    for model in (User, CrewProfile, ShorePass, ShorePassReminder):
        model.__table__.create(engine)
    make = sessionmaker(bind=engine)
    with make() as db:
        db.add(User(id=1, email="crew@example.test", hashed_password="x", mobile_number="+919876543210"))
        db.add(CrewProfile(id=1, user_id=1, full_name="Crew", rank="AB", nationality="IN"))
        db.add(ShorePass(id=1, crew_profile_id=1, shore_pass_id="SP-1", status="approved",
                         expires_at=T + timedelta(minutes=120)))
        db.add(ShorePass(id=2, crew_profile_id=1, shore_pass_id="SP-2", status="approved",
                         expires_at=T + timedelta(minutes=30)))
        db.commit()
    yield make
    engine.dispose()


class Provider:
    """Stands in for Meta: scripted per-call results, records every send."""

    def __init__(self, *results):
        self.results, self.calls = list(results), []

    def post(self, url, **kwargs):
        self.calls.append(kwargs["json"]["template"]["name"])
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return SimpleNamespace(status_code=result, json=lambda: {"messages": [{"id": "wamid.X"}]})


def run(factory, provider, now=T, settings=CONFIGURED):
    with patch.object(job, "settings", settings), patch.object(whatsapp, "settings", settings), \
            patch.object(whatsapp.httpx, "post", provider.post):
        job.run_shore_pass_reminders(now=now, session_factory=factory)


def rows(factory):
    with factory() as db:
        return {(r.shore_pass_id, r.reminder_type): (r.status, r.outcome_code, r.attempt_count, r.provider_reference)
                for r in db.query(ShorePassReminder)}


def test_thresholds_are_utc_and_unchanged():
    assert job.due_stage(T + timedelta(minutes=121), T) is None
    assert job.due_stage(T + timedelta(minutes=120), T) == "return_2h"
    assert job.due_stage(T + timedelta(minutes=31), T) == "return_2h"
    assert job.due_stage(T + timedelta(minutes=30), T) == "critical_30m"
    assert job.due_stage(T, T) is None
    # Same instant expressed in another offset gives the same answer.
    ist = timezone(timedelta(hours=5, minutes=30))
    assert job.due_stage((T + timedelta(minutes=30)).astimezone(ist), T) == "critical_30m"


def test_rejected_attempt_is_retried_once_then_recorded_accepted(factory):
    provider = Provider(400, 400, 200, 200)
    run(factory, provider)
    assert rows(factory) == {(1, "return_2h"): ("NOT_SENT", "PROVIDER_REJECTED", 1, None),
                             (2, "critical_30m"): ("NOT_SENT", "PROVIDER_REJECTED", 1, None)}
    run(factory, provider, now=T + timedelta(minutes=5))
    assert rows(factory) == {(1, "return_2h"): ("ACCEPTED", "PROVIDER_ACCEPTED", 2, "wamid.X"),
                             (2, "critical_30m"): ("ACCEPTED", "PROVIDER_ACCEPTED", 2, "wamid.X")}
    run(factory, provider, now=T + timedelta(minutes=10))  # accepted is never resent
    assert provider.calls == ["return_reminder", "critical_return_reminder"] * 2


@pytest.mark.parametrize("failure", [TimeoutError("timeout"), 503])
def test_uncertain_outcome_is_not_labelled_accepted_or_resent(factory, failure):
    provider = Provider(failure, failure)
    run(factory, provider)
    run(factory, provider, now=T + timedelta(minutes=5))
    assert {v[:3] for v in rows(factory).values()} == {("UNKNOWN", "PROVIDER_UNCONFIRMED", 1)}
    assert len(provider.calls) == 2


def test_nothing_reaches_provider_when_not_configured_and_it_recovers_later(factory):
    disabled = SimpleNamespace(**{**vars(CONFIGURED), "WHATSAPP_ENABLED": False})
    provider = Provider(200, 200)
    run(factory, provider, settings=disabled)
    assert {v[:2] for v in rows(factory).values()} == {("NOT_SENT", "DISABLED")}
    run(factory, provider, now=T + timedelta(minutes=5))
    assert {v[:2] for v in rows(factory).values()} == {("ACCEPTED", "PROVIDER_ACCEPTED")}


def test_missing_phone_is_not_sent_without_provider_call(factory):
    with factory() as db:
        db.get(User, 1).mobile_number = None
        db.commit()
    provider = Provider()
    run(factory, provider)
    assert {v[:2] for v in rows(factory).values()} == {("NOT_SENT", "INVALID_DESTINATION")}


def test_interrupted_claim_becomes_unknown_and_is_not_resent(factory):
    with factory() as db:
        db.add(ShorePassReminder(shore_pass_id=1, reminder_type="return_2h", status="SENDING",
                                 attempt_count=1, attempt_id="dead", claimed_at=T - timedelta(minutes=6)))
        db.commit()
    provider = Provider(200)
    run(factory, provider)
    assert rows(factory)[(1, "return_2h")][:3] == ("UNKNOWN", "INTERRUPTED", 1)
    assert provider.calls == ["critical_return_reminder"]  # only pass 2


def test_legacy_rows_without_outcome_are_never_resent(factory):
    with factory() as db:  # a pre-migration row: the column default is all it has
        db.add(ShorePassReminder(shore_pass_id=1, reminder_type="return_2h"))
        db.commit()
    provider = Provider(200)
    run(factory, provider)
    assert rows(factory)[(1, "return_2h")][:2] == ("UNKNOWN", None)
    assert provider.calls == ["critical_return_reminder"]


def test_no_reminder_for_expired_revoked_or_distant_passes(factory):
    with factory() as db:
        db.get(ShorePass, 1).expires_at = T + timedelta(hours=3)
        db.get(ShorePass, 2).status = "revoked"
        db.add(ShorePass(id=3, crew_profile_id=1, shore_pass_id="SP-3", status="approved", expires_at=T))
        db.commit()
    provider = Provider()
    run(factory, provider)
    assert rows(factory) == {} and provider.calls == []


def test_pass_revoked_between_claim_and_send_is_not_sent(factory):
    real_claim = job._claim

    def claim_then_revoke(f, shore_pass_id, reminder_type, now):
        attempt = real_claim(f, shore_pass_id, reminder_type, now)
        with f() as db:
            db.get(ShorePass, shore_pass_id).status = "revoked"
            db.commit()
        return attempt

    provider = Provider()
    with patch.object(job, "_claim", claim_then_revoke):
        run(factory, provider)
    assert {v[:2] for v in rows(factory).values()} == {("NOT_SENT", "NO_LONGER_DUE")}
    assert provider.calls == []


def test_second_worker_sees_claimed_record_and_does_not_send(factory):
    provider = Provider(200, 200)
    run(factory, provider)
    with factory() as db:  # simulate another worker mid-send on the same logical record
        r = db.query(ShorePassReminder).filter_by(shore_pass_id=1).one()
        r.status, r.attempt_id, r.claimed_at = "SENDING", "other", T
        reminder_id = r.id
        db.commit()
    run(factory, Provider(), now=T + timedelta(minutes=1))
    assert rows(factory)[(1, "return_2h")][0] == "SENDING"
    assert job._finish(factory, reminder_id, "stale-attempt", "ACCEPTED", "PROVIDER_ACCEPTED", None, T) is False
