import os
import secrets
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.db.models.cab_booking import CabBooking
from app.db.models.driver_magic_link import DriverMagicLink, DriverMagicLinkReachEvent
from app.services import trip_checkpoints


_STOP_SPLIT_REGEX = re.compile(r"\s*(?:->|→)\s*")


def _split_compound_stop_parts(name: str, address: str) -> List[str]:
    source = name if re.search(r"->|→", name) else address if re.search(r"->|→", address) else ""
    if not source:
        return []
    return [part.strip() for part in _STOP_SPLIT_REGEX.split(source) if part and part.strip()]


def _default_itinerary_stops(booking: CabBooking) -> List[Dict[str, Any]]:
    return visible_stops(getattr(booking, "trip_type", None), _booked_stops(booking))


def visible_stops(trip_type: Optional[str], stops: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """Book a Cab has no destination: the cab stays with the crew and comes back.

    Older links saved a Drop stop anyway. It is only left out of what people see;
    the saved itinerary and every recorded event stay as they are.
    """
    return [stop for stop in stops or []
            if trip_type != "book_a_cab" or not isinstance(stop, dict)
            or "drop" not in (str(stop.get("type") or "").strip().lower(), str(stop.get("id") or "").strip().lower())]


def _to_port(booking: CabBooking) -> bool:
    """Whether this is only the ride back to the port. Older rows carry no direction:
    the form always asked for a planned return except on that ride."""
    if getattr(booking, "trip_type", None) != "coordinated_transfer":
        return False
    direction = (getattr(booking, "quote_snapshot", None) or {}).get("transfer_direction")
    return direction == "return_to_port" or (direction is None and not booking.planned_return_time)


def port_end_stop(booking: CabBooking) -> Dict[str, Any]:
    """A trip starts at the port and ends where it began, except the ride back, which ends at its drop."""
    end = "drop" if _to_port(booking) else "pickup"
    return {
        "id": "trip_end",
        "name": "Trip End (Port)",
        "address": getattr(booking, f"{end}_address"),
        "lat": getattr(booking, f"{end}_lat"),
        "lng": getattr(booking, f"{end}_lng"),
        "type": "trip_end",
    }


def _booked_stops(booking: CabBooking) -> List[Dict[str, Any]]:
    return [
        {
            "id": "pickup",
            "name": "Pickup",
            "address": booking.pickup_address,
            "lat": booking.pickup_lat,
            "lng": booking.pickup_lng,
            "type": "pickup",
        },
        {
            "id": "drop",
            "name": "Drop",
            "address": booking.drop_address,
            "lat": booking.drop_lat,
            "lng": booking.drop_lng,
            "type": "drop",
        },
        port_end_stop(booking),
    ]


def vessel_class(booking: CabBooking) -> Optional[str]:
    """The class recorded on the booking's own port call, or None when nobody has recorded it."""
    return getattr(getattr(booking, "vessel_call", None), "vessel_classification", None)


def _normalize_itinerary_stops(
    booking: CabBooking,
    itinerary_stops: Optional[List[Dict[str, Any]]],
) -> List[Dict[str, Any]]:
    """Clean stops plus the trip's immigration checkpoints, which are fixed once the trip starts.

    A trip already under way keeps the checkpoints it started with, so one that
    began before checkpoints existed is never asked to record times it missed.
    """
    if getattr(booking, "trip_started_at", None) or getattr(booking, "started_at", None):
        return _clean_stops(booking, itinerary_stops)
    stops = _clean_stops(booking, [stop for stop in itinerary_stops or []
                                   if isinstance(stop, dict) and not trip_checkpoints.is_checkpoint(stop)])
    transfer, to_port = getattr(booking, "trip_type", None) == "coordinated_transfer", _to_port(booking)
    # A transfer with a planned return comes back in the same cab.
    for code in trip_checkpoints.codes(
            vessel_class(booking), outbound=not to_port,
            inbound=not transfer or to_port or bool(booking.planned_return_time)):
        if code in (trip_checkpoints.OUT_REACHED, trip_checkpoints.OUT_DONE):
            before = 1 + (code == trip_checkpoints.OUT_DONE)
        else:
            last = ("drop", "trip_end") if to_port else ("trip_end",)
            before = next(i for i, stop in enumerate(stops) if stop["type"] in last or stop["id"] == "trip_end")
        stops.insert(before, trip_checkpoints.stop(code))
    return stops


def _clean_stops(
    booking: CabBooking,
    itinerary_stops: Optional[List[Dict[str, Any]]],
) -> List[Dict[str, Any]]:
    if not itinerary_stops:
        return _default_itinerary_stops(booking)

    normalized: List[Dict[str, Any]] = []
    used_ids: set[str] = set()
    for idx, stop in enumerate(itinerary_stops):
        if not isinstance(stop, dict):
            continue
        stop_name = str(stop.get("name") or stop.get("address") or f"Stop {idx + 1}").strip()
        stop_address = str(stop.get("address") or "").strip() or None
        stop_type = str(stop.get("type") or "facility").strip().lower()
        stop_id = str(stop.get("id") or f"stop_{idx + 1}").strip() or f"stop_{idx + 1}"

        # Kept only on stops a driver added, with the driver's answer to "Is this a welfare facility?".
        answer = {key: stop[key] for key in ("is_welfare_facility", "facility_id") if key in stop}
        split_parts = [] if answer else _split_compound_stop_parts(stop_name, stop_address or "")
        if len(split_parts) > 1:
            for part_idx, part in enumerate(split_parts):
                split_id = f"{stop_id}__{part_idx + 1}"
                while split_id in used_ids:
                    split_id = f"{split_id}_x"
                used_ids.add(split_id)
                normalized.append(
                    {
                        "id": split_id,
                        "name": part,
                        "address": part,
                        "lat": stop.get("lat"),
                        "lng": stop.get("lng"),
                        "type": "facility" if stop_type in ("drop", "waypoint") else stop_type,
                    }
                )
            continue

        while stop_id in used_ids:
            stop_id = f"{stop_id}_x"
        used_ids.add(stop_id)
        normalized.append(
            {
                "id": stop_id,
                "name": stop_name,
                "address": stop_address,
                "lat": stop.get("lat"),
                "lng": stop.get("lng"),
                "type": stop_type,
                **answer,
            }
        )

    if not normalized:
        return _default_itinerary_stops(booking)

    has_pickup = any(str(stop.get("type") or "").strip().lower() == "pickup" for stop in normalized)
    if not has_pickup:
        normalized.insert(
            0,
            {
                "id": "pickup",
                "name": "Pickup",
                "address": booking.pickup_address,
                "lat": booking.pickup_lat,
                "lng": booking.pickup_lng,
                "type": "pickup",
            },
        )

    has_trip_end = any(
        str(stop.get("type") or "").strip().lower() == "trip_end"
        or str(stop.get("id") or "").strip().lower() == "trip_end"
        for stop in normalized
    )
    if not has_trip_end:
        normalized.append(port_end_stop(booking))

    return normalized



# How long a driver trip link stays usable. A link covers one trip, including a
# trip scheduled a day or two ahead, so three days is generous rather than
# tight. Configurable because the right answer is operational, not structural.
MAGIC_LINK_TTL_HOURS = int(os.getenv("MAGIC_LINK_TTL_HOURS", "72"))
# F09-10: a started trip keeps its link past the TTL until it ends, but never
# longer than this many hours after the trip started.
MAGIC_LINK_ONGOING_TRIP_MAX_HOURS = int(os.getenv("MAGIC_LINK_ONGOING_TRIP_MAX_HOURS", "24"))
_ONGOING_TRIP_STATUSES = {"on_trip", "in_progress"}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def link_expires_at(magic_link: DriverMagicLink) -> datetime:
    """When this link stops working.

    A null `expires_at` is not "never". Links created before expiry existed
    carry one, and treating those as immortal would leave exactly the holders
    the audit was about. They fall back to creation plus the TTL, so the policy
    reaches them without rewriting a row.
    """
    explicit = _aware(magic_link.expires_at)
    if explicit is not None:
        return explicit
    created = _aware(magic_link.created_at) or _utc_now()
    return created + timedelta(hours=MAGIC_LINK_TTL_HOURS)


def _ongoing_trip_grace(magic_link: DriverMagicLink) -> bool:
    """True while the link's trip is started, not ended, and inside the bound."""
    booking = getattr(magic_link, "booking", None)
    started = _aware(getattr(booking, "trip_started_at", None))
    if booking is None or started is None:
        return False
    status = str(getattr(booking.status, "value", booking.status)).lower()
    return status in _ONGOING_TRIP_STATUSES and _utc_now() < started + timedelta(
        hours=MAGIC_LINK_ONGOING_TRIP_MAX_HOURS
    )


def assert_link_usable(magic_link: DriverMagicLink) -> None:
    """Expiry and revocation, checked on every read and every write.

    Raised as 410 Gone rather than 404: the link existed and is finished, and a
    driver holding a dead URL should be told that rather than left guessing
    whether they mistyped it. It leaks nothing a 404 would not — the token had
    to be correct to get this far.
    """
    if _aware(magic_link.revoked_at) is not None:
        raise HTTPException(
            status_code=410,
            detail="This trip link has been revoked. Ask the provider for a new one.",
        )
    if _utc_now() >= link_expires_at(magic_link) and not _ongoing_trip_grace(magic_link):
        raise HTTPException(
            status_code=410,
            detail="This trip link has expired. Ask the provider for a new one.",
        )


def revoke_magic_link(db: Session, booking: CabBooking) -> Optional[DriverMagicLink]:
    """Kill a link without replacing it."""
    magic_link = (
        db.query(DriverMagicLink)
        .filter(DriverMagicLink.booking_id == booking.id)
        .first()
    )
    if magic_link is None or magic_link.revoked_at is not None:
        return magic_link
    magic_link.revoked_at = _utc_now()
    db.commit()
    db.refresh(magic_link)
    return magic_link


def rotate_magic_link(db: Session, booking: CabBooking, *, new_driver: bool = False) -> Optional[DriverMagicLink]:
    """Reset authorization when the trip changes hands.

    `booking_id` is unique, so there is one link per booking and rotation
    replaces its token in place. The previous driver's URL then resolves to
    nothing, which is the revocation. OTP state is cleared with it, so the new
    holder verifies for themselves rather than inheriting a verified session.
    """
    # The fare timer starts at the arrival of the driver who does the trip. A new
    # link for the same driver keeps the arrival already recorded.
    restart = new_driver and not (booking.trip_started_at or booking.started_at)
    if restart:
        booking.arrived_at = None
    magic_link = (
        db.query(DriverMagicLink)
        .filter(DriverMagicLink.booking_id == booking.id)
        .first()
    )
    if magic_link is None:
        return None
    if restart:
        magic_link.reach_events = []
    magic_link.token = secrets.token_urlsafe(24)
    magic_link.otp_verified_at = None
    magic_link.otp_failed_attempts = 0
    magic_link.otp_last_attempt_at = None
    magic_link.otp_locked_until = None
    magic_link.revoked_at = None
    magic_link.expires_at = _utc_now() + timedelta(hours=MAGIC_LINK_TTL_HOURS)
    # F09-08: flushed, not committed, so the caller commits it together with
    # the driver assignment it belongs to.
    db.flush()
    return magic_link


def create_or_refresh_magic_link(
    db: Session,
    booking: CabBooking,
    aggregator_id: Optional[int],
    itinerary_stops: Optional[List[Dict[str, Any]]] = None,
) -> DriverMagicLink:
    stops = _normalize_itinerary_stops(booking, visible_stops(getattr(booking, "trip_type", None), itinerary_stops))

    # Serialize creation per booking before generating/resetting anything. The
    # unique constraint remains the final boundary for old/non-Postgres DBs.
    bind = db.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        from sqlalchemy import text

        db.execute(
            text("SELECT pg_advisory_xact_lock(:lock_key)"),
            {"lock_key": int(booking.id)},
        )
    magic_link = (
        db.query(DriverMagicLink)
        .filter(DriverMagicLink.booking_id == booking.id)
        .first()
    )
    if magic_link:
        # Idempotent retries return the original URL. Rotating its token would
        # invalidate a link the driver may already have open.
        if magic_link.created_by_aggregator_id is None:
            magic_link.created_by_aggregator_id = aggregator_id
        magic_link.itinerary_stops = stops
        # Assignment retries retain the original expiry. Only an explicitly
        # authorized replacement may issue a fresh lifetime.
        db.flush()
        return magic_link

    # F09-08: no commit here. The caller commits the link in the same
    # transaction as the assignment; a savepoint keeps a lost insert race from
    # rolling the caller's work back.
    magic_link = DriverMagicLink(
        booking_id=booking.id,
        token=secrets.token_urlsafe(24),
        created_by_aggregator_id=aggregator_id,
        itinerary_stops=stops,
        expires_at=_utc_now() + timedelta(hours=MAGIC_LINK_TTL_HOURS),
    )
    try:
        with db.begin_nested():
            db.add(magic_link)
    except IntegrityError:
        magic_link = (
            db.query(DriverMagicLink)
            .filter(DriverMagicLink.booking_id == booking.id)
            .first()
        )
        if magic_link is None:
            raise
        magic_link.itinerary_stops = stops
        if magic_link.created_by_aggregator_id is None:
            magic_link.created_by_aggregator_id = aggregator_id
        db.flush()
    return magic_link


def get_magic_link_by_token(db: Session, token: str) -> DriverMagicLink:
    magic_link = (
        db.query(DriverMagicLink)
        .options(
            joinedload(DriverMagicLink.booking).joinedload(CabBooking.crew),
            joinedload(DriverMagicLink.booking).joinedload(CabBooking.assigned_driver),
            joinedload(DriverMagicLink.booking).joinedload(CabBooking.aggregator),
            joinedload(DriverMagicLink.reach_events),
        )
        .filter(DriverMagicLink.token == token)
        .first()
    )
    if not magic_link:
        raise HTTPException(status_code=404, detail="Magic link not found")
    # Every public read and write resolves the token through here, so this is
    # the one place expiry and revocation have to hold.
    assert_link_usable(magic_link)

    # Backfill older links that stored clubbed stop strings so each stop can
    # be marked independently with a real stop id.
    if magic_link.booking:
        normalized = _normalize_itinerary_stops(
            magic_link.booking,
            magic_link.itinerary_stops,
        )
        if normalized != (magic_link.itinerary_stops or []):
            magic_link.itinerary_stops = normalized
            db.commit()
            db.refresh(magic_link)

    return magic_link


def _stop_reach_lookup(magic_link: DriverMagicLink) -> Dict[str, DriverMagicLinkReachEvent]:
    lookup: Dict[str, DriverMagicLinkReachEvent] = {}
    for event in magic_link.reach_events or []:
        if event.stop_id not in lookup:
            lookup[event.stop_id] = event
    return lookup


def serialize_magic_link_public_payload(magic_link: DriverMagicLink) -> Dict[str, Any]:
    from app.services.booking_service import _booking_port_timezone, fare_breakdown

    booking = magic_link.booking
    if not booking:
        raise HTTPException(status_code=404, detail="Linked booking not found")

    def enum_or_value(value: Any) -> Any:
        """Serialize both current SQLAlchemy enums and legacy string rows."""
        return getattr(value, "value", value) if value is not None else None

    reached_by_stop = _stop_reach_lookup(magic_link)
    itinerary = []
    trip_type = getattr(booking, "trip_type", None)
    for stop in visible_stops(trip_type, magic_link.itinerary_stops):
        stop_id = str(stop.get("id") or "")
        reached_event = reached_by_stop.get(stop_id)
        itinerary.append(
            {
                "id": stop_id,
                "name": stop.get("name"),
                "address": stop.get("address"),
                "lat": stop.get("lat"),
                "lng": stop.get("lng"),
                "type": stop.get("type"),
                "is_welfare_facility": stop.get("is_welfare_facility"),
                "reached": reached_event is not None,
                "reached_at": reached_event.reached_at if reached_event else None,
                "reached_location": {
                    "lat": reached_event.latitude,
                    "lng": reached_event.longitude,
                }
                if reached_event
                else None,
            }
        )

    return {
        "booking_id": booking.booking_id,
        "trip_type": trip_type,
        "booking_status": enum_or_value(booking.status),
        "otp_verified": magic_link.otp_verified_at is not None,
        # TZ-01: the booking port's own zone (additive; withheld before OTP with the rest).
        "port_timezone": _booking_port_timezone(booking),
        "planned_return_time": getattr(booking, "planned_return_time", None),
        "vessel_class_missing": vessel_class(booking) is None,
        "fare": {
            "estimated_price": float(booking.estimated_price) if booking.estimated_price else None,
            # PD-05 Final Fare to Collect, set once at the first port return.
            "final_fare": float(booking.final_fare) if getattr(booking, "final_fare", None) is not None else None,
            "breakdown": fare_breakdown(booking),
            "distance_km": float(booking.distance_km) if booking.distance_km else None,
            "vehicle_type": enum_or_value(booking.vehicle_type),
            "vehicle_name": booking.vehicle_name,
            "ride_type": enum_or_value(booking.ride_type),
            "num_passengers": booking.num_passengers,
        },
        "crew": {
            "name": booking.crew.full_name if booking.crew else None,
            # The opaque per-assignment reference, so a driver can confirm the
            # passenger without being handed the passport number the legacy
            # hp_id embeds. Empty for a booking with no assignment, or one whose
            # assignment predates the reference.
            "reference": (
                booking.crew_assignment.public_ref
                if booking.crew_assignment
                else None
            ),
            "vessel": (
                booking.vessel_call.vessel_name if booking.vessel_call else None
            ),
        },
        "aggregator": {
            "name": booking.aggregator_name,
        },
        "driver": {
            "name": booking.driver_name,
            "phone": booking.driver_phone,
            "vehicle": booking.driver_plate,
        },
        "pickup": {
            "address": booking.pickup_address,
            "lat": booking.pickup_lat,
            "lng": booking.pickup_lng,
        },
        "drop": {
            "address": booking.drop_address,
            "lat": booking.drop_lat,
            "lng": booking.drop_lng,
        },
        "itinerary": itinerary,
        "events": [
            {
                "id": event.id,
                "stop_id": event.stop_id,
                "stop_name": event.stop_name,
                "latitude": event.latitude,
                "longitude": event.longitude,
                "notes": event.notes,
                "reached_at": event.reached_at,
            }
            for event in (magic_link.reach_events or [])
        ],
    }


def serialize_magic_link_bearer_payload(magic_link: DriverMagicLink) -> Dict[str, Any]:
    """Before crew OTP verification the bearer sees only the pickup stop.

    The driver records arrival there before the crew hand over the OTP (owner
    decision, 25 Dec 2026). Trip identifiers, people, other stops and fares
    follow after verification. Staff views use the full payload directly.
    """
    full = serialize_magic_link_public_payload(magic_link)
    if full["otp_verified"]:
        return full
    return {
        "otp_verified": False,
        "status": "verification_required",
        "branding": "HeyPorts",
        "description": "Secure driver trip access",
        "instruction": "Enter the crew-provided OTP to view this trip.",
        "port_timezone": full["port_timezone"],
        "pickup_stop": next(
            ({key: stop[key] for key in ("id", "name", "address", "reached", "reached_at")}
             for stop in full["itinerary"] if str(stop["type"] or "").strip().lower() == "pickup"), None),
    }


def reached_stop_ids(db: Session, magic_link: DriverMagicLink) -> set:
    return {row.stop_id for row in db.query(DriverMagicLinkReachEvent.stop_id).filter_by(magic_link_id=magic_link.id)}


def mark_stop_reached(
    db: Session,
    magic_link: DriverMagicLink,
    stop_id: str,
    latitude: float,
    longitude: float,
    notes: Optional[str] = None,
    on_new_event=None,
    commit: bool = True,
) -> Tuple[DriverMagicLinkReachEvent, bool]:
    matching_stop = None
    for stop in magic_link.itinerary_stops or []:
        if str(stop.get("id")) == stop_id:
            matching_stop = stop
            break

    if not matching_stop:
        raise HTTPException(status_code=404, detail="Stop not found in itinerary")

    existing_event = (
        db.query(DriverMagicLinkReachEvent)
        .filter(
            DriverMagicLinkReachEvent.magic_link_id == magic_link.id,
            DriverMagicLinkReachEvent.stop_id == stop_id,
        )
        .first()
    )
    if existing_event:
        return existing_event, False
    trip_checkpoints.require_order(magic_link.itinerary_stops, stop_id, reached_stop_ids(db, magic_link))

    event = DriverMagicLinkReachEvent(
        magic_link_id=magic_link.id,
        stop_id=stop_id,
        stop_name=str(matching_stop.get("name") or stop_id),
        latitude=latitude,
        longitude=longitude,
        notes=notes,
    )
    db.add(event)
    if on_new_event:
        on_new_event()  # F11-03: rows added here commit (or roll back) with the event
    try:
        if commit:
            db.commit()
        else:
            db.flush()
    except IntegrityError:
        # A concurrent retry may have inserted the same stop after the lookup.
        # The database constraint is the final idempotency boundary.
        db.rollback()
        existing_event = (
            db.query(DriverMagicLinkReachEvent)
            .filter(
                DriverMagicLinkReachEvent.magic_link_id == magic_link.id,
                DriverMagicLinkReachEvent.stop_id == stop_id,
            )
            .first()
        )
        if existing_event:
            return existing_event, False
        raise
    db.refresh(event)
    return event, True


def add_stop_to_magic_link(
    db: Session,
    magic_link: DriverMagicLink,
    *,
    name: str,
    address: Optional[str] = None,
    latitude: Optional[float] = None,
    longitude: Optional[float] = None,
    is_welfare_facility: bool,
) -> DriverMagicLink:
    trip_checkpoints.require_open_for_stops(reached_stop_ids(db, magic_link))
    existing = _normalize_itinerary_stops(magic_link.booking, magic_link.itinerary_stops)
    used = {str(stop.get("id")) for stop in existing}
    stop_id = next(f"stop_{n}" for n in range(len(existing) + 1, len(existing) + 1000) if f"stop_{n}" not in used)
    new_stop = {
        "id": stop_id,
        "name": name.strip(),
        "address": (address or "").strip() or None,
        "lat": latitude,
        "lng": longitude,
        "type": "facility" if is_welfare_facility else "waypoint",
        "is_welfare_facility": is_welfare_facility,
    }
    if is_welfare_facility:
        new_stop["facility_id"] = trip_checkpoints.known_facility_id(db, magic_link.booking.port_id, name)
    # Inbound immigration and the final port return stay last (F09-09).
    end = next((i for i, stop in enumerate(existing)
                if stop.get("id") == trip_checkpoints.IN_REACHED or str(stop.get("type") or "").lower() == "trip_end"),
               len(existing))
    existing.insert(end, new_stop)
    magic_link.itinerary_stops = _normalize_itinerary_stops(magic_link.booking, existing)
    db.commit()
    db.refresh(magic_link)
    return magic_link
