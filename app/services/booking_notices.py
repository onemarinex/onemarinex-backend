"""Durable booking notices (F07-07).

The intent rows are written in the booking's transaction with the approved
recipients frozen; delivery happens after commit and its outcome is stored on
the same row. A process lost between commit and send leaves PENDING rows that
`run_pending` sends later. A row left SENDING (lost mid-send) is not resent
automatically: the provider may already have delivered it, so a duplicate is
avoided at the cost of manual review.

F11-03 outcomes: SENT = provider accepted; FAILED = provably never accepted
(not configured, no usable number, or a 4xx refusal), retried up to
MAX_ATTEMPTS; UNKNOWN = the provider may have it (5xx, timeout, crash), never
resent automatically. Rows left SENDING or UNKNOWN are for manual review.
"""
import logging
import re
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.db.models.booking_notice import BookingNotice

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 3


def _sender(template: str):
    from app.services import whatsapp

    return {
        "crew_package_trip_state": whatsapp.notify_crew_package_trip_state,
        "crew_transfer_trip_state": whatsapp.notify_crew_coordinated_transfer_trip_state,
        "provider_package_trip_request": whatsapp.notify_aggregator_trip_request,
        "provider_transfer_trip_request": whatsapp.notify_aggregator_coordinated_transfer_trip_request,
        "crew_trip_rejection": whatsapp.notify_trip_rejection,
        "crew_driver_assigned": whatsapp.notify_driver_alloted,
        "crew_review_request": whatsapp.notify_submit_review,
        "crew_driver_arrival": whatsapp.notify_driver_arrival,
        "facility_reached": whatsapp.notify_facility_reached,
    }[template]


def _attempt(db: Session, notice: BookingNotice) -> str:
    from app.core.config import settings
    from app.services import whatsapp

    from app.db.models.cab_booking import CabBooking, BookingStatus
    from app.db.models.aggregator_profile import AggregatorProfile
    from app.services.booking_service import is_provider_eligible_for_booking

    booking = db.get(CabBooking, notice.booking_id)
    if booking is None:
        return "SKIPPED"
    if notice.template in {"provider_package_trip_request", "provider_transfer_trip_request"}:
        provider = db.get(AggregatorProfile, notice.recipient_id)
        if (booking.status != BookingStatus.PENDING_PROVIDER_RESPONSE or provider is None
                or not is_provider_eligible_for_booking(db, booking, provider)):
            return "SKIPPED"
    if (booking.status == BookingStatus.SERVICE_UNAVAILABLE
            and notice.template in {"crew_package_trip_state", "crew_transfer_trip_state"}):
        return "SKIPPED"
    phone = _phone(db, notice)
    if not (settings.WHATSAPP_ENABLED and settings.WHATSAPP_ACCESS_TOKEN and settings.WHATSAPP_PHONE_NUMBER_ID
            and whatsapp.normalize_whatsapp_number(phone)):
        return "FAILED"  # never reached the provider, so a retry cannot duplicate
    refused = []
    try:
        ok = _sender(notice.template)(phone, *notice.params, on_rejected=lambda: refused.append(True))
    except Exception:
        logger.exception("Booking notice %s send failed", notice.id)
        return "UNKNOWN"
    return "SENT" if ok else ("FAILED" if refused else "UNKNOWN")


def first_usable_phone(raw):
    """Vendor phone fields hold anything from one number to a comma-separated
    list, or the placeholder 'NA'. Return the first entry containing digits,
    so a multi-number field isn't mangled into one impossible number."""
    for part in re.split(r"[,;/]", raw or ""):
        if any(ch.isdigit() for ch in part):
            return part.strip()
    return None


def _phone(db: Session, notice: BookingNotice):
    if notice.recipient_kind == "vendor":
        from app.db.models.vendors import Vendors
        vendor = db.get(Vendors, notice.recipient_id)
        return first_usable_phone(vendor.phone) if vendor else None
    if notice.recipient_kind == "crew":
        from app.db.models.crew_profile import CrewProfile
        profile = db.get(CrewProfile, notice.recipient_id)
    else:
        from app.db.models.aggregator_profile import AggregatorProfile
        profile = db.get(AggregatorProfile, notice.recipient_id)
    return profile.user.mobile_number if profile and profile.user else None


def add_notice(db: Session, booking_id: int, event: str, recipient_kind: str, recipient_id: int, template: str, params: list) -> None:
    if recipient_id is None:  # crew profile erased (crew_id SET NULL): nobody to notify
        return
    db.add(BookingNotice(
        booking_id=booking_id, event=event, recipient_kind=recipient_kind,
        recipient_id=recipient_id, template=template, params=params,
        status="PENDING", attempts=0,
    ))


def add_arrival_notice(db: Session, booking) -> None:
    """One notice per recorded arrival. A trip given back to an earlier driver is a new arrival."""
    add_notice(db, booking.id, f"driver_arrived:{booking.driver_id}:{booking.arrived_at.timestamp()}", "crew",
               booking.crew_id, "crew_driver_arrival", [booking.booking_id])


def deliver(db: Session, *, booking_id=None, limit: int = 50) -> int:
    """Send claimable notices; returns how many were sent. Never raises."""
    sent = 0
    query = db.query(BookingNotice).filter(
        (BookingNotice.status == "PENDING")
        | ((BookingNotice.status == "FAILED") & (BookingNotice.attempts < MAX_ATTEMPTS))
    )
    if booking_id is not None:
        query = query.filter(BookingNotice.booking_id == booking_id)
    try:
        claimed = query.order_by(BookingNotice.id).limit(limit).with_for_update(skip_locked=True).all()
        for notice in claimed:
            notice.status = "SENDING"
            notice.attempts += 1
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Booking notice claim failed")
        return 0
    for notice in claimed:
        notice.status = _attempt(db, notice)
        ok = notice.status == "SENT"
        notice.sent_at = datetime.now(timezone.utc) if ok else None
        sent += ok
        try:
            db.commit()
        except Exception:
            db.rollback()
            logger.exception("Booking notice %s outcome not saved", notice.id)
    return sent


def run_pending():
    from app.db.session import SessionLocal

    with SessionLocal() as db:
        deliver(db)
