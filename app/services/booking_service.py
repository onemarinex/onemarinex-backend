import logging
import math
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import and_, or_, false, func, cast, String
from sqlalchemy.orm import Session, joinedload

from app.db.models.aggregator_profile import AggregatorProfile
from app.db.models.booking_timeline import BookingTimeline, TimelineEventType
from app.db.models.cab_booking import BookingStatus, CabBooking, RideType, VehicleType
from app.db.models.crew_profile import CrewProfile
from app.db.models.driver import RETIRED, Driver, driver_on_duty
from app.db.models.driver_magic_link import DriverMagicLink, DriverMagicLinkReachEvent
from app.db.models.port import Port
from app.db.models.pricing_controls import PricingVehicleCategory
from app.db.models.user import User
from app.services.booking_notices import add_notice, deliver
from app.services.timeline_service import create_timeline_event

logger = logging.getLogger(__name__)


RIDE_TYPE_TO_PROVIDER_TYPE = {
    RideType.FLEXIBLE_RIDE: "partnered_driver",
    RideType.GUARANTEED_COORDINATED_RIDE: "aggregator",
}

# Support legacy/plural provider_type values found across environments.
RIDE_TYPE_PROVIDER_TYPE_ALIASES = {
    RideType.FLEXIBLE_RIDE: ["partnered_driver", "partner_drivers", "partner_driver"],
    RideType.GUARANTEED_COORDINATED_RIDE: ["aggregator", "aggregators"],
}

RIDE_TYPE_LABELS = {
    RideType.FLEXIBLE_RIDE: "Flexible Ride",
    RideType.GUARANTEED_COORDINATED_RIDE: "Guaranteed Coordinated Ride",
}

# These services are named by what was booked; transfers by who drives them.
TRIP_TYPE_LABELS = {"book_a_cab": "Book a Cab", "package_trip": "Shore Leave Package"}

STATUS_LABELS = {
    BookingStatus.PENDING_PROVIDER_RESPONSE: "Pending Provider Response",
    BookingStatus.PROVIDER_ACCEPTED: "Provider Accepted",
    BookingStatus.PROVIDER_REJECTED: "Provider Rejected",
    BookingStatus.SERVICE_UNAVAILABLE: "Service Unavailable",
    BookingStatus.DRIVER_ASSIGNED: "Driver Assigned",
    BookingStatus.DRIVER_ACCEPTED: "Driver Accepted",
    BookingStatus.ON_TRIP: "On Trip",
    BookingStatus.COMPLETED: "Completed",
    BookingStatus.CANCELLED: "Cancelled",
}


def resolve_port(db: Session, port_value: Optional[str]) -> Optional[Port]:
    if not port_value:
        return None
    normalized = port_value.strip()
    if not normalized:
        return None
    if normalized.isdigit():
        return db.query(Port).filter(Port.id == int(normalized)).first()

    alias = normalized.lower()
    alias = alias[5:] if alias.startswith("port_") else alias
    alias = alias.replace("_", " ").strip()
    compact_alias = alias.replace(" ", "")

    return (
        db.query(Port)
        .filter(
            or_(
                Port.name.ilike(normalized),
                Port.code.ilike(normalized),
                Port.name.ilike(f"%{alias}%"),
                Port.code.ilike(f"%{alias}%"),
                func.replace(func.lower(Port.name), " ", "").ilike(f"%{compact_alias}%"),
                func.replace(func.lower(Port.code), " ", "").ilike(f"%{compact_alias}%"),
            )
        )
        .first()
    )


def provider_documents_valid(documents: Optional[Any]) -> bool:
    if not documents:
        return False
    if isinstance(documents, list):
        if not documents:
            return False
        return all(
            (doc.get("status") or doc.get("verification_status") or "valid").lower()
            in {"valid", "approved", "verified", "active"}
            for doc in documents
            if isinstance(doc, dict)
        )
    if isinstance(documents, dict):
        status = (documents.get("status") or documents.get("verification_status") or "valid").lower()
        return status in {"valid", "approved", "verified", "active"}
    return True


VEHICLE_CATEGORY_ALIASES = {
    "ac": {"ac", "cab", "car", "sedan", "hatchback", "mini", "standard", "economy"},
    "premium": {"premium", "premium_ac", "executive", "luxury"},
    "xl": {"xl", "suv", "van", "traveller", "tempo", "muv", "six_seater"},
}


def normalize_vehicle_category(value: Optional[str]) -> str:
    normalized = (value or "").strip().lower().replace(" ", "_").replace("-", "_")
    if not normalized:
        return ""
    for category, aliases in VEHICLE_CATEGORY_ALIASES.items():
        if normalized == category or normalized in aliases:
            return category
        if any(alias in normalized for alias in aliases):
            return category
    return normalized


def vehicle_category_matches(
    db: Session,
    port_id: int,
    requested_vehicle_type: str,
    requested_vehicle_name: str,
    driver_vehicle_type: Optional[str],
) -> bool:
    if not driver_vehicle_type:
        return False

    requested_normalized = normalize_vehicle_category(requested_vehicle_type)
    driver_normalized = normalize_vehicle_category(driver_vehicle_type)
    if requested_normalized and requested_normalized == driver_normalized:
        return True

    categories = (
        db.query(PricingVehicleCategory)
        .filter(
            PricingVehicleCategory.port_id == port_id,
            PricingVehicleCategory.is_active == True,
        )
        .all()
    )
    if not categories:
        return requested_normalized == driver_normalized

    requested_label = f"{requested_vehicle_type} {requested_vehicle_name}".lower()
    requested_category = None
    for category in categories:
        if category.code.lower() in requested_label or category.name.lower() in requested_label:
            requested_category = category
            break
    if not requested_category:
        for category in categories:
            if requested_vehicle_type.lower() in (category.code or "").lower():
                requested_category = category
                break

    if not requested_category:
        return requested_normalized == driver_normalized

    driver_normalized = (driver_vehicle_type or "").lower()
    return (
        requested_category.name.lower() == driver_normalized
        or requested_category.code.lower() == driver_normalized
        or requested_category.name.lower() in driver_normalized
        or requested_category.code.lower() in driver_normalized
    )


def provider_has_matching_drivers(
    db: Session,
    provider: AggregatorProfile,
    vehicle_type: str,
    vehicle_name: str,
) -> bool:
    active_drivers = [
        driver
        for driver in (provider.drivers or [])
        if driver_on_duty(driver)
    ]
    if not active_drivers:
        return False
    return any(
        vehicle_category_matches(
            db,
            provider.operating_port_id,
            vehicle_type,
            vehicle_name,
            driver.vehicle_type,
        )
        for driver in active_drivers
    )


def get_eligible_providers_for_ride(
    db: Session,
    ride_type: RideType,
    port_value: Optional[str],
    vehicle_type: str,
    vehicle_name: str,
) -> List[AggregatorProfile]:
    port = resolve_port(db, port_value)
    if not port:
        return []

    provider_types = RIDE_TYPE_PROVIDER_TYPE_ALIASES.get(
        ride_type,
        [RIDE_TYPE_TO_PROVIDER_TYPE[ride_type]],
    )
    providers = (
        db.query(AggregatorProfile)
        .options(joinedload(AggregatorProfile.drivers))
        .filter(
            AggregatorProfile.operating_port_id == port.id,
            AggregatorProfile.provider_type.in_(provider_types),
            func.lower(func.coalesce(AggregatorProfile.status, "")) == "active",
            AggregatorProfile.crew_requests_enabled.is_(True),
        )
        .all()
    )

    return [
        provider
        for provider in providers
        if provider_has_matching_drivers(db, provider, vehicle_type, vehicle_name)
    ]



