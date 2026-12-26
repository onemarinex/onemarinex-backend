from app.services.collection_pages import page_all
import io
import logging
import mimetypes
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Annotated, Any, Dict, List, Literal, Optional
from types import SimpleNamespace

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import String, cast, func
from sqlalchemy.orm import Session

from app.api.v1.deps import get_current_driver
from app.api.v1.routes_auth import get_current_user
from app.db.models.book_a_cab import TripExpense
from app.db.models.booking_timeline import BookingTimeline, TimelineEventType
from app.services import attempt_limits
from app.services.booking_notices import first_usable_phone
from app.db.models.cab_booking import CabBooking, BookingStatus
from app.db.models.driver import Driver
from app.services.driver_reviews import with_review_counts
from app.db.models.driver_magic_link import DriverMagicLink
from app.db.models.user import User
from app.db.session import get_db
from app.db.models.vessel import Vessel
from app.db.models.vessel_crew import VesselCrew
from app.db.models.crew_profile import CrewProfile
from app.db.models.agent_profile import AgentProfile
from app.db.models.port import Port
from app.db.models.vendors import Vendors
from app.services.booking_service import (
    accept_booking,
    assign_driver_to_booking,
    complete_trip,
    driver_accept_booking,
    get_booking_by_identifier,
    get_dashboard_metrics,
    get_eligible_drivers,
    list_bookings_for_user,
    decline_booking,
    CompleteRideIn,
    serialize_booking,
    start_trip,
    vehicle_category_matches,
    STARTABLE_STATUSES,
    _lock_booking,
    begin_trip,
    check_ride_otp,
    ensure_may_start_new_trip,
    fare_breakdown,
    require_pickup_reached,
    finalize_fare,
)
from app.services.magic_link_service import (
    add_stop_to_magic_link,
    assert_link_usable,
    create_or_refresh_magic_link,
    rotate_magic_link,
    get_magic_link_by_token,
    mark_stop_reached,
    serialize_magic_link_bearer_payload,
)
from app.services.timeline_service import create_timeline_event
from app.services.timeline_service import get_booking_timeline

router = APIRouter()
logger = logging.getLogger(__name__)


def _agent_may_view_booking(
    db: Session, agent_user_id: int, booking: CabBooking
) -> bool:
    """Only immutable, resolved event-time agency grants historical access."""
    from app.services.event_origin import agency_scope

    agency_id = (
        db.query(AgentProfile.id).filter(AgentProfile.user_id == agent_user_id).scalar()
    )
    return (
        db.query(CabBooking.id)
        .filter(CabBooking.id == booking.id, agency_scope(CabBooking, agency_id))
        .first()
        is not None
    )


# Stop labels that are structural, not real venue names — a "drop" stop is
# stored as name="Drop" with the actual venue sitting in `address`.
_GENERIC_STOP_LABELS = {"pickup", "drop", "stop", "trip end", "trip end (port)"}
_MAGIC_LINK_TERMINAL_STATUSES = {
    BookingStatus.COMPLETED.value,
    BookingStatus.CANCELLED.value,
    BookingStatus.PROVIDER_REJECTED.value,
}
# The policy itself lives in app/services/otp_attempts, shared with the
# authenticated driver route, which had none of it.


def _require_magic_link_otp(magic_link) -> None:
    if not magic_link.otp_verified_at:
        raise HTTPException(status_code=403, detail="Verify OTP first")


def _require_magic_link_active(magic_link) -> CabBooking:
    booking = magic_link.booking
    if not booking:
        raise HTTPException(status_code=404, detail="Linked booking not found")
    if _booking_status_label(booking) in _MAGIC_LINK_TERMINAL_STATUSES:
        raise HTTPException(
            status_code=409,
            detail="This trip is no longer active",
        )
    return booking


def _aware_utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _booking_status_label(booking: CabBooking) -> str:
    """Lower-cased status, tolerant of how the row was written.

    `cab_bookings.status` holds a mix of enum names ("COMPLETED") and values
    ("completed") from earlier code, so comparing against either one alone
    misses half the rows.
    """
    status = booking.status
    return str(getattr(status, "value", status)).lower()


