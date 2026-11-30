"""Dispatch committed SOS intents without retrying uncertain provider results."""
import logging
import re
from datetime import timezone
from zoneinfo import ZoneInfo

from app.core.config import settings
from app.db.models.crew_sos import CrewSos, CrewSosTimelineEvent
from app.db.models.sos_delivery import SosDelivery
from app.db.session import SessionLocal
from app.services.sos_delivery_store import claim_next, finish, mark_interrupted

logger = logging.getLogger("heyports.sos_delivery")


def _sos_international_number(value):
    if not re.fullmatch(r"(?:\+|00)[1-9][0-9 ()-]*", value):
        return None
    digits = re.sub(r"[^0-9]", "", value)
    if value.startswith("00"):
        digits = digits[2:]
    return digits if 11 <= len(digits) <= 15 else None


def send_delivery(db, delivery):
    sos = db.get(CrewSos, delivery.sos_id)
    if sos is None:
        return "UNKNOWN", "PROVIDER_UNCONFIRMED"
    if sos.status in {"CLOSED", "CANCELLED"}:
        return "NOT_SENT", "CASE_ENDED"
    event = (db.query(CrewSosTimelineEvent).filter(CrewSosTimelineEvent.sos_id == sos.id,
             CrewSosTimelineEvent.event_type == "TRIGGERED").order_by(CrewSosTimelineEvent.id).first())
    crew_name = (event.actor_name if event else None) or sos.crew_email or "Crew"
    if delivery.channel == "EMAIL":
        from app.services import email
        if not email.is_configured():
            return "NOT_SENT", "NOT_CONFIGURED"
        if "@" not in delivery.destination or any(c in delivery.destination for c in "\r\n"):
            return "NOT_SENT", "INVALID_DESTINATION"
        accepted = email.send_sos_alert(ship_email=sos.sos_email or "", recipient=delivery.destination,
                                        crew_name=crew_name, crew_email=sos.crew_email or "",
                                        vessel=sos.vessel, port_name=sos.port_name, lat=sos.lat, lng=sos.lng)
    else:
        from app.services import whatsapp
        if not settings.WHATSAPP_ENABLED:
            return "NOT_SENT", "DISABLED"
        if not settings.WHATSAPP_ACCESS_TOKEN or not settings.WHATSAPP_PHONE_NUMBER_ID:
            return "NOT_SENT", "NOT_CONFIGURED"
        phone = _sos_international_number(delivery.destination)
        if not phone:
            return "NOT_SENT", "INVALID_DESTINATION"
        location = f"{sos.lat:.5f}, {sos.lng:.5f}" if sos.lat is not None and sos.lng is not None else "Location unavailable"
        def save_reference(reference):
            delivery.provider_reference = reference

        if delivery.message_kind == "CREW":
            accepted = whatsapp.notify_sos_crew_in_danger(phone, on_reference=save_reference)
        elif delivery.message_kind == "RESPONDER":
            accepted = whatsapp.notify_sos_crew_and_admin(phone, sos.trip_id or "", crew_name, sos.vessel or "N/A", location, on_reference=save_reference)
        elif delivery.message_kind == "PROVIDER":
            from app.services.port_time import strict_port_timezone
            try:
                zone_name = strict_port_timezone(db, port_id=sos.port_id, port_name=sos.port_name)
            except Exception as exc:
                logger.warning("SOS port time unavailable error_type=%s", type(exc).__name__)
                zone_name = None
            if sos.created_at:
                created = sos.created_at
                if created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
                timestamp = created.astimezone(ZoneInfo(zone_name or "UTC")).strftime("%I:%M:%S %p")
                timestamp = f"{timestamp} {zone_name or 'UTC'}"
            else:
                timestamp = "Unknown"
            accepted = whatsapp.notify_sos_aggregator(phone, sos.trip_id or "", location, timestamp, lat=sos.lat, lng=sos.lng, on_reference=save_reference)
        else:
            return "NOT_SENT", "INVALID_CONTENT"
    return ("ACCEPTED", "PROVIDER_ACCEPTED") if accepted else ("UNKNOWN", "PROVIDER_UNCONFIRMED")


def run_pending(*, limit=25, session_factory=None):
    factory = session_factory or SessionLocal
    with factory() as db:
        mark_interrupted(db)
        db.commit()
    for _ in range(limit):
        with factory() as db:
            delivery = claim_next(db)
            if delivery is None:
                return
            delivery_id, attempt_id = delivery.id, delivery.attempt_id
            db.commit()
        reference = None
        try:
            with factory() as db:
                delivery = db.get(SosDelivery, delivery_id)
                if delivery is None or delivery.status != "SENDING" or delivery.attempt_id != attempt_id:
                    continue
                # A case closure takes an exclusive lock on the same row.
                db.query(CrewSos.id).filter_by(id=delivery.sos_id).with_for_update(read=True).one()
                outcome, code = send_delivery(db, delivery)
                reference = delivery.provider_reference
        except Exception as exc:
            logger.error("SOS delivery attempt failed error_type=%s", type(exc).__name__)
            outcome, code = "UNKNOWN", "PROVIDER_UNCONFIRMED"
        with factory() as db:
            finish(db, delivery_id, attempt_id, status=outcome, outcome_code=code, provider_reference=reference)
            db.commit()