def original_offer_ids(db: Session, booking_id: int) -> set:
    """Only the recipients in the first recorded broadcast received this offer."""
    event = (db.query(BookingTimeline)
             .filter_by(booking_id=booking_id, event_type=TimelineEventType.PROVIDER_NOTIFIED.value)
             .order_by(BookingTimeline.id).first())
    metadata = event.event_metadata if event else None
    ids = metadata.get("eligible_provider_ids") if isinstance(metadata, dict) else None
    return {i for i in ids if type(i) is int} if isinstance(ids, list) else set()


def is_provider_eligible_for_booking(
    db: Session,
    booking: CabBooking,
    provider: AggregatorProfile,
) -> bool:
    if not booking.ride_type or provider.id not in original_offer_ids(db, booking.id):
        return False

    provider_types = RIDE_TYPE_PROVIDER_TYPE_ALIASES.get(
        booking.ride_type,
        [RIDE_TYPE_TO_PROVIDER_TYPE[booking.ride_type]],
    )
    if (provider.provider_type or "") not in provider_types:
        return False

    if (provider.status or "").strip().lower() != "active" or not provider.crew_requests_enabled:
        return False

    port = resolve_port(db, booking.port)
    if not port or provider.operating_port_id != port.id:
        return False

    provider_with_drivers = (
        db.query(AggregatorProfile)
        .options(joinedload(AggregatorProfile.drivers))
        .filter(AggregatorProfile.id == provider.id)
        .first()
    )
    if not provider_with_drivers:
        return False

    vehicle_type = booking.vehicle_type.value if booking.vehicle_type else ""
    return provider_has_matching_drivers(
        db,
        provider_with_drivers,
        vehicle_type,
        booking.vehicle_name,
    )


def is_ride_type_available(
    db: Session,
    ride_type: RideType,
    port_value: Optional[str],
    vehicle_type: str = "ac",
    vehicle_name: str = "Cab AC",
) -> bool:
    return bool(
        get_eligible_providers_for_ride(
            db,
            ride_type,
            port_value,
            vehicle_type,
            vehicle_name,
        )
    )


def get_ride_availability(db: Session, port_value: Optional[str]) -> Dict[str, Any]:
    flexible_available = is_ride_type_available(
        db, RideType.FLEXIBLE_RIDE, port_value
    )
    guaranteed_available = is_ride_type_available(
        db, RideType.GUARANTEED_COORDINATED_RIDE, port_value
    )

    available_rides = []
    if flexible_available:
        available_rides.append(
            {
                "ride_type": RideType.FLEXIBLE_RIDE.value,
                "label": RIDE_TYPE_LABELS[RideType.FLEXIBLE_RIDE],
                "description": "HeyPorts partnered drivers",
            }
        )
    if guaranteed_available:
        available_rides.append(
            {
                "ride_type": RideType.GUARANTEED_COORDINATED_RIDE.value,
                "label": RIDE_TYPE_LABELS[RideType.GUARANTEED_COORDINATED_RIDE],
                "description": "Cab aggregators",
            }
        )

    return {
        "flexible_ride_available": flexible_available,
        "guaranteed_ride_available": guaranteed_available,
        "available_rides": available_rides,
        "message": None
        if available_rides
        else "No rides available currently",
    }


def find_provider_for_ride(
    db: Session,
    ride_type: RideType,
    port_value: Optional[str],
    vehicle_type: str,
    vehicle_name: str,
) -> AggregatorProfile:
    providers = get_eligible_providers_for_ride(
        db,
        ride_type,
        port_value,
        vehicle_type,
        vehicle_name,
    )
    if not providers:
        port = resolve_port(db, port_value)
        if not port:
            raise HTTPException(status_code=400, detail="Port not found for booking")
        raise HTTPException(
            status_code=400,
            detail=(
                f"No active provider available for {RIDE_TYPE_LABELS[ride_type]}"
                f" at port '{port.name}'"
            ),
        )

    return providers[0]


def get_booking_by_identifier(db: Session, booking_identifier: str) -> CabBooking:
    query = db.query(CabBooking).options(
        # crew.user is loaded eagerly because serialize_booking reads the crew's
        # mobile number from it — lazy-loading would be a query per booking.
        joinedload(CabBooking.crew).joinedload(CrewProfile.user),
        joinedload(CabBooking.provider),
        joinedload(CabBooking.assigned_driver),
    )
    if booking_identifier.isdigit():
        booking = query.filter(CabBooking.id == int(booking_identifier)).first()
    else:
        booking = query.filter(CabBooking.booking_id == booking_identifier).first()
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")
    return booking


def _booking_port_timezone(booking: CabBooking) -> Optional[str]:
    snapshot = getattr(booking, "quote_snapshot", None) or {}
    call_zone = None
    if not isinstance(snapshot, dict) or "port_timezone" not in snapshot:
        call = getattr(booking, "vessel_call", None)
        call_zone = getattr(call, "port_timezone", None) if call is not None else None
    return frozen_port_timezone(snapshot, call_zone)


def frozen_port_timezone(snapshot: Any, call_zone: Optional[str]) -> Optional[str]:
    """A booking's zone as frozen at booking: quote snapshot, else its call's snapshot.

    Takes raw column values so list endpoints can resolve it per row without
    loading relationships. ``snapshot`` may arrive as JSON text from raw SQL.
    """
    import json
    from app.services.port_time import validate_timezone_name
    if isinstance(snapshot, str):
        try:
            snapshot = json.loads(snapshot)
        except ValueError:
            snapshot = None
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    zone = snapshot["port_timezone"] if "port_timezone" in snapshot else call_zone
    try:
        return validate_timezone_name(zone if isinstance(zone, str) else "")
    except ValueError:
        return None



def booking_timestamp_projection(booking: CabBooking) -> Dict[str, Any]:
    """A trusted legacy import may explicitly mark an instant's provenance UNKNOWN.

    Ordinary UTCDateTime storage is known UTC. Never infer unknown provenance
    from a missing zone, nor overwrite the retained original timestamp on read.
    """
    import json
    snapshot = booking.quote_snapshot or {}
    if isinstance(snapshot, str):
        try:
            snapshot = json.loads(snapshot)
        except (ValueError, TypeError):
            snapshot = {}
    provenance = snapshot.get("timestamp_provenance", {}) if isinstance(snapshot, dict) else {}
    if not isinstance(provenance, dict):
        provenance = {}
    fields = ("created_at", "updated_at", "scheduled_time")
    review = [field for field in fields if provenance.get(field) == "UNKNOWN"]
    return {**{field: None if field in review else getattr(booking, field, None) for field in fields},
            "timestamp_review_required": review}

def frozen_provider_terms(snapshot):
    """Project only booked values. A historical booking may have no breakdown."""
    if not isinstance(snapshot, dict):
        return {}
    terms = snapshot.get("commercial_terms") or {}
    return {
        "vessel_classification": snapshot.get("vessel_classification"),
        "provider_tariff": terms.get("provider_tariff"),
        "commission_amount": terms.get("commission_amount"),
    }