def _lookup_facility_vendor(db: Session, stop: Dict[str, Any], port_value: Optional[str]) -> Optional[Vendors]:
    """Find the vendor with a usable phone for the venue an itinerary stop refers to,
    from the Vendors table the superadmin dashboard manages.

    Checks both `name` and `address`: package-trip facility stops carry the
    venue in `name`, but a coordinated-transfer drop stop is stored as
    name="Drop" with the venue in `address`. Exact (case-insensitive) match
    only — never fuzzy, so we can't notify the wrong business. Active
    vendors win over inactive duplicates (this table has several same-named
    rows across categories, e.g. the same pub listed under 'pub' and
    'restaurant')."""
    candidates = []
    for key in ("name", "address"):
        value = str(stop.get(key) or "").strip()
        if value and value.lower() not in _GENERIC_STOP_LABELS and value not in candidates:
            candidates.append(value)
    if not candidates:
        return None

    port = None
    if port_value:
        port = db.query(Port).filter((Port.code == port_value) | (Port.name == port_value)).first()

    for candidate in candidates:
        query = db.query(Vendors).filter(func.lower(Vendors.name) == candidate.lower())
        if port:
            query = query.filter(Vendors.port_id == port.id)
        matches = query.all()
        if not matches:
            continue

        # Prefer an active listing; fall back to any match if none are active.
        active = [v for v in matches if (v.status or "").strip().lower() == "active"]
        preferred = active or matches
        if len(preferred) > 1:
            logger.info(
                "facility phone lookup: %d vendors named %r at port %r — using the first",
                len(preferred), candidate, port_value,
            )
        for vendor in preferred:
            if first_usable_phone(vendor.phone):
                return vendor
    return None


def _resolve_booking_db_id(db: Session, booking_identifier: str) -> int:
    query = db.query(CabBooking.id)
    if booking_identifier.isdigit():
        row = query.filter(CabBooking.id == int(booking_identifier)).first()
    else:
        row = query.filter(CabBooking.booking_id == booking_identifier).first()
    if not row:
        raise HTTPException(status_code=404, detail="Booking not found")
    return int(row.id)


def _get_booking_action_row(db: Session, booking_identifier: str):
    query = db.query(
        CabBooking.id,
        CabBooking.booking_id,
        CabBooking.crew_id,
        cast(CabBooking.status, String).label("status"),
        CabBooking.provider_id,
        CabBooking.aggregator_id,
        CabBooking.driver_id,
        CabBooking.assigned_driver_id,
        CabBooking.driver_name,
        cast(CabBooking.vehicle_type, String).label("vehicle_type"),
        CabBooking.vehicle_name,
        CabBooking.pickup_address,
        CabBooking.pickup_lat,
        CabBooking.pickup_lng,
        CabBooking.drop_address,
        CabBooking.drop_lat,
        CabBooking.drop_lng,
    )
    if booking_identifier.isdigit():
        row = query.filter(CabBooking.id == int(booking_identifier)).first()
    else:
        row = query.filter(CabBooking.booking_id == booking_identifier).first()
    if not row:
        raise HTTPException(status_code=404, detail="Booking not found")
    return row


class AssignDriverIn(BaseModel):
    driver_id: int
    itinerary_stops: Optional[List[Dict[str, Any]]] = None


class MarkReachedIn(BaseModel):
    latitude: float = Field(ge=-90, le=90, allow_inf_nan=False)
    longitude: float = Field(ge=-180, le=180, allow_inf_nan=False)
    notes: Optional[str] = Field(default=None, max_length=500)


class VerifyMagicOtpIn(BaseModel):
    otp: str = Field(min_length=4, max_length=10)


