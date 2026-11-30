"""Periodic job: WhatsApp reminders as a crew member's shore pass approaches
expiry. Runs outside any request context (invoked by the APScheduler job in
app/main.py), so it owns its own DB sessions rather than using get_db().

One logical record per pass and stage (unique pair) deduplicates across app
instances; its status records the delivery outcome (F11-05):

    PENDING  -> SENDING (claimed, attempt_id) -> ACCEPTED | NOT_SENT | UNKNOWN

NOT_SENT means nothing reached the provider, or the provider definitively
refused it, so it is retried on a later tick while the stage is still due.
UNKNOWN (timeout, 5xx, worker died mid-send) may already have reached the crew
and is never resent automatically: there is no provider lookup to reconcile it.
"""
import logging
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.db.session import SessionLocal
from app.db.models.shore_pass import ShorePass
from app.db.models.shore_pass_reminder import ShorePassReminder
from app.db.models.crew_profile import CrewProfile
from app.services import whatsapp

logger = logging.getLogger(__name__)

STALE_CLAIM = timedelta(minutes=5)
RETRYABLE = ("PENDING", "NOT_SENT")


def _utc(value):
    # SQLite (tests) returns naive values; everything is stored as UTC.
    return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value


def due_stage(expires_at, now):
    """The reminder stage due at `now`, or None. Thresholds are unchanged."""
    remaining = _utc(expires_at) - now
    if remaining <= timedelta(0):
        return None
    if remaining <= timedelta(minutes=30):
        return "critical_30m"
    if remaining <= timedelta(hours=2):
        return "return_2h"
    return None


def _pass_still_due(shore_pass, reminder_type, now):
    return (shore_pass is not None and shore_pass.status == "approved" and shore_pass.expires_at is not None
            and due_stage(shore_pass.expires_at, now) == reminder_type)


def _send(db, reminder, shore_pass):
    """Return (status, outcome_code, provider_reference)."""
    if not settings.WHATSAPP_ENABLED:
        return "NOT_SENT", "DISABLED", None
    if not settings.WHATSAPP_ACCESS_TOKEN or not settings.WHATSAPP_PHONE_NUMBER_ID:
        return "NOT_SENT", "NOT_CONFIGURED", None
    crew_profile = db.get(CrewProfile, shore_pass.crew_profile_id) if shore_pass.crew_profile_id else None
    phone = crew_profile.user.mobile_number if crew_profile and crew_profile.user else None
    if not whatsapp.normalize_whatsapp_number(phone):
        return "NOT_SENT", "INVALID_DESTINATION", None
    seen = {}
    notify = (whatsapp.notify_critical_return_reminder if reminder.reminder_type == "critical_30m"
              else whatsapp.notify_return_reminder)
    accepted = notify(phone, on_reference=lambda ref: seen.update(ref=ref),
                      on_rejected=lambda: seen.update(rejected=True))
    if accepted:
        return "ACCEPTED", "PROVIDER_ACCEPTED", seen.get("ref")
    if seen.get("rejected"):
        return "NOT_SENT", "PROVIDER_REJECTED", None
    return "UNKNOWN", "PROVIDER_UNCONFIRMED", None


def _ensure_record(factory, shore_pass_id, reminder_type, now):
    with factory() as db:
        if db.query(ShorePassReminder.id).filter_by(shore_pass_id=shore_pass_id, reminder_type=reminder_type).first():
            return
        db.add(ShorePassReminder(shore_pass_id=shore_pass_id, reminder_type=reminder_type,
                                 status="PENDING", attempt_count=0, sent_at=now))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()  # the logical record already exists, ours or another instance's


def _claim(factory, shore_pass_id, reminder_type, now):
    with factory() as db:
        reminder = (db.query(ShorePassReminder)
                    .filter(ShorePassReminder.shore_pass_id == shore_pass_id,
                            ShorePassReminder.reminder_type == reminder_type,
                            ShorePassReminder.status.in_(RETRYABLE))
                    .with_for_update(skip_locked=True).first())
        if reminder is None:
            return None
        reminder.status = "SENDING"
        reminder.attempt_count = (reminder.attempt_count or 0) + 1
        reminder.attempt_id = str(uuid.uuid4())
        reminder.claimed_at = now
        reminder.finished_at = None
        attempt = (reminder.id, reminder.attempt_id)
        db.commit()
        return attempt


def _finish(factory, reminder_id, attempt_id, status, outcome_code, reference, now):
    with factory() as db:
        reminder = (db.query(ShorePassReminder).filter(ShorePassReminder.id == reminder_id)
                    .with_for_update().populate_existing().first())
        # A late result for a claim already marked INTERRUPTED is still the truth.
        if (reminder is None or reminder.attempt_id != attempt_id
                or not (reminder.status == "SENDING"
                        or (reminder.status == "UNKNOWN" and reminder.outcome_code == "INTERRUPTED"))):
            return False
        reminder.status, reminder.outcome_code = status, outcome_code
        reminder.provider_reference = reference
        reminder.finished_at = now
        db.commit()
        return True


def _deliver(factory, reminder_id, attempt_id, clock):
    status, code, reference = "UNKNOWN", "PROVIDER_UNCONFIRMED", None
    try:
        with factory() as db:
            reminder = db.get(ShorePassReminder, reminder_id)
            shore_pass = db.get(ShorePass, reminder.shore_pass_id)
            # Re-check at send time: no reminder after expiry, revocation or stage change.
            if not _pass_still_due(shore_pass, reminder.reminder_type, clock()):
                status, code = "NOT_SENT", "NO_LONGER_DUE"
            else:
                status, code, reference = _send(db, reminder, shore_pass)
    except Exception as exc:
        logger.error("Shore-pass reminder %s attempt raised error_type=%s", reminder_id, type(exc).__name__)
    _finish(factory, reminder_id, attempt_id, status, code, reference, clock())


def run_shore_pass_reminders(*, now=None, session_factory=None) -> None:
    factory = session_factory or SessionLocal
    clock = (lambda: now) if now is not None else (lambda: datetime.now(timezone.utc))
    try:
        current = clock()
        with factory() as db:
            # A claim older than any send could take means the worker died
            # mid-attempt; the provider may have accepted, so it is not resent.
            db.query(ShorePassReminder).filter(
                ShorePassReminder.status == "SENDING", ShorePassReminder.claimed_at < current - STALE_CLAIM,
            ).update({ShorePassReminder.status: "UNKNOWN", ShorePassReminder.outcome_code: "INTERRUPTED",
                      ShorePassReminder.finished_at: current}, synchronize_session=False)
            db.commit()
            # Only the actionable window, compared as UTC instants.
            due = [(p.id, due_stage(p.expires_at, current)) for p in db.query(ShorePass.id, ShorePass.expires_at).filter(
                ShorePass.status == "approved",
                ShorePass.expires_at > current,
                ShorePass.expires_at <= current + timedelta(hours=2),
            ).all()]
        for shore_pass_id, reminder_type in due:
            if reminder_type is None:
                continue
            _ensure_record(factory, shore_pass_id, reminder_type, current)
            attempt = _claim(factory, shore_pass_id, reminder_type, clock())
            if attempt:
                _deliver(factory, *attempt, clock)
    except Exception:
        logger.exception("run_shore_pass_reminders failed")