def serialize_booking(booking: CabBooking, *, viewer: Optional[User] = None) -> Dict[str, Any]:
    provider = booking.provider or (
        booking.aggregator if booking.aggregator_id else None
    )
    driver = booking.assigned_driver

    itinerary_stops = None
    tracking_available = False
    try:
        from app.services.magic_link_service import _default_itinerary_stops, visible_stops

        magic_link = (
            booking.magic_link if hasattr(booking, 'magic_link') and booking.magic_link
            else None
        )
        if magic_link:
            itinerary_stops = visible_stops(getattr(booking, "trip_type", None), magic_link.itinerary_stops)
            tracking_available = True
        else:
            # Bookings created before driver magic links were introduced still
            # have a useful, truthful route. Expose the persisted pickup/drop
            # rather than making the details page look as if no route existed.
            # These fallback stops are deliberately marked as derived so the UI
            # can distinguish them from a tracked stop-by-stop itinerary.
            itinerary_stops = [
                dict(stop, derived_from_booking=True)
                # Only the two endpoints are persisted on a legacy booking.
                # Do not invent an additional return-to-port leg when no
                # driver itinerary exists to prove that it was planned.
                for stop in _default_itinerary_stops(booking)[:2]
            ]
    except Exception:
        # A malformed legacy relationship must not prevent the booking itself
        # from being read. The route will be absent, but the rest remains usable.
        itinerary_stops = []

    return {
        "id": booking.id,
        "booking_id": booking.booking_id,
        "ride_type": booking.ride_type.value if booking.ride_type else None,
        "ride_type_label": TRIP_TYPE_LABELS.get(getattr(booking, "trip_type", None)) or RIDE_TYPE_LABELS.get(booking.ride_type),
        "port": booking.port,
        # TZ-01: the booking's own port clock, so viewers never use a global zone.
        "port_timezone": _booking_port_timezone(booking),
        "crew": {
            "id": booking.crew.id if booking.crew else None,
            "name": booking.crew.full_name if booking.crew else None,
            # HP-02: the booking's opaque assignment reference only; the
            # legacy profile alias embeds the passport.
            "hp_id": (
                booking.crew_assignment.public_ref if booking.crew_assignment else None
            ),
            "vessel": (
                booking.vessel_call.vessel_name if booking.vessel_call else None
            ),
            # The contact number lives on the linked user, not the profile —
            # admins/agents need it to reach the crew about a ride.
            "mobile_number": (
                booking.crew.user.mobile_number
                if booking.crew and booking.crew.user
                else None
            ),
        },
        "pickup_address": booking.pickup_address,
        "drop_address": booking.drop_address,
        "vehicle_type": booking.vehicle_type.value if booking.vehicle_type else None,
        "vehicle_name": booking.vehicle_name,
        "vehicle_category": booking.vehicle_category,
        **(frozen_provider_terms(getattr(booking, "quote_snapshot", None))
           if viewer and viewer.role in ("aggregator", "superadmin") else {}),
        "estimated_price": float(booking.estimated_price),
        "final_fare": float(booking.final_fare) if booking.final_fare is not None else None,
        "trip_type": getattr(booking, "trip_type", None),
        "fare_breakdown": fare_breakdown(booking),
        "vessel_class_missing": getattr(booking.vessel_call, "vessel_classification", None) is None,
        "num_passengers": booking.num_passengers,
        "status": booking.status.value,
        "status_label": STATUS_LABELS.get(booking.status, booking.status.value),
        "provider_id": booking.provider_id or booking.aggregator_id,
        "provider_name": provider.company_name if provider else booking.aggregator_name,
        "provider_type": provider.provider_type if provider else None,
        "provider_response_status": booking.provider_response_status,
        "provider_response_at": booking.provider_response_at,
        "assigned_driver_id": booking.assigned_driver_id or booking.driver_id,
        "driver_name": booking.driver_name or (driver.name if driver else None),
        "driver_phone": booking.driver_phone or (driver.phone if driver else None),
        "driver_plate": booking.driver_plate or (driver.vehicle_number if driver else None),
        "driver_assigned_at": booking.driver_assigned_at,
        "driver_accepted_at": booking.driver_accepted_at,
        "trip_started_at": booking.trip_started_at or booking.started_at,
        "trip_completed_at": booking.trip_completed_at or booking.completed_at,
        # Driver-declared via GPS (PD-07): not independent location verification or reboarding.
        "final_return": {
            "latitude": booking.final_return_latitude,
            "longitude": booking.final_return_longitude,
            "reached_at": booking.final_return_at,
            "verification": "driver_confirmed",
        } if booking.final_return_at else None,
        **({"otp": booking.otp} if viewer and viewer.role == "crew" and booking.crew and booking.crew.user_id == viewer.id else {}),
        "helpline_number": booking.helpline_number or booking.agent_number,
        **booking_timestamp_projection(booking),
        **({"planned_return_time": getattr(booking, "planned_return_time", None)}
           if viewer and (viewer.role == "superadmin" or (
               viewer.role == "crew" and booking.crew and booking.crew.user_id == viewer.id
           )) else {}),
        "itinerary_stops": itinerary_stops,
        "tracking_available": tracking_available,
    }


def ensure_provider_access(booking: CabBooking, user: User) -> AggregatorProfile:
    if user.role != "aggregator":
        raise HTTPException(status_code=403, detail="Only fleet providers can perform this action")
    profile = user.aggregator_profile
    if not profile:
        raise HTTPException(status_code=404, detail="Fleet provider profile not found")
    provider_id = booking.provider_id or booking.aggregator_id
    if provider_id != profile.id:
        raise HTTPException(status_code=403, detail="Booking not assigned to your provider account")
    return profile


def ensure_driver_access(booking: CabBooking, driver: Driver) -> None:
    assigned_id = booking.assigned_driver_id or booking.driver_id
    if assigned_id != driver.id:
        raise HTTPException(status_code=403, detail="Ride not assigned to you")


def get_eligible_drivers(
    db: Session,
    booking: CabBooking,
    provider: AggregatorProfile,
) -> List[Driver]:
    drivers = (
        db.query(Driver)
        .filter(Driver.aggregator_id == provider.id)
        .all()
    )
    eligible = []
    for driver in drivers:
        if (driver.status or "").lower() != "available":
            continue
        if not vehicle_category_matches(
            db,
            provider.operating_port_id,
            booking.vehicle_type.value,
            booking.vehicle_name,
            driver.vehicle_type,
        ):
            continue
        eligible.append(driver)
    return eligible