class AddMagicStopIn(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    address: Optional[str] = Field(default=None, max_length=255)
    # F09-09: finite, in-range coordinates; a driver may add only intermediate stops.
    latitude: Optional[float] = Field(default=None, ge=-90, le=90, allow_inf_nan=False)
    longitude: Optional[float] = Field(default=None, ge=-180, le=180, allow_inf_nan=False)
    # The driver must answer "Is this a welfare facility?"; nothing is assumed from the name.
    is_welfare_facility: bool = Field(strict=True)


class BookingListOut(BaseModel):
    bookings: List[dict]
    total: int


@router.get("/magic/{token}")
def get_magic_link_payload(
    token: str,
    db: Session = Depends(get_db),
):
    magic_link = get_magic_link_by_token(db, token)
    return serialize_magic_link_bearer_payload(magic_link)


def _locked_trip_link(db: Session, token: str) -> DriverMagicLink:
    link = db.query(DriverMagicLink).filter_by(token=token).with_for_update().populate_existing().first()
    if link is None:
        raise HTTPException(status_code=404, detail="Magic link not found")
    assert_link_usable(link)
    return link


@router.post("/magic/{token}/stops/{stop_id}/reached")
def mark_magic_link_stop_reached(
    token: str,
    stop_id: str,
    body: MarkReachedIn,
    db: Session = Depends(get_db),
):
    magic_link = _locked_trip_link(db, token)
    _require_magic_link_active(magic_link)

    matched_stop: Dict[str, Any] = {}
    stop_type = "facility"
    stop_name = stop_id
    for stop in magic_link.itinerary_stops or []:
        if str(stop.get("id")) == stop_id:
            matched_stop = stop
            stop_type = str(stop.get("type") or "facility").strip().lower()
            # A "drop" stop's name is the literal label "Drop"; the venue the
            # crew actually arrived at is in `address`.
            stop_name = str(
                stop.get("address") if str(stop.get("name") or "").strip().lower() in _GENERIC_STOP_LABELS
                else stop.get("name") or stop_id
            )
            break

    if stop_type != "pickup":
        _require_magic_link_otp(magic_link)

    from app.services.booking_notices import add_arrival_notice, add_notice, deliver

    booking = magic_link.booking

    def _queue_arrival():
        # F11-03: the crew arrival notice commits with the first pickup reach.
        if stop_type == "pickup" and booking:
            if booking.arrived_at is not None:  # already recorded in the driver app
                return
            booking.arrived_at = datetime.now(timezone.utc)
            add_arrival_notice(db, booking)
        elif (booking and stop_type not in ("trip_end", "immigration") and stop_id != "trip_end"
              and matched_stop.get("is_welfare_facility") is not False):
            # The venue is told once per stop, durably, in the reach transaction.
            vendor = _lookup_facility_vendor(db, matched_stop, booking.port)
            if vendor:
                add_notice(db, booking.id, f"facility_reached:{stop_id}"[:64], "vendor", vendor.id,
                           "facility_reached", [booking.booking_id, booking.num_passengers, stop_name])
            else:
                logger.info("facility_reached skipped — no vendor with a usable phone matched stop=%r port=%r",
                            matched_stop, booking.port)

    reach_event, event_created = mark_stop_reached(
        db,
        magic_link=magic_link,
        stop_id=stop_id,
        latitude=body.latitude,
        longitude=body.longitude,
        notes=body.notes,
        on_new_event=_queue_arrival,
        commit=False,
    )
    if stop_type == "trip_end" or stop_id == "trip_end":
        # PD-05: the first Trip End (Port) reach fixes the final fare once.
        from app.services.booking_service import finalize_fare
        locked = _lock_booking(db, magic_link.booking)
        if locked.status in (BookingStatus.ON_TRIP, BookingStatus.IN_PROGRESS):
            if locked.final_return_at is None:
                locked.final_return_at = reach_event.reached_at
                locked.final_return_latitude = reach_event.latitude
                locked.final_return_longitude = reach_event.longitude
            finalize_fare(locked, locked.final_return_at)
    db.commit()

    if booking and event_created:
        deliver(db, booking_id=booking.id)

    refreshed = get_magic_link_by_token(db, token)
    return serialize_magic_link_bearer_payload(refreshed)


@router.post("/magic/{token}/verify-otp")
def verify_magic_link_otp(
    token: str,
    body: VerifyMagicOtpIn,
    db: Session = Depends(get_db),
):
    # Serialize attempts for this token so parallel requests cannot bypass the
    # failed-attempt counter or lockout threshold.
    magic_link = (
        db.query(DriverMagicLink)
        .filter(DriverMagicLink.token == token)
        .with_for_update()
        .first()
    )
    if not magic_link:
        raise HTTPException(status_code=404, detail="Magic link not found")
    # This handler locks the row itself rather than going through
    # get_magic_link_by_token, so it has to apply the same lifecycle check.
    assert_link_usable(magic_link)
    booking = _require_magic_link_active(magic_link)

    if magic_link.otp_verified_at:
        return {"verified": True}

    now = datetime.now(timezone.utc)
    # A lockout recorded on the link before attempts moved to the booking still holds.
    attempt_limits.assert_attempt_allowed(magic_link, now=now)
    # Lock order link -> booking, as complete_trip. One start gate and one attempt
    # budget per trip, shared with the driver app (F09-02/F09-11).
    booking = _lock_booking(db, booking)
    driver = db.query(Driver).filter(Driver.id == (booking.assigned_driver_id or booking.driver_id)).first()
    starting = not booking.trip_started_at
    if starting:
        if booking.status not in STARTABLE_STATUSES:
            raise HTTPException(status_code=409, detail="Trip cannot be started in current status")
        require_pickup_reached(booking)
        ensure_may_start_new_trip(db, driver)
    check_ride_otp(db, booking, body.otp)

    magic_link.otp_verified_at = now
    attempt_limits.record_success(magic_link)
    if starting:
        begin_trip(db, booking, driver, source="magic_link_otp")
    db.commit()
    return {"verified": True}


@router.post("/magic/{token}/stops")
def add_magic_link_stop(
    token: str,
    body: AddMagicStopIn,
    db: Session = Depends(get_db),
):
    magic_link = _locked_trip_link(db, token)  # serialises itinerary writers on the link row
    _require_magic_link_active(magic_link)
    _require_magic_link_otp(magic_link)
    updated = add_stop_to_magic_link(
        db,
        magic_link,
        name=body.name,
        address=body.address,
        latitude=body.latitude,
        longitude=body.longitude,
        is_welfare_facility=body.is_welfare_facility,
    )
    return serialize_magic_link_bearer_payload(updated)


@router.post("/magic/{token}/expenses")
def add_magic_link_expense(
    token: str,
    kind: Literal["TOLL", "PARKING"] = Form(...),
    amount: Decimal = Form(..., gt=0, le=100000, max_digits=8, decimal_places=2),
    client_key: str = Form(..., min_length=8, max_length=64),
    remarks: str = Form("", max_length=200),
    receipt: Optional[UploadFile] = File(None),
    db: Session = Depends(get_db),
):
    """Record a toll or parking charge while a Book a Cab or Shore Leave Package trip is under way."""
    from app.services import storage

    magic_link = _locked_trip_link(db, token)
    _require_magic_link_otp(magic_link)
    booking = _lock_booking(db, _require_magic_link_active(magic_link))
    if booking.status not in (BookingStatus.ON_TRIP, BookingStatus.IN_PROGRESS) or fare_breakdown(booking) is None:
        raise HTTPException(409, "Expenses can be added only during a Book a Cab or Shore Leave Package trip.")
    remarks = remarks.strip() or None
    if not any(e.client_key == client_key for e in booking.expenses):
        if any((e.kind, e.amount, (e.remarks or "").lower()) == (kind, amount, (remarks or "").lower())
               for e in booking.expenses):
            raise HTTPException(409, "This expense is already recorded. If it is a second charge, "
                                     "say so in the remarks.")
        if len(booking.expenses) >= 30:
            raise HTTPException(409, "This trip already has 30 expenses. Contact the provider.")
        receipt_ref = _save_receipt(booking, receipt) if receipt and receipt.filename else None
        booking.expenses.append(TripExpense(kind=kind, amount=amount, remarks=remarks,
                                            client_key=client_key, receipt_ref=receipt_ref))
        if booking.final_return_at:
            finalize_fare(booking, booking.final_return_at)
        try:
            db.commit()
        except Exception:
            db.rollback()
            if receipt_ref:
                storage.delete(receipt_ref)
            raise
    return serialize_magic_link_bearer_payload(get_magic_link_by_token(db, token))


def _save_receipt(booking, receipt: UploadFile) -> str:
    from app.api.v1.routes_expenses import ALLOWED_CONTENT_TYPES, MAX_SIZE_BYTES
    from app.services import storage

    if receipt.content_type not in ALLOWED_CONTENT_TYPES:
        raise HTTPException(400, "Upload an image (JPG/PNG/WebP/HEIC) or PDF")
    content = receipt.file.read(MAX_SIZE_BYTES + 1)
    if len(content) > MAX_SIZE_BYTES:
        raise HTTPException(413, "File too large (max 10 MB)")
    key = f"trip_expenses/{booking.booking_id}_{uuid.uuid4().hex}{mimetypes.guess_extension(receipt.content_type) or ''}"
    return storage.save_fileobj(io.BytesIO(content), key, content_type=receipt.content_type, public=False)


class ExpenseReviewIn(BaseModel):
    approved_amount: Decimal = Field(ge=0, le=100000, max_digits=8, decimal_places=2)
    note: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=300)]


