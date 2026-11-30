"""Persist delivery intent and distinguish safe retries from uncertain sends.

The caller commits a claim before contacting a provider. A stuck claim must be
reconciled, not resent, because the provider may already have accepted it.
"""
import uuid
from datetime import datetime, timedelta, timezone
from sqlalchemy import func

from app.db.models.sos_delivery import SosDelivery

MESSAGE_CHANNELS = {
    "SHIP": "EMAIL", "SUPPORT": "EMAIL", "CREW": "WHATSAPP",
    "RESPONDER": "WHATSAPP", "PROVIDER": "WHATSAPP",
}
OUTCOMES = {
    "ACCEPTED": {"PROVIDER_ACCEPTED"},
    "NOT_SENT": {"DISABLED", "NOT_CONFIGURED", "INVALID_DESTINATION", "INVALID_CONTENT", "CASE_ENDED"},
    "UNKNOWN": {"PROVIDER_UNCONFIRMED", "INTERRUPTED"},
}


def summary(db, sos_id, *, include_items=False):
    counts = {status: 0 for status in ("PENDING", "SENDING", "ACCEPTED", "NOT_SENT", "UNKNOWN")}
    for status, count in db.query(SosDelivery.status, func.count(SosDelivery.id)).filter(
        SosDelivery.sos_id == sos_id
    ).group_by(SosDelivery.status).all():
        if status in counts:
            counts[status] = count
    result = {"recorded": sum(counts.values()) > 0, "counts": counts}
    if include_items:
        rows = db.query(SosDelivery).filter(SosDelivery.sos_id == sos_id).order_by(SosDelivery.id).all()
        def masked(row):
            destination = row.destination
            if not destination:
                return "Not recorded"
            if row.channel == "EMAIL" and "@" in destination:
                name, domain = destination.rsplit("@", 1)
                return f"{name[:1]}***@{domain}"
            return f"***{destination[-4:]}" if len(destination) >= 4 else "***"
        result["items"] = [{"id": row.id, "channel": row.channel, "recipient": masked(row),
                            "message_kind": row.message_kind, "status": row.status,
                            "outcome_code": row.outcome_code} for row in rows]
    return result


def enqueue(db, *, sos_id, channel, recipient_key, destination, message_kind):
    if (MESSAGE_CHANNELS.get(message_kind) != channel or not recipient_key or len(recipient_key) > 100
            or not isinstance(destination, str) or len(destination) > 255 or not sos_id):
        raise ValueError("Invalid SOS delivery intent")
    delivery = SosDelivery(sos_id=sos_id, channel=channel, recipient_key=recipient_key,
                           destination=destination, message_kind=message_kind,
                           created_at=datetime.now(timezone.utc))
    db.add(delivery)
    return delivery


def claim_next(db):
    delivery = (db.query(SosDelivery).filter(SosDelivery.status == "PENDING")
                .order_by(SosDelivery.id).with_for_update(skip_locked=True).first())
    if delivery is None:
        return None
    delivery.status = "SENDING"
    delivery.attempt_count += 1
    delivery.attempt_id = str(uuid.uuid4())
    delivery.claimed_at = datetime.now(timezone.utc)
    delivery.finished_at = None
    db.flush()
    return delivery


def finish(db, delivery_id, attempt_id, *, status, outcome_code, provider_reference=None):
    if outcome_code not in OUTCOMES.get(status, set()):
        raise ValueError("Invalid SOS delivery outcome")
    if provider_reference is not None and (len(provider_reference) > 255 or any(c in provider_reference for c in "\r\n")):
        raise ValueError("Invalid provider reference")
    delivery = db.query(SosDelivery).filter(SosDelivery.id == delivery_id).with_for_update().populate_existing().first()
    if (not delivery or delivery.attempt_id != attempt_id
            or not (delivery.status == "SENDING" or (delivery.status == "UNKNOWN" and delivery.outcome_code == "INTERRUPTED"))):
        return False
    delivery.status = status
    delivery.outcome_code = outcome_code
    delivery.provider_reference = provider_reference
    delivery.finished_at = datetime.now(timezone.utc)
    return True


def mark_interrupted(db, *, now=None):
    current = now or datetime.now(timezone.utc)
    cutoff = current - timedelta(minutes=5)
    return db.query(SosDelivery).filter(SosDelivery.status == "SENDING", SosDelivery.claimed_at < cutoff).update(
        {SosDelivery.status: "UNKNOWN", SosDelivery.outcome_code: "INTERRUPTED", SosDelivery.finished_at: current},
        synchronize_session=False,
    )


def stop_pending(db, sos_id):
    return db.query(SosDelivery).filter(SosDelivery.sos_id == sos_id, SosDelivery.status == "PENDING").update(
        {SosDelivery.status: "NOT_SENT", SosDelivery.outcome_code: "CASE_ENDED",
         SosDelivery.finished_at: datetime.now(timezone.utc)}, synchronize_session=False,
    )


def retry_not_sent(db, delivery_id):
    delivery = db.query(SosDelivery).filter(SosDelivery.id == delivery_id).with_for_update().populate_existing().first()
    if not delivery or delivery.status != "NOT_SENT":
        return False
    if delivery.outcome_code == "INVALID_DESTINATION" and delivery.channel == "WHATSAPP":
        from app.db.models.user import User
        from app.services.sos_delivery_worker import _sos_international_number
        kind, _, user_id = delivery.recipient_key.partition(":")
        if kind not in {"user", "provider", "crew"} or not user_id.isdecimal():
            return False
        recipient = db.get(User, int(user_id))
        corrected = (recipient.mobile_number or "").strip() if recipient else ""
        if not _sos_international_number(corrected) or corrected == delivery.destination:
            return False
        delivery.destination = corrected
    elif delivery.outcome_code not in {"DISABLED", "NOT_CONFIGURED"}:
        return False
    delivery.status = "PENDING"
    delivery.attempt_id = None
    delivery.outcome_code = None
    delivery.provider_reference = None
    delivery.claimed_at = None
    delivery.finished_at = None
    return True