def accept_booking(db: Session, booking: CabBooking, user: User) -> CabBooking:
    if user.role != "aggregator":
        raise HTTPException(status_code=403, detail="Only fleet providers can perform this action")
    profile = user.aggregator_profile
    if not profile:
        raise HTTPException(status_code=404, detail="Fleet provider profile not found")

    owner = db.query(CabBooking.crew_id).filter(CabBooking.id == booking.id).first()
    if owner and owner.crew_id is not None:
        from app.services.booking_owner_guard import lock_booking_owner, require_no_unfinished_booking
        lock_booking_owner(db, owner.crew_id)
        require_no_unfinished_booking(db, owner.crew_id, excluding_id=booking.id)

    row = db.query(CabBooking).filter(CabBooking.id == booking.id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Booking not found")
    _require_offered_to(db, row, profile)

    now = datetime.utcnow()
    pending_status = BookingStatus.PENDING_PROVIDER_RESPONSE.value
    # F08-02/F08-03: first-winner claim from pending only; PROVIDER_REJECTED is
    # terminal and is never re-accepted.
    updated_rows = (
        db.query(CabBooking)
        .filter(
            CabBooking.id == booking.id,
            func.lower(cast(CabBooking.status, String)) == pending_status,
            CabBooking.provider_id.is_(None),
            CabBooking.aggregator_id.is_(None),
        )
        .update(
            {
                CabBooking.status: BookingStatus.PROVIDER_ACCEPTED,
                CabBooking.provider_response_status: "accepted",
                CabBooking.provider_response_at: now,
                CabBooking.provider_id: profile.id,
                CabBooking.aggregator_id: profile.id,
                CabBooking.aggregator_name: profile.company_name,
            },
            synchronize_session=False,
        )
    )

    if updated_rows == 0:
        latest = (
            db.query(
                CabBooking.provider_id,
                CabBooking.aggregator_id,
                cast(CabBooking.status, String).label("status"),
            )
            .filter(CabBooking.id == booking.id)
            .first()
        )
        if latest and (latest.provider_id or latest.aggregator_id):
            raise HTTPException(status_code=409, detail="Booking already accepted by another provider")
        status_value = ((latest.status or "") if latest else "").lower()
        raise HTTPException(
            status_code=400,
            detail=f"Booking cannot be accepted in current state: status={status_value or 'unknown'}",
        )

    create_timeline_event(
        db,
        booking_db_id=booking.id,
        event_type=TimelineEventType.PROVIDER_ACCEPTED,
        actor_id=profile.id,
        actor_type="provider",
        metadata={"provider_name": profile.company_name},
        event_time=now,
    )
    db.commit()
    refreshed = db.query(CabBooking).filter(CabBooking.id == booking.id).first()
    if not refreshed:
        raise HTTPException(status_code=404, detail="Booking not found after acceptance")
    return refreshed


def _require_offered_to(db: Session, booking: CabBooking, profile: AggregatorProfile) -> None:
    """The provider must be in the booking's current eligible audience and not a prior decliner."""
    from app.db.models.booking_provider_rejection import BookingProviderRejection

    declined = db.query(BookingProviderRejection.id).filter(
        BookingProviderRejection.booking_id == booking.id,
        BookingProviderRejection.provider_id == profile.id,
    ).first()
    if declined:
        raise HTTPException(status_code=409, detail="You have already declined this booking")
    if not is_provider_eligible_for_booking(db, booking, profile):
        raise HTTPException(status_code=403, detail="Booking is not offered to your provider account")


def decline_booking(db: Session, booking_identifier: str, user: User) -> Dict[str, Any]:
    """Single decline path for both provider endpoints (F08-03).

    Records one decline per provider; the last eligible decline moves the
    booking to PROVIDER_REJECTED (never CANCELLED). Retries are idempotent.
    """
    from app.db.models.booking_provider_rejection import BookingProviderRejection

    if user.role != "aggregator":
        raise HTTPException(status_code=403, detail="Only fleet providers can perform this action")
    profile = user.aggregator_profile
    if not profile:
        raise HTTPException(status_code=404, detail="Fleet provider profile not found")

    query = db.query(CabBooking)
    if booking_identifier.isdigit():
        query = query.filter(CabBooking.id == int(booking_identifier))
    else:
        query = query.filter(CabBooking.booking_id == booking_identifier)
    # Row lock serializes concurrent declines so the "last decline" is computed once.
    booking = query.with_for_update().populate_existing().first()
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")

    assigned_provider_id = booking.provider_id or booking.aggregator_id
    if assigned_provider_id is not None and assigned_provider_id != profile.id:
        raise HTTPException(status_code=403, detail="Booking not assigned to your provider account")

    already_declined = db.query(BookingProviderRejection.id).filter(
        BookingProviderRejection.booking_id == booking.id,
        BookingProviderRejection.provider_id == profile.id,
    ).first()
    if already_declined:
        return {
            "message": "Booking already declined by this provider",
            "booking_id": booking_identifier,
            "cancelled": booking.status == BookingStatus.PROVIDER_REJECTED,
        }

    if booking.status != BookingStatus.PENDING_PROVIDER_RESPONSE:
        raise HTTPException(status_code=400, detail="Booking is not awaiting provider response")
    if not is_provider_eligible_for_booking(db, booking, profile):
        raise HTTPException(status_code=403, detail="Booking is not offered to your provider account")

    now = datetime.utcnow()
    db.add(BookingProviderRejection(booking_id=booking.id, provider_id=profile.id, created_at=now))
    db.flush()
    create_timeline_event(
        db,
        booking_db_id=booking.id,
        event_type=TimelineEventType.PROVIDER_REJECTED,
        actor_id=profile.id,
        actor_type="provider",
        metadata={"provider_name": profile.company_name},
        event_time=now,
    )

    eligible_providers = get_eligible_providers_for_ride(
        db,
        booking.ride_type,
        booking.port,
        booking.vehicle_type.value if booking.vehicle_type else "",
        booking.vehicle_name or "",
    )
    rejected_provider_ids = {
        row.provider_id
        for row in db.query(BookingProviderRejection.provider_id)
        .filter(BookingProviderRejection.booking_id == booking.id)
        .all()
    }
    outstanding_ids = original_offer_ids(db, booking.id) - rejected_provider_ids
    remaining = [p for p in eligible_providers if p.id in outstanding_ids]

    if not remaining and outstanding_ids:
        booking.status = BookingStatus.SERVICE_UNAVAILABLE
        booking.provider_response_status = "service_unavailable"
        booking.provider_response_at = now
        db.add(BookingTimeline(
            booking_id=booking.id, event_type="SERVICE_UNAVAILABLE", actor_id=profile.id,
            actor_type="provider", event_metadata={"reason": "no_eligible_original_providers"},
            event_time=now,
        ))
    elif not remaining:
        booking.status = BookingStatus.PROVIDER_REJECTED
        booking.provider_response_status = "rejected"
        booking.provider_response_at = now
        # The owner guard reads this reason to treat the booking as finished.
        create_timeline_event(
            db,
            booking_db_id=booking.id,
            event_type=TimelineEventType.PROVIDER_REJECTED,
            actor_id=profile.id,
            actor_type="provider",
            metadata={"reason": "all_providers_rejected"},
            event_time=now,
        )
        # F11-03: durable intent commits with the outcome; sent after commit.
        add_notice(db, booking.id, "all_providers_rejected", "crew", booking.crew_id, "crew_trip_rejection", [])

    db.commit()

    if not remaining:
        deliver(db, booking_id=booking.id)

    return {
        "message": (
            "Booking declined for this provider; still available to others"
            if remaining
            else "Booking declined — no eligible providers remaining"
        ),
        "booking_id": booking_identifier,
        # Kept for API compatibility: true means the booking is closed as PROVIDER_REJECTED.
        "cancelled": not remaining,
    }


def assign_driver_to_booking(
    db: Session,
    booking: CabBooking,
    user: User,
    driver_id: int,
) -> CabBooking:
    profile = ensure_provider_access(booking, user)
    if (profile.status or "").lower() != "active":
        raise HTTPException(status_code=403, detail="Active provider profile required")
    # F07-05: a crew cancellation committed meanwhile must not be overwritten.
    booking = _lock_booking(db, booking)
    assignable = {BookingStatus.PROVIDER_ACCEPTED, BookingStatus.DRIVER_ASSIGNED,
                  BookingStatus.DRIVER_ACCEPTED, BookingStatus.ARRIVED}
    if booking.status not in assignable or booking.trip_started_at or booking.started_at:
        raise HTTPException(status_code=400, detail="A driver can be assigned only before the trip starts")
    previous_driver_id = booking.assigned_driver_id or booking.driver_id
    if previous_driver_id == driver_id:
        return booking

    # Row lock serialises with driver retirement, which locks the same row.
    driver = (
        db.query(Driver)
        .filter(Driver.id == driver_id, Driver.aggregator_id == profile.id)
        .with_for_update()
        .first()
    )
    if not driver:
        raise HTTPException(status_code=404, detail="Driver not found")

    if (driver.status or "").lower() != "available":
        raise HTTPException(status_code=400, detail="Driver is not available")

    if not vehicle_category_matches(
        db,
        profile.operating_port_id,
        booking.vehicle_type.value,
        booking.vehicle_name,
        driver.vehicle_type,
    ):
        raise HTTPException(status_code=400, detail="Driver vehicle category does not match booking")

    now = datetime.utcnow()
    booking.driver_id = driver.id
    booking.assigned_driver_id = driver.id
    booking.driver_name = driver.name
    booking.driver_phone = driver.phone
    booking.driver_plate = driver.vehicle_number
    booking.driver_assigned_at = now
    booking.status = BookingStatus.DRIVER_ASSIGNED
    if previous_driver_id and previous_driver_id != driver.id:
        from app.services.magic_link_service import rotate_magic_link
        rotate_magic_link(db, booking, new_driver=True)
        _release_driver(db, previous_driver_id, booking.id)
    from app.services.magic_link_service import create_or_refresh_magic_link
    create_or_refresh_magic_link(db, booking, profile.id)

    create_timeline_event(
        db,
        booking_db_id=booking.id,
        event_type=TimelineEventType.DRIVER_ASSIGNED,
        actor_id=profile.id,
        actor_type="provider",
        metadata={
            "previous_driver_id": previous_driver_id,
            "driver_id": driver.id,
            "driver_name": driver.name,
            "vehicle_number": driver.vehicle_number,
        },
        event_time=now,
    )
    # F11-03: one notice per assignment (a later reassignment gets its own).
    add_notice(db, booking.id, f"driver_assigned:{driver.id}:{now.isoformat()}", "crew", booking.crew_id,
               "crew_driver_assigned", [booking.booking_id, booking.driver_name, booking.driver_plate,
                                        booking.pickup_address, booking.driver_phone])
    db.commit()
    db.refresh(booking)
    deliver(db, booking_id=booking.id)

    return booking


def driver_accept_booking(db: Session, booking: CabBooking, driver: Driver) -> CabBooking:
    booking = _lock_booking(db, booking)  # F07-05: serialise with crew cancellation
    ensure_driver_access(booking, driver)
    if booking.status != BookingStatus.DRIVER_ASSIGNED:
        raise HTTPException(status_code=400, detail="Booking is not awaiting driver acceptance")

    now = datetime.utcnow()
    booking.status = BookingStatus.DRIVER_ACCEPTED
    booking.driver_accepted_at = now

    create_timeline_event(
        db,
        booking_db_id=booking.id,
        event_type=TimelineEventType.DRIVER_ACCEPTED,
        actor_id=driver.id,
        actor_type="driver",
        metadata={"driver_name": driver.name},
        event_time=now,
    )
    db.commit()
    db.refresh(booking)
    return booking


def _lock_booking(db: Session, booking: CabBooking) -> CabBooking:
    locked = (
        db.query(CabBooking)
        .filter(CabBooking.id == booking.id)
        .with_for_update()
        .populate_existing()
        .first()
    )
    if not locked:
        raise HTTPException(status_code=404, detail="Booking not found")
    return locked


def check_ride_otp(db: Session, booking: CabBooking, otp: Optional[str]) -> None:
    """The one start challenge (F09-02/F09-11): every entry point draws on the
    same per-trip attempt budget. `booking` must already be row-locked."""
    from app.services import attempt_limits

    attempt_now = datetime.now(timezone.utc)
    attempt_limits.assert_attempt_allowed(booking, now=attempt_now)
    crew_otp = booking.crew.ride_otp if booking.crew else None
    if not otp or otp not in {crew_otp, booking.otp}:
        locked = attempt_limits.record_failure(booking, now=attempt_now)
        db.commit()
        if locked:
            raise attempt_limits.locked_out_error()
        raise HTTPException(status_code=400, detail="Invalid OTP")
    attempt_limits.record_success(booking)


def ensure_may_start_new_trip(db: Session, driver: Optional[Driver]) -> None:
    """F09-05/F09-12: a retired driver or a provider that is not Active cannot begin
    new work. Completing an already-started trip is deliberately not gated here."""
    if driver is None or (driver.status or "").strip().lower() == RETIRED.lower():
        raise HTTPException(status_code=403, detail="Driver is not eligible to start trips")
    # FOR SHARE: a concurrent suspension waits for this start, or this start sees it.
    provider = (
        db.query(AggregatorProfile).filter(AggregatorProfile.id == driver.aggregator_id)
        .with_for_update(read=True).populate_existing().first()
    )
    if provider is None or (provider.status or "").strip().lower() != "active":
        raise HTTPException(status_code=403, detail="Transport provider is not active")
    # Locked so two starts for one driver wait for each other; the second then sees the first.
    db.query(Driver.id).filter(Driver.id == driver.id).with_for_update().first()
    if _driver_holds(db, driver.id, (BookingStatus.ON_TRIP, BookingStatus.IN_PROGRESS), ("ON_TRIP",)):
        raise HTTPException(status_code=409, detail="This driver is already on another trip. Complete that trip first.")


STARTABLE_STATUSES = {BookingStatus.DRIVER_ACCEPTED, BookingStatus.DRIVER_ASSIGNED, BookingStatus.ARRIVED}


def begin_trip(db: Session, booking: CabBooking, driver: Driver, *, source: str) -> None:
    """The single start write shared by the driver app and the magic link (F09-11). Caller commits."""
    if booking.magic_link:
        # The immigration checkpoints are fixed here, from the vessel's class as recorded now.
        from app.services.magic_link_service import _normalize_itinerary_stops
        booking.magic_link.itinerary_stops = _normalize_itinerary_stops(booking, booking.magic_link.itinerary_stops)
    now = datetime.utcnow()
    booking.status = BookingStatus.ON_TRIP
    booking.trip_started_at = now
    booking.started_at = now
    driver.status = "Busy"
    create_timeline_event(
        db,
        booking_db_id=booking.id,
        event_type=TimelineEventType.TRIP_STARTED,
        actor_id=driver.id,
        actor_type="driver",
        metadata={"source": source},
        event_time=now,
    )


def start_trip(db: Session, booking: CabBooking, driver: Driver, otp: str) -> CabBooking:
    """Every driver start path verifies the owner's ride OTP here (F07-11)."""
    # Locked so parallel guesses cannot each read a stale attempt counter.
    booking = _lock_booking(db, booking)
    ensure_driver_access(booking, driver)
    if booking.status not in STARTABLE_STATUSES:
        raise HTTPException(status_code=400, detail="Trip cannot be started in current status")
    require_pickup_reached(booking)
    ensure_may_start_new_trip(db, driver)
    check_ride_otp(db, booking, otp)
    begin_trip(db, booking, driver, source="driver_app")
    db.commit()
    db.refresh(booking)
    return booking


def request_trip_review(db: Session, booking: CabBooking) -> None:
    """Queue the review prompt to the crew member who owns this booking.

    Every completion path goes through here, inside the completion
    transaction (F11-03), so the request commits with the completion and is
    sent after commit by `booking_notices.deliver` or the scheduler job.
    """
    from app.core.config import settings

    # The crew reviews a trip from the bookings list, where the review dialog lives.
    review_url = f"{settings.APP_PUBLIC_BASE_URL.rstrip('/')}/bookings"
    add_notice(db, booking.id, "trip_completed", "crew", booking.crew_id, "crew_review_request", [review_url])


class CompleteRideIn(BaseModel):
    latitude: Optional[float] = Field(default=None, ge=-90, le=90, allow_inf_nan=False)
    longitude: Optional[float] = Field(default=None, ge=-180, le=180, allow_inf_nan=False)
    notes: Optional[str] = Field(default=None, max_length=500)


def _valid_fix(latitude: Optional[float], longitude: Optional[float]) -> bool:
    # PD-07: coordinates are mandatory but there is no geofence or port-distance check.
    return (
        latitude is not None and longitude is not None
        and math.isfinite(latitude) and math.isfinite(longitude)
        and -90 <= latitude <= 90 and -180 <= longitude <= 180
    )


def _as_utc(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def package_final_fare(snapshot: Optional[Dict[str, Any]], started_at: Optional[datetime], returned_at: Optional[datetime]):
    """PD-05: booked quote + every started extra hour, from the frozen snapshot.

    extraHours = ceil(max(0, actual - included) / 1 h), clock from `fare_clock_start`
    to first driver-confirmed return. Returns None when the booking carries no
    package snapshot (older rows, transfers): nothing is inferred for them.
    """
    if not isinstance(snapshot, dict) or snapshot.get("trip_type") not in HOURLY_SERVICES:
        return None
    started, returned = _as_utc(started_at), _as_utc(returned_at)
    if started is None or returned is None or returned < started:
        return None
    try:
        quote = Decimal(str(snapshot["quoted_price"]))
        included_seconds = int(snapshot["included_minutes"]) * 60
        hour_rate = Decimal(str(snapshot["extra_hour_rate"]))
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return None
    over = max(0.0, (returned - started).total_seconds() - included_seconds)
    extra_hours = math.ceil(over / 3600)
    return (quote + hour_rate * extra_hours).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


HOURLY_SERVICES = ("book_a_cab", "package_trip")


def pickup_reached_at(booking) -> Optional[datetime]:
    """The first Pickup Point Reached, from the driver app or the trip link."""
    if getattr(booking, "arrived_at", None):
        return _as_utc(booking.arrived_at)
    link = getattr(booking, "magic_link", None)  # trips from before arrival was copied to the booking
    pickups = {str(s.get("id")) for s in (link.itinerary_stops if link else None) or [] if s.get("type") == "pickup"}
    return min((_as_utc(e.reached_at) for e in (link.reach_events if link else ()) if e.stop_id in pickups), default=None)


def require_pickup_reached(booking) -> None:
    """The fare timer of an hourly service starts at pickup, so the OTP cannot come first."""
    if getattr(booking, "trip_type", None) in HOURLY_SERVICES and pickup_reached_at(booking) is None:
        raise HTTPException(409, "Mark the pickup as reached first. The fare timer starts there.")


def fare_clock_start(booking) -> Optional[datetime]:
    """When the fare timer began. None until the crew OTP has started the trip.

    Owner, 26 Dec 2026: Book a Cab and Shore Leave Packages run from Pickup Point
    Reached. The OTP time never stands in for it: a missing or later pickup is
    left for review.
    """
    started = _as_utc(booking.trip_started_at or booking.started_at)
    if getattr(booking, "trip_type", None) not in HOURLY_SERVICES:
        return started
    arrived = pickup_reached_at(booking)
    return arrived if started and arrived and arrived <= started else None


def finalize_fare(booking: CabBooking, returned_at: Optional[datetime]) -> None:
    """Persist the final fare: hourly time to the first return, plus tolls and parking.

    Worked out again only when an expense is added or reviewed. A later return
    never changes it. Caller holds the row lock.
    """
    fare = package_final_fare(booking.quote_snapshot, fare_clock_start(booking), booking.final_return_at or returned_at)
    if fare is not None:
        booking.final_fare = fare + sum(map(charged_amount, booking.expenses))


def charged_amount(expense):
    return expense.amount if expense.approved_amount is None else expense.approved_amount


def fare_breakdown(booking) -> Optional[Dict[str, Any]]:
    """The itemised fare of the two hourly services from their frozen tariff; None for every other service."""
    snapshot = getattr(booking, "quote_snapshot", None)
    if getattr(booking, "trip_type", None) not in HOURLY_SERVICES or not isinstance(snapshot, dict):
        return None
    from app.services import storage

    try:
        minimum, rate, included = float(snapshot["quoted_price"]), float(snapshot["extra_hour_rate"]), int(snapshot["included_minutes"])
    except (KeyError, TypeError, ValueError):  # a package booked before tariffs were frozen
        return None
    totals = {kind: float(sum(charged_amount(e) for e in booking.expenses if e.kind == kind))
              for kind in ("TOLL", "PARKING")}
    final = float(booking.final_fare) if booking.final_fare is not None else None
    extra = round(final - minimum - sum(totals.values()), 2) if final is not None else None
    returned = _as_utc(booking.final_return_at)
    # Packages finished before 26 Dec 2026 were timed from the OTP; show the clock their fare used.
    started = next((at for at in (fare_clock_start(booking), _as_utc(booking.trip_started_at or booking.started_at))
                    if extra is not None and package_final_fare(snapshot, at, returned) == Decimal(str(round(minimum + extra, 2)))), None)
    return {
        "service": booking.trip_type,
        "minimum_fare": minimum,
        "included_minutes": included,
        "extra_hour_rate": rate,
        "actual_minutes": int((returned - started).total_seconds() // 60) if started and returned else None,
        "extra_hours": round(extra / rate) if extra and rate else 0 if extra is not None else None,
        "extra_hours_charge": extra,
        "toll_charges": totals["TOLL"],
        "parking_charges": totals["PARKING"],
        "final_fare": final,
        # Returned to port, but the pickup time is missing or invalid: nothing is guessed.
        "review_required": returned is not None and final is None,
        "expenses": [{
            "id": e.id, "kind": e.kind, "amount": float(e.amount), "remarks": e.remarks,
            "receipt_url": storage.resolve(e.receipt_ref) if e.receipt_ref else None, "created_at": e.created_at,
            "approved_amount": float(e.approved_amount) if e.approved_amount is not None else None,
            "review_note": e.review_note, "reviewed_at": e.reviewed_at,
        } for e in booking.expenses],
    }


def fare_breakdowns(db: Session, booking_ids) -> Dict[int, Dict[str, Any]]:
    """The same breakdown for list screens that read columns instead of bookings."""
    from sqlalchemy.orm import selectinload

    rows = db.query(CabBooking).options(
        selectinload(CabBooking.expenses), selectinload(CabBooking.magic_link).selectinload(DriverMagicLink.reach_events),
    ).filter(CabBooking.id.in_(list(booking_ids)), CabBooking.trip_type.in_(HOURLY_SERVICES))
    return {row.id: fare_breakdown(row) for row in rows}


def trip_end_stop(magic_link: DriverMagicLink, booking: CabBooking) -> Dict[str, Any]:
    """The link's port-return stop; appended to the itinerary when missing."""
    for stop in magic_link.itinerary_stops or []:
        if "trip_end" in {str(stop.get("type") or "").strip().lower(), str(stop.get("id") or "").strip().lower()}:
            return stop
    from app.services.magic_link_service import port_end_stop

    stop = port_end_stop(booking)
    magic_link.itinerary_stops = [*(magic_link.itinerary_stops or []), stop]
    return stop


def _driver_holds(db: Session, driver_id: int, booking_statuses, transfer_statuses,
                  *, except_booking: Optional[int] = None, except_transfer: Optional[int] = None) -> bool:
    """Whether another cab trip or agency transfer in these statuses belongs to the driver."""
    from app.db.models.agency_transfer import AgencyTransfer

    booking = db.query(CabBooking.id).filter(
        CabBooking.status.in_(booking_statuses),
        or_(CabBooking.driver_id == driver_id, CabBooking.assigned_driver_id == driver_id),
    )
    transfer = db.query(AgencyTransfer.id).filter(
        AgencyTransfer.driver_id == driver_id, AgencyTransfer.status.in_(transfer_statuses))
    if except_booking is not None:
        booking = booking.filter(CabBooking.id != except_booking)
    if except_transfer is not None:
        transfer = transfer.filter(AgencyTransfer.id != except_transfer)
    return booking.first() is not None or transfer.first() is not None


def _release_driver(db: Session, driver_id: int, booking_id: Optional[int] = None,
                    *, transfer_id: Optional[int] = None) -> None:
    """Free the driver unless another cab trip or agency transfer still holds them."""
    driver = db.query(Driver).filter(Driver.id == driver_id).with_for_update().populate_existing().first()
    if driver is None or driver.status != "Busy":
        return
    if not _driver_holds(db, driver_id,
                         (BookingStatus.DRIVER_ASSIGNED, BookingStatus.DRIVER_ACCEPTED, BookingStatus.ARRIVED,
                          BookingStatus.ON_TRIP, BookingStatus.IN_PROGRESS, BookingStatus.CONFIRMED),
                         ("DRIVER_ASSIGNED", "ON_TRIP"), except_booking=booking_id, except_transfer=transfer_id):
        driver.status = "Available"


def complete_trip(
    db: Session,
    booking: CabBooking,
    driver: Optional[Driver],
    *,
    latitude: Optional[float] = None,
    longitude: Optional[float] = None,
    notes: Optional[str] = None,
    source: str = "driver",
) -> CabBooking:
    """The one completion operation for every carrier (F09-03, PD-07).

    `driver` is the authenticated driver, or None for a magic-link holder the
    caller has already authorized. Completion needs a driver-confirmed port
    return: an already recorded valid trip-end reach is preserved, otherwise
    the supplied GPS fix becomes the single final return. Missing GPS with no
    recorded return is refused before any write. Retrying a completed trip is a
    no-op. Lock order: magic link -> booking -> driver(s), the same order the
    magic-link OTP verification uses.
    """
    if (latitude is None) != (longitude is None) or (latitude is not None and not _valid_fix(latitude, longitude)):
        raise HTTPException(status_code=422, detail="Provide a valid latitude and longitude pair")

    magic_link = (
        db.query(DriverMagicLink)
        .filter(DriverMagicLink.booking_id == booking.id)
        .with_for_update()
        .populate_existing()
        .first()
    )
    booking = _lock_booking(db, booking)
    if driver is not None:
        ensure_driver_access(booking, driver)
    if booking.status == BookingStatus.COMPLETED:
        return booking
    if booking.status not in (BookingStatus.ON_TRIP, BookingStatus.IN_PROGRESS):
        raise HTTPException(status_code=400, detail="Trip is not active")

    from app.services.magic_link_service import reached_stop_ids
    from app.services.trip_checkpoints import require_order

    now = datetime.now(timezone.utc)
    started = _as_utc(booking.trip_started_at or booking.started_at)
    stop = trip_end_stop(magic_link, booking) if magic_link else None
    recorded = None
    if magic_link:
        recorded = db.query(DriverMagicLinkReachEvent).filter(
            DriverMagicLinkReachEvent.magic_link_id == magic_link.id,
            DriverMagicLinkReachEvent.stop_id == str(stop.get("id") or "trip_end"),
        ).first()

    if booking.final_return_at is not None and _valid_fix(booking.final_return_latitude, booking.final_return_longitude):
        evidence = "preserved"
    elif recorded and _valid_fix(recorded.latitude, recorded.longitude) and (
        started is None or _as_utc(recorded.reached_at) >= started
    ):
        booking.final_return_latitude = recorded.latitude
        booking.final_return_longitude = recorded.longitude
        booking.final_return_at = _as_utc(recorded.reached_at)
        evidence = "recorded_stop"
    elif latitude is not None:
        booking.final_return_latitude = latitude
        booking.final_return_longitude = longitude
        booking.final_return_at = now
        evidence = "completion_gps"
        if magic_link and not recorded:
            db.add(DriverMagicLinkReachEvent(
                magic_link_id=magic_link.id,
                stop_id=str(stop.get("id") or "trip_end"),
                stop_name=str(stop.get("name") or "Trip End (Port)"),
                latitude=latitude,
                longitude=longitude,
                notes=notes,
                reached_at=now,
            ))
    else:
        db.rollback()
        raise HTTPException(status_code=422, detail="GPS location is required to confirm the port return")

    if magic_link and evidence == "completion_gps":
        require_order(magic_link.itinerary_stops, str(stop.get("id") or "trip_end"), reached_stop_ids(db, magic_link))
    if booking.final_fare is None:  # already set when the port return was marked
        finalize_fare(booking, booking.final_return_at)
    booking.status = BookingStatus.COMPLETED
    booking.trip_completed_at = now
    booking.completed_at = now
    for driver_id in sorted({booking.driver_id, booking.assigned_driver_id} - {None}):
        _release_driver(db, driver_id, booking.id)

    create_timeline_event(
        db,
        booking_db_id=booking.id,
        event_type=TimelineEventType.TRIP_COMPLETED,
        actor_id=driver.id if driver else None,
        actor_type="driver" if driver else "magic_link",
        metadata={"source": source, "final_return": evidence},
        event_time=now,
    )
    request_trip_review(db, booking)
    db.commit()
    db.refresh(booking)
    deliver(db, booking_id=booking.id)

    return booking


def list_bookings_for_user(
    db: Session,
    user: User,
    *,
    status: Optional[str] = None,
    provider_id: Optional[int] = None,
    provider_type: Optional[str] = None,
    port: Optional[str] = None,
    date_from: Optional[datetime] = None,
    date_to: Optional[datetime] = None,
) -> List[CabBooking]:
    query = db.query(CabBooking).options(
        # crew.user is loaded eagerly because serialize_booking reads the crew's
        # mobile number from it — lazy-loading would be a query per booking.
        joinedload(CabBooking.crew).joinedload(CrewProfile.user),
        joinedload(CabBooking.provider),
        joinedload(CabBooking.assigned_driver),
    )

    if user.role == "crew":
        profile = db.query(CrewProfile).filter(CrewProfile.user_id == user.id).first()
        if not profile:
            return []
        query = query.filter(CabBooking.crew_id == profile.id)
    elif user.role == "aggregator":
        profile = user.aggregator_profile
        if not profile:
            return []
        query = query.filter(
            or_(
                CabBooking.provider_id == profile.id,
                CabBooking.aggregator_id == profile.id,
            )
        )
    elif user.role != "superadmin":
        raise HTTPException(status_code=403, detail="Unauthorized to list bookings")

    if status:
        try:
            query = query.filter(CabBooking.status == BookingStatus(status))
        except ValueError:
            raise HTTPException(status_code=400, detail=f"Invalid status: {status}")

    if provider_id:
        query = query.filter(
            or_(
                CabBooking.provider_id == provider_id,
                CabBooking.aggregator_id == provider_id,
            )
        )

    if provider_type:
        query = query.join(
            AggregatorProfile,
            or_(
                CabBooking.provider_id == AggregatorProfile.id,
                CabBooking.aggregator_id == AggregatorProfile.id,
            ),
        ).filter(AggregatorProfile.provider_type == provider_type)

    if port:
        query = query.filter(CabBooking.port.ilike(f"%{port}%"))

    if date_from:
        query = query.filter(CabBooking.created_at >= date_from)
    if date_to:
        query = query.filter(CabBooking.created_at <= date_to)

    return query.order_by(CabBooking.created_at.desc(), CabBooking.id.desc()).all()


def port_text_filter(db: Session, column, port: Port):
    """Rows whose stored port text is any spelling of this port's code or name."""
    from app.services.port_identity import canonical_port_key

    keys = {port.canonical_key, canonical_port_key(port.code), canonical_port_key(port.name)} - {None, ""}
    return column.in_([
        text for (text,) in db.query(column).filter(column.isnot(None)).distinct()
        if canonical_port_key(text) in keys or text.strip() == str(port.id)
    ])


def record_port_filter(db: Session, model, port_text, port_id: int):
    """One port's records, for any table stamped with a port, a call and port text.

    The port recorded on the record decides, then its vessel call's port, so
    history stays put when the crew member joins another ship. Older rows with
    neither fall back to the port text they stored.
    """
    from app.db.models.vessel_call import VesselCall

    port = db.query(Port).filter(Port.id == port_id).first()
    if port is None:
        return false()
    known = db.query(VesselCall.id).filter(VesselCall.port_id.isnot(None))
    return or_(
        model.port_id == port_id,
        and_(model.port_id.is_(None), model.vessel_call_id.in_(known.filter(VesselCall.port_id == port_id))),
        and_(
            model.port_id.is_(None),
            or_(model.vessel_call_id.is_(None), model.vessel_call_id.notin_(known)),
            port_text_filter(db, port_text, port),
        ),
    )


def booking_port_filter(db: Session, port_id: int):
    """Every Super Admin view of one port's cab bookings filters through this."""
    return record_port_filter(db, CabBooking, CabBooking.port, port_id)


def get_dashboard_metrics(db: Session, port_id: Optional[int] = None) -> Dict[str, int]:
    query = db.query(CabBooking)
    if port_id:
        query = query.filter(booking_port_filter(db, port_id))

    return {
        "pending_provider_response": query.filter(
            CabBooking.status == BookingStatus.PENDING_PROVIDER_RESPONSE
        ).count(),
        "accepted_by_provider": query.filter(
            CabBooking.status == BookingStatus.PROVIDER_ACCEPTED
        ).count(),
        "rejected_by_provider": query.filter(
            CabBooking.status == BookingStatus.PROVIDER_REJECTED
        ).count(),
        "assigned_trips": query.filter(
            CabBooking.status.in_(
                [
                    BookingStatus.DRIVER_ASSIGNED,
                    BookingStatus.DRIVER_ACCEPTED,
                ]
            )
        ).count(),
        "active_trips": query.filter(CabBooking.status == BookingStatus.ON_TRIP).count(),
        "completed_trips": query.filter(
            CabBooking.status == BookingStatus.COMPLETED
        ).count(),
        "cancelled_trips": query.filter(
            CabBooking.status.in_(
                [BookingStatus.CANCELLED, BookingStatus.PROVIDER_REJECTED]
            )
        ).count(),
    }


def get_provider_dashboard_metrics(db: Session, provider: AggregatorProfile) -> Dict[str, int]:
    base = db.query(CabBooking).filter(
        or_(
            CabBooking.provider_id == provider.id,
            CabBooking.aggregator_id == provider.id,
        )
    )
    return {
        "new_requests": base.filter(
            CabBooking.status == BookingStatus.PENDING_PROVIDER_RESPONSE
        ).count(),
        "accepted": base.filter(
            CabBooking.status == BookingStatus.PROVIDER_ACCEPTED
        ).count(),
        "active_trips": base.filter(CabBooking.status == BookingStatus.ON_TRIP).count(),
        "completed": base.filter(CabBooking.status == BookingStatus.COMPLETED).count(),
        "cancelled": base.filter(
            CabBooking.status.in_(
                [BookingStatus.CANCELLED, BookingStatus.PROVIDER_REJECTED]
            )
        ).count(),
        "assigned": base.filter(
            CabBooking.status.in_(
                [BookingStatus.DRIVER_ASSIGNED, BookingStatus.DRIVER_ACCEPTED]
            )
        ).count(),
    }


def reconcile_withdrawn_provider_offers(db: Session, provider_id: int, actor_id: int) -> None:
    """Close only unaccepted offers with no remaining eligible original recipient."""
    from app.db.models.booking_provider_rejection import BookingProviderRejection

    pending = db.query(CabBooking).filter(
        CabBooking.status == BookingStatus.PENDING_PROVIDER_RESPONSE
    ).order_by(CabBooking.id).with_for_update().populate_existing().all()
    for booking in pending:
        audience = original_offer_ids(db, booking.id)
        rejected = {row.provider_id for row in db.query(BookingProviderRejection.provider_id)
                    .filter_by(booking_id=booking.id)}
        outstanding = audience - rejected
        if provider_id not in outstanding:
            continue
        profiles = db.query(AggregatorProfile).filter(AggregatorProfile.id.in_(outstanding)).all()
        if any(is_provider_eligible_for_booking(db, booking, profile) for profile in profiles):
            continue
        booking.status = BookingStatus.SERVICE_UNAVAILABLE
        booking.provider_response_status = "service_unavailable"
        booking.provider_response_at = datetime.utcnow()
        db.add(BookingTimeline(
            booking_id=booking.id, event_type="SERVICE_UNAVAILABLE", actor_id=actor_id,
            actor_type="superadmin",
            event_metadata={"reason": "no_eligible_original_providers", "withdrawn_provider_id": provider_id},
            event_time=datetime.utcnow(),
        ))