@router.put("/expenses/{expense_id}")
def review_trip_expense(expense_id: int, body: ExpenseReviewIn, db: Session = Depends(get_db),
                        current_user: User = Depends(get_current_user)):
    """Super Admin corrects a disputed expense; the driver's entry is kept and the fare worked out again."""
    from app.api.v1.routes_pricing_controls import log_audit

    if current_user.role != "superadmin":
        raise HTTPException(403, "Only Super Admin can review expenses")
    expense = db.get(TripExpense, expense_id)
    if expense is None:
        raise HTTPException(404, "Expense not found")
    booking = _lock_booking(db, db.get(CabBooking, expense.booking_id))
    db.refresh(expense)
    before = {"approved_amount": expense.amount if expense.approved_amount is None else expense.approved_amount, "note": expense.review_note, "fare": booking.final_fare}
    expense.approved_amount, expense.review_note = body.approved_amount, body.note
    expense.reviewed_at, expense.reviewed_by_id = datetime.now(timezone.utc), current_user.id
    if booking.final_return_at:
        finalize_fare(booking, booking.final_return_at)
    after = {"approved_amount": expense.approved_amount, "note": expense.review_note, "fare": booking.final_fare}
    log_audit(db, entity_type="trip_expense", entity_id=expense.id, action="review", current_user=current_user,
              previous_values={k: str(v) if v is not None else None for k, v in before.items()},
              current_values={k: str(v) if v is not None else None for k, v in after.items()},
              port_id=booking.port_id)
    db.commit()
    db.refresh(booking)
    return fare_breakdown(booking)


@router.post("/magic/{token}/complete-ride")
def complete_magic_link_ride(
    token: str,
    body: CompleteRideIn = CompleteRideIn(),
    db: Session = Depends(get_db),
):
    link = _locked_trip_link(db, token)
    _require_magic_link_otp(link)
    if link.booking is None:
        raise HTTPException(status_code=404, detail="Linked booking not found")
    complete_trip(db, link.booking, None, **body.model_dump(), source="public_magic_link")
    # Not re-resolved through the lifecycle check: a trip that ran past the TTL
    # under the ongoing-trip grace (F09-10) must still get its completion reply.
    db.refresh(link)
    return serialize_magic_link_bearer_payload(link)


@router.get("")
def list_bookings(
    status: Optional[str] = None,
    provider_id: Optional[int] = None,
    provider_type: Optional[str] = None,
    port: Optional[str] = None,
    date_from: Optional[datetime] = None,
    date_to: Optional[datetime] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if current_user.role not in {"superadmin", "aggregator", "crew"}:
        raise HTTPException(status_code=403, detail="Unauthorized to list bookings")

    bookings = list_bookings_for_user(
        db,
        current_user,
        status=status,
        provider_id=provider_id,
        provider_type=provider_type,
        port=port,
        date_from=date_from,
        date_to=date_to,
    )
    serialized = [serialize_booking(booking, viewer=current_user) for booking in bookings]
    return {"bookings": serialized, "total": len(serialized)}


@router.get("/metrics")
def booking_metrics(
    port_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if current_user.role != "superadmin":
        raise HTTPException(status_code=403, detail="Only super admins can view booking metrics")
    return get_dashboard_metrics(db, port_id=port_id)


@router.get("/{booking_id}")
def get_booking(
    booking_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    booking = get_booking_by_identifier(db, booking_id)

    if current_user.role == "crew":
        profile = current_user.crew_profile
        if not profile or booking.crew_id != profile.id:
            raise HTTPException(status_code=403, detail="Unauthorized")
    elif current_user.role == "aggregator":
        provider = current_user.aggregator_profile
        provider_id = booking.provider_id or booking.aggregator_id
        if not provider or provider_id != provider.id:
            raise HTTPException(status_code=403, detail="Unauthorized")
    elif current_user.role == "agent":
        if not _agent_may_view_booking(db, current_user.id, booking):
            raise HTTPException(status_code=403, detail="Unauthorized")
    elif current_user.role != "superadmin":
        raise HTTPException(status_code=403, detail="Unauthorized")

    return serialize_booking(booking, viewer=current_user)


@router.get("/{booking_id}/timeline")
def get_timeline(
    booking_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    booking = get_booking_by_identifier(db, booking_id)

    if current_user.role == "crew":
        profile = current_user.crew_profile
        if not profile or booking.crew_id != profile.id:
            raise HTTPException(status_code=403, detail="Unauthorized")
    elif current_user.role == "aggregator":
        provider = current_user.aggregator_profile
        provider_id = booking.provider_id or booking.aggregator_id
        if not provider or provider_id != provider.id:
            raise HTTPException(status_code=403, detail="Unauthorized")
    elif current_user.role == "agent":
        if not _agent_may_view_booking(db, current_user.id, booking):
            raise HTTPException(status_code=403, detail="Unauthorized")
    elif current_user.role == "driver":
        raise HTTPException(status_code=403, detail="Drivers should use driver endpoints")
    elif current_user.role != "superadmin":
        raise HTTPException(status_code=403, detail="Unauthorized")

    return {
        "booking_id": booking.booking_id,
        "timeline": get_booking_timeline(db, booking.id),
    }


@router.get("/{booking_id}/eligible-drivers")
def list_eligible_drivers(
    booking_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if current_user.role != "aggregator":
        raise HTTPException(status_code=403, detail="Only fleet providers can view eligible drivers")

    provider = current_user.aggregator_profile
    if not provider:
        raise HTTPException(status_code=404, detail="Fleet provider profile not found")

    booking = _get_booking_action_row(db, booking_id)
    provider_id = booking.provider_id or booking.aggregator_id
    if provider_id != provider.id:
        raise HTTPException(status_code=403, detail="Unauthorized")

    vehicle_type = (booking.vehicle_type or "").lower()
    drivers = page_all(
        db.query(Driver).filter(Driver.aggregator_id == provider.id),
        collection="routes_bookings.list_eligible_drivers.0",
        label="Eligible drivers",
    )
    eligible = []
    for driver in drivers:
        if (driver.status or "").lower() != "available":
            continue
        if not vehicle_category_matches(
            db,
            provider.operating_port_id,
            vehicle_type,
            booking.vehicle_name,
            driver.vehicle_type,
        ):
            continue
        eligible.append(driver)

    return [
        {
            "id": driver.id,
            "name": driver.name,
            "phone": driver.phone,
            "vehicle_number": driver.vehicle_number,
            "vehicle_type": driver.vehicle_type,
            "status": driver.status,
            "rating": driver.rating,
            "review_count": driver.review_count,
        }
        for driver in with_review_counts(db, eligible)
    ]


@router.post("/{booking_id}/accept")
def accept_booking_endpoint(
    booking_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    booking_db_id = _resolve_booking_db_id(db, booking_id)
    updated = accept_booking(db, SimpleNamespace(id=booking_db_id), current_user)
    return serialize_booking(updated)


@router.post("/{booking_id}/reject")
def reject_booking_endpoint(
    booking_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return decline_booking(db, booking_id, current_user)


@router.post("/{booking_id}/assign-driver")
def assign_driver_endpoint(
    booking_id: str,
    body: AssignDriverIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if current_user.role != "aggregator":
        raise HTTPException(status_code=403, detail="Only fleet providers can perform this action")

    provider = current_user.aggregator_profile
    if not provider:
        raise HTTPException(status_code=404, detail="Fleet provider profile not found")
    if (provider.status or "").lower() != "active":
        raise HTTPException(status_code=403, detail="Active provider profile required")

    booking = _lock_booking(db, get_booking_by_identifier(db, booking_id))
    assigned_provider_id = booking.provider_id or booking.aggregator_id
    if assigned_provider_id != provider.id:
        raise HTTPException(status_code=403, detail="Booking not assigned to your provider account")

    current_status = (booking.status or "").lower()
    already_assigned_driver_id = booking.assigned_driver_id or booking.driver_id
    if current_status == BookingStatus.DRIVER_ASSIGNED.value and already_assigned_driver_id == body.driver_id:
        # F09-08: a same-driver retry resumes from the committed assignment. It
        # returns the same token and keeps the stored itinerary (stops may
        # already be reached); it only creates the link if none was ever stored.
        existing = db.query(DriverMagicLink).filter(DriverMagicLink.booking_id == booking.id).first()
        magic_link = create_or_refresh_magic_link(
            db,
            booking=booking,
            aggregator_id=provider.id,
            itinerary_stops=existing.itinerary_stops if existing else body.itinerary_stops,
        )
        db.commit()
        return {
            "booking_id": booking_id,
            "message": "Driver already assigned",
            "magic_link": {
                "token": magic_link.token,
                "path": f"/magic-link/{magic_link.token}",
            },
        }

    assignable = {BookingStatus.PROVIDER_ACCEPTED.value, BookingStatus.DRIVER_ASSIGNED.value,
                  BookingStatus.DRIVER_ACCEPTED.value, BookingStatus.ARRIVED.value}
    if current_status not in assignable or booking.trip_started_at or booking.started_at:
        raise HTTPException(status_code=400, detail="A driver can be assigned only before the trip starts")

    # Row lock serialises with driver retirement, which locks the same row.
    driver = (
        db.query(Driver)
        .filter(Driver.id == body.driver_id, Driver.aggregator_id == provider.id)
        .with_for_update()
        .first()
    )
    if not driver:
        raise HTTPException(status_code=404, detail="Driver not found")
    if (driver.status or "").lower() != "available":
        raise HTTPException(status_code=400, detail="Driver is not available")

    vehicle_type = (booking.vehicle_type or "").lower()
    if not vehicle_category_matches(
        db,
        provider.operating_port_id,
        vehicle_type,
        booking.vehicle_name,
        driver.vehicle_type,
    ):
        raise HTTPException(status_code=400, detail="Driver vehicle category does not match booking")

    now = datetime.utcnow()
    updated_rows = (
        db.query(CabBooking)
        .filter(
            CabBooking.id == booking.id,
            func.lower(cast(CabBooking.status, String)).in_(assignable),
            CabBooking.provider_id == provider.id,
        )
        .update(
            {
                CabBooking.driver_id: driver.id,
                CabBooking.assigned_driver_id: driver.id,
                CabBooking.driver_name: driver.name,
                CabBooking.driver_phone: driver.phone,
                CabBooking.driver_plate: driver.vehicle_number,
                CabBooking.driver_assigned_at: now,
                CabBooking.status: BookingStatus.DRIVER_ASSIGNED,
            },
            synchronize_session=False,
        )
    )
    if updated_rows == 0:
        raise HTTPException(status_code=409, detail="Booking is no longer in accepted state")

    db.refresh(booking)
    if already_assigned_driver_id and already_assigned_driver_id != driver.id:
        from app.services.booking_service import _release_driver
        _release_driver(db, already_assigned_driver_id, booking.id)
    create_timeline_event(
        db,
        booking_db_id=booking.id,
        event_type=TimelineEventType.DRIVER_ASSIGNED,
        actor_id=provider.id,
        actor_type="provider",
        metadata={
            "previous_driver_id": already_assigned_driver_id,
            "driver_id": driver.id,
            "driver_name": driver.name,
            "vehicle_number": driver.vehicle_number,
        },
        event_time=now,
    )
    # F09-08: the driver binding and its link commit together. The trip
    # changed hands, so the previous driver's URL must stop working: rotating
    # the token is the revocation (booking_id is unique, one link per booking)
    # and clears OTP state so the new driver verifies for themselves.
    if already_assigned_driver_id and already_assigned_driver_id != driver.id:
        rotate_magic_link(db, booking, new_driver=True)
    magic_link = create_or_refresh_magic_link(
        db,
        booking=booking,
        aggregator_id=provider.id,
        itinerary_stops=body.itinerary_stops,
    )
    # F11-03: the crew notice commits with the assignment and is sent after
    # commit; a failed send never undoes the assignment. Same-driver retries
    # return earlier, so this queues once per real assignment.
    from app.services.booking_notices import add_notice, deliver
    add_notice(db, booking.id, "driver_assigned", "crew", booking.crew_id, "crew_driver_assigned",
               [booking.booking_id, driver.name, driver.vehicle_number, booking.pickup_address, driver.phone])
    db.commit()
    deliver(db, booking_id=booking.id)

    return {
        "booking_id": booking_id,
        "magic_link": {
            "token": magic_link.token,
            "path": f"/magic-link/{magic_link.token}",
        },
    }


@router.post("/{booking_id}/driver-accept")
def driver_accept_endpoint(
    booking_id: str,
    db: Session = Depends(get_db),
    current_driver: Driver = Depends(get_current_driver),
):
    booking = get_booking_by_identifier(db, booking_id)
    updated = driver_accept_booking(db, booking, current_driver)
    return serialize_booking(updated)


@router.post("/{booking_id}/start-trip")
def start_trip_endpoint(
    booking_id: str,
    body: VerifyMagicOtpIn,
    db: Session = Depends(get_db),
    current_driver: Driver = Depends(get_current_driver),
):
    booking = get_booking_by_identifier(db, booking_id)
    updated = start_trip(db, booking, current_driver, body.otp)
    return serialize_booking(updated)


@router.post("/{booking_id}/complete-trip")
def complete_trip_endpoint(
    booking_id: str,
    body: CompleteRideIn = CompleteRideIn(),
    db: Session = Depends(get_db),
    current_driver: Driver = Depends(get_current_driver),
):
    booking = get_booking_by_identifier(db, booking_id)
    updated = complete_trip(db, booking, current_driver, **body.model_dump())
    return serialize_booking(updated)


class MagicLinkReissueIn(BaseModel):
    reason: str = Field(min_length=10, max_length=2000)
    expected_driver_id: int = Field(gt=0)


@router.post("/{booking_id}/magic-link/reissue")
def reissue_booking_magic_link(
    booking_id: str,
    body: MagicLinkReissueIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Issue a new bearer scope with an attributable recovery record."""
    from app.db.models.aggregator_profile import AggregatorProfile
    from app.services.booking_service import ensure_provider_access, resolve_port

    reason = body.reason.strip()
    if len(reason) < 10:
        raise HTTPException(422, "Give a recovery reason of at least 10 characters.")
    if current_user.role not in {"aggregator", "superadmin"}:
        raise HTTPException(403, "Not authorized to reissue trip links")
    booking = get_booking_by_identifier(db, booking_id)
    # Match the public write lock order to avoid recovery/start deadlocks.
    db.query(DriverMagicLink).filter_by(booking_id=booking.id).with_for_update().first()
    booking = _lock_booking(db, booking)
    provider_id = booking.provider_id or booking.aggregator_id
    provider = db.get(AggregatorProfile, provider_id) if provider_id else None
    driver_id = booking.assigned_driver_id or booking.driver_id
    if driver_id != body.expected_driver_id:
        raise HTTPException(409, "The driver assignment changed. Reload the trip.")
    driver = db.get(Driver, driver_id) if driver_id else None
    if provider is None or driver is None or driver.aggregator_id != provider.id:
        raise HTTPException(409, "A current provider and driver assignment are required.")
    ongoing = booking.status in {BookingStatus.ON_TRIP, BookingStatus.IN_PROGRESS}
    prestart = booking.status in {BookingStatus.DRIVER_ASSIGNED, BookingStatus.DRIVER_ACCEPTED, BookingStatus.ARRIVED}
    if not ongoing and not prestart:
        raise HTTPException(409, "This trip cannot receive a new link.")
    if current_user.role == "aggregator":
        ensure_provider_access(booking, current_user)
        port = resolve_port(db, booking.port)
        if (provider.status or "").lower() != "active" or not port or provider.operating_port_id != port.id:
            raise HTTPException(403, "An active provider assigned to this trip port is required.")
    elif (provider.status or "").lower() == "active" or not ongoing or not (booking.trip_started_at or booking.started_at):
        raise HTTPException(403, "Central recovery requires an already started trip with an inactive provider.")
    link = rotate_magic_link(db, booking)
    if link is None:
        link = create_or_refresh_magic_link(db, booking, provider.id)
    db.add(BookingTimeline(
        booking_id=booking.id, event_type="MAGIC_LINK_REISSUED",
        actor_id=current_user.id, actor_type=current_user.role,
        event_metadata={"reason": reason, "driver_id": driver_id, "provider_id": provider.id},
        event_time=datetime.now(timezone.utc),
    ))
    db.commit()
    return {"booking_id": booking.booking_id,
            "magic_link": {"token": link.token, "path": f"/magic-link/{link.token}"}}
