from app.services.collection_pages import page_all
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from sqlalchemy import func, cast, String, or_, and_
from typing import List, Optional, Dict, Any
from datetime import datetime, date, timezone
import logging
from sqlalchemy.dialects.postgresql import JSONB

from app.db.session import get_db
from app.db.models.aggregator_profile import AggregatorProfile
from app.db.models.cab_booking import CabBooking, RideType
from app.db.models.driver_magic_link import DriverMagicLink
from app.db.models.driver import Driver
from app.db.models.provider_profile_request import ProviderProfileRequest
from app.db.models.crew_assignment import CrewAssignment
from app.db.models.crew_profile import CrewProfile
from app.db.models.vessel_call import VesselCall
from app.db.models.pricing_controls import PricingDuration, PricingRideType, PricingRule, PricingVehicleCategory
from app.db.models.booking_timeline import BookingTimeline, TimelineEventType
from app.api.v1.routes_auth import get_current_user
from app.db.models.user import User
from pydantic import BaseModel, EmailStr, Field
from app.services.booking_service import get_eligible_providers_for_ride, frozen_provider_terms

router = APIRouter()
logger = logging.getLogger(__name__)

PRICING_PROVIDER_TYPE_BY_PROFILE_TYPE = {
    "partnered_driver": "partner_drivers",
    "aggregator": "aggregators",
}

# --- Schemas ---

class CrewShortOut(BaseModel):
    name: str
    # The opaque per-assignment reference, not the legacy HPID: that embeds the
    # passport number, and a cab provider has no business holding one. Empty
    # where an older assignment has not been given a reference.
    reference: str
    vessel: str

class BookingDashboardOut(BaseModel):
    id: int
    booking_id: str
    crew: CrewShortOut
    pickup_address: str
    drop_address: str
    vehicle_name: str
    vehicle_type: Optional[str] = None
    ride_type: Optional[str] = None
    ride_type_label: Optional[str] = None
    estimated_price: float
    vessel_classification: Optional[str] = None
    provider_tariff: Optional[float] = None
    commission_amount: Optional[float] = None
    final_fare: Optional[float] = None
    fare_breakdown: Optional[dict] = None
    status: str
    status_label: Optional[str] = None
    created_at: datetime
    scheduled_time: Optional[datetime]
    driver_name: Optional[str]
    num_passengers: int
    magic_link_path: Optional[str] = None
    # TZ-01: the booking port's own zone (additive), never the viewer's.
    port_timezone: Optional[str] = None

class AggregatorDashboardData(BaseModel):
    stats: Dict[str, int]
    new_requests: List[BookingDashboardOut]
    accepted_requests: List[BookingDashboardOut]
    active_trips: List[BookingDashboardOut]
    completed_requests: List[BookingDashboardOut]
    cancelled_requests: List[BookingDashboardOut]
    pending_requests: List[BookingDashboardOut]

class DriverAssignIn(BaseModel):
    booking_id: str
    driver_id: int
    itinerary_stops: Optional[List[Dict[str, Any]]] = None

class AggregatorProfileOut(BaseModel):
    id: int
    name: Optional[str]
    email: EmailStr
    mobile_number: Optional[str]
    company_name: str
    contact_person: Optional[str]
    operating_port: str
    gst_number: Optional[str]
    status: str
    profile_image: Optional[str]
    aggregator_identifier: Optional[str]

    class Config:
        from_attributes = True

# --- Routes ---

@router.get("/profile", response_model=AggregatorProfileOut)
def get_aggregator_profile(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    if current_user.role != "aggregator":
        raise HTTPException(status_code=403, detail="Only aggregators can access this profile")
    
    agg_profile = current_user.aggregator_profile
    if not agg_profile:
        raise HTTPException(status_code=404, detail="Aggregator profile not found")
    
    return {
        "id": agg_profile.id,
        "name": current_user.name,
        "email": current_user.email,
        "mobile_number": current_user.mobile_number,
        "company_name": agg_profile.company_name,
        "contact_person": agg_profile.contact_person,
        "operating_port": agg_profile.operating_port.name,
        "gst_number": agg_profile.gst_number,
        "status": agg_profile.status,
        "profile_image": agg_profile.profile_image,
        "aggregator_identifier": agg_profile.aggregator_identifier
	    }


class ProfileRequestIn(BaseModel):
    message: str = Field(min_length=1, max_length=2000)


@router.post("/profile/edit-requests", status_code=201)
def request_profile_edit(
    body: ProfileRequestIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    profile = current_user.aggregator_profile if current_user.role == "aggregator" else None
    if profile is None:
        raise HTTPException(status_code=403, detail="Only transport providers can request a profile edit")
    message = body.message.strip()
    if not message:
        raise HTTPException(status_code=422, detail="Describe the changes you need")
    row = ProviderProfileRequest(provider_id=profile.id, message=message)
    db.add(row)
    db.commit()
    return {"id": row.id, "status": row.status}


@router.get("/pricing-plans")
def get_pricing_plans(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    if current_user.role != "aggregator":
        raise HTTPException(status_code=403, detail="Only fleet providers can view pricing")

    agg_profile = current_user.aggregator_profile
    if not agg_profile:
        raise HTTPException(status_code=404, detail="Fleet provider profile not found")

    pricing_provider_type = PRICING_PROVIDER_TYPE_BY_PROFILE_TYPE.get(
        agg_profile.provider_type or "aggregator",
        "aggregators",
    )

    ride_types = (
        db.query(PricingRideType)
        .filter(PricingRideType.code.in_(["coordinated_transfer", "package_trip", "book_a_cab"]))
        .order_by(PricingRideType.sort_order.asc())
        .all()
    )
    ride_type_by_id = {ride.id: ride for ride in ride_types}
    vehicle_categories = (
        db.query(PricingVehicleCategory)
        .filter(
            PricingVehicleCategory.port_id == agg_profile.operating_port_id,
            PricingVehicleCategory.is_active == True,
        )
        .order_by(PricingVehicleCategory.name.asc())
        .all()
    )
    vehicle_by_id = {vehicle.id: vehicle for vehicle in vehicle_categories}
    durations = (
        db.query(PricingDuration)
        .filter(
            PricingDuration.port_id == agg_profile.operating_port_id,
            PricingDuration.is_active == True,
        )
        .order_by(PricingDuration.sort_order.asc(), PricingDuration.duration_minutes.asc())
        .all()
    )
    duration_by_id = {duration.id: duration for duration in durations}
    rules = page_all(
        db.query(PricingRule)
        .filter(
            PricingRule.port_id == agg_profile.operating_port_id,
            PricingRule.provider_type == pricing_provider_type,
            PricingRule.is_archived == False,
        )
        .order_by(PricingRule.updated_at.desc()),
        collection="routes_aggregators.get_pricing_plans.3",
        label="Pricing plans",
    )

    def serialize_rule(rule: PricingRule):
        ride_type = ride_type_by_id.get(rule.ride_type_id)
        vehicle = vehicle_by_id.get(rule.vehicle_category_id)
        duration = duration_by_id.get(rule.duration_id) if rule.duration_id else None
        return {
            "id": rule.id,
            "vessel_classification": rule.vessel_classification,
            "price_per_extra_hour": rule.price_per_extra_hour,
            "ride_type_code": ride_type.code if ride_type else None,
            "ride_type_name": ride_type.name if ride_type else None,
            "vehicle_category_id": rule.vehicle_category_id,
            "vehicle_category_name": vehicle.name if vehicle else None,
            "duration_name": duration.name if duration else None,
            "base_fare": rule.base_fare,
            "minimum_fare": rule.minimum_fare,
            "price_per_km": rule.price_per_km,
            "price_per_minute": rule.price_per_minute,
            "free_waiting_minutes": rule.free_waiting_minutes,
            "extra_waiting_charge": rule.extra_waiting_charge,
            "cancellation_fee": rule.cancellation_fee,
            "included_km": rule.included_km,
            "price_per_extra_km": rule.price_per_extra_km,
            "price_per_extra_minute": rule.price_per_extra_minute,
            "price_per_extra_stop": rule.price_per_extra_stop,
            "platform_commission_pct": rule.platform_commission_pct,
            "is_active": rule.is_active,
        }

    return {
        "provider": {
            "id": agg_profile.id,
            "name": agg_profile.company_name,
            "provider_type": agg_profile.provider_type or "aggregator",
            "pricing_provider_type": pricing_provider_type,
            "port_id": agg_profile.operating_port_id,
            "port_name": agg_profile.operating_port.name if agg_profile.operating_port else None,
        },
        "vehicle_categories": [
            {
                "id": vehicle.id,
                "code": vehicle.code,
                "name": vehicle.name,
                "seating_capacity": vehicle.seating_capacity,
                "description": vehicle.description,
            }
            for vehicle in vehicle_categories
        ],
        "durations": [
            {
                "id": duration.id,
                "ride_type_id": duration.ride_type_id,
                "name": duration.name,
                "duration_minutes": duration.duration_minutes,
            }
            for duration in durations
        ],
        "coordinated_transfer_rules": [
            serialize_rule(rule)
            for rule in rules
            if ride_type_by_id.get(rule.ride_type_id) and ride_type_by_id[rule.ride_type_id].code == "coordinated_transfer"
        ],
        "package_trip_rules": [
            serialize_rule(rule)
            for rule in rules
            if ride_type_by_id.get(rule.ride_type_id) and ride_type_by_id[rule.ride_type_id].code == "package_trip"
        ],
        "book_a_cab_rules": [
            serialize_rule(rule)
            for rule in rules
            if ride_type_by_id.get(rule.ride_type_id) and ride_type_by_id[rule.ride_type_id].code == "book_a_cab"
        ],
    }

@router.get("/dashboard", response_model=AggregatorDashboardData)
def get_aggregator_dashboard(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    if current_user.role != "aggregator":
        raise HTTPException(status_code=403, detail="Only aggregators can access the dashboard")

    agg_profile = current_user.aggregator_profile
    if not agg_profile:
        raise HTTPException(status_code=404, detail="Aggregator profile not found")

    status_labels = {
        "pending_provider_response": "Pending Provider Response",
        "provider_accepted": "Provider Accepted",
        "provider_rejected": "Provider Rejected",
        "driver_assigned": "Driver Assigned",
        "driver_accepted": "Driver Accepted",
        "on_trip": "On Trip",
        "completed": "Completed",
        "cancelled": "Cancelled",
        "pending": "Pending",
        "confirmed": "Confirmed",
        "arrived": "Arrived",
        "in_progress": "In Progress",
    }
    ride_type_labels = {
        "flexible_ride": "Flexible Ride",
        "guaranteed_coordinated_ride": "Guaranteed Coordinated Ride",
    }

    rows = (
        db.query(
            CabBooking.id,
            CabBooking.booking_id,
            CabBooking.pickup_address,
            CabBooking.drop_address,
            CabBooking.vehicle_name,
            cast(CabBooking.vehicle_type, String).label("vehicle_type"),
            cast(CabBooking.ride_type, String).label("ride_type"),
            CabBooking.trip_type,
            CabBooking.estimated_price,
            CabBooking.quote_snapshot,
            CabBooking.final_fare,
            cast(CabBooking.status, String).label("status"),
            CabBooking.created_at,
            CabBooking.updated_at,
            CabBooking.completed_at,
            CabBooking.scheduled_time,
            CabBooking.driver_name,
            CabBooking.num_passengers,
            CabBooking.provider_id,
            CabBooking.aggregator_id,
            CabBooking.port,
            DriverMagicLink.token.label("magic_token"),
            CrewProfile.full_name.label("crew_name"),
            CrewAssignment.public_ref.label("crew_reference"),
            VesselCall.vessel_name.label("crew_vessel"),
        )
        .outerjoin(DriverMagicLink, DriverMagicLink.booking_id == CabBooking.id)
        .outerjoin(CrewProfile, CabBooking.crew_id == CrewProfile.id)
        .outerjoin(
            CrewAssignment, CabBooking.crew_assignment_id == CrewAssignment.id
        )
        .outerjoin(VesselCall, CabBooking.vessel_call_id == VesselCall.id)
        .filter(
            or_(
                CabBooking.provider_id == agg_profile.id,
                CabBooking.aggregator_id == agg_profile.id,
                and_(
                    CabBooking.provider_id.is_(None),
                    CabBooking.aggregator_id.is_(None),
                    func.lower(cast(CabBooking.status, String)) == "pending_provider_response",
                    # Foreign offers are dropped here, before any per-row audience
                    # lookup; the exact first-broadcast rule is applied below.
                    db.query(BookingTimeline.id).filter(
                        BookingTimeline.booking_id == CabBooking.id,
                        BookingTimeline.event_type == TimelineEventType.PROVIDER_NOTIFIED.value,
                        cast(BookingTimeline.event_metadata, JSONB)["eligible_provider_ids"].contains([agg_profile.id]),
                    ).exists(),
                ),
            )
        )
        .order_by(CabBooking.created_at.desc(), CabBooking.id.desc())
        .all()
    )

    def normalized_status(row: Any) -> str:
        return (row.status or "").lower()

    broadcast_ids = [
        row.id for row in rows
        if row.provider_id is None and row.aggregator_id is None
        and normalized_status(row) == "pending_provider_response"
    ]
    declined_by_me: set[int] = set()
    first_offers: Dict[int, Any] = {}
    if broadcast_ids:
        from app.db.models.booking_provider_rejection import BookingProviderRejection
        declined_by_me = {
            booking_id
            for (booking_id,) in (
                db.query(BookingProviderRejection.booking_id)
                .filter(
                    BookingProviderRejection.booking_id.in_(broadcast_ids),
                    BookingProviderRejection.provider_id == agg_profile.id,
                )
                .distinct()
                .all()
            )
        }
        # One query for every candidate's first broadcast (original_offer_ids, batched).
        for event in (
            db.query(BookingTimeline.booking_id, BookingTimeline.event_metadata)
            .filter(
                BookingTimeline.booking_id.in_(broadcast_ids),
                BookingTimeline.event_type == TimelineEventType.PROVIDER_NOTIFIED.value,
            )
            .order_by(BookingTimeline.booking_id, BookingTimeline.id)
        ):
            first_offers.setdefault(event.booking_id, event.event_metadata)

    def originally_offered(booking_id: int) -> bool:
        metadata = first_offers.get(booking_id)
        ids = metadata.get("eligible_provider_ids") if isinstance(metadata, dict) else None
        return isinstance(ids, list) and any(type(i) is int and i == agg_profile.id for i in ids)

    from app.services.booking_service import TRIP_TYPE_LABELS, fare_breakdowns
    breakdowns = fare_breakdowns(db, [row.id for row in rows])

    def transform(row: Any) -> BookingDashboardOut:
        ride_type_value = (row.ride_type or "").lower() if row.ride_type else None
        status_value = normalized_status(row)
        return BookingDashboardOut(
            id=row.id,
            booking_id=row.booking_id,
            crew=CrewShortOut(
                name=row.crew_name or "Unknown",
                reference=row.crew_reference or "",
                vessel=row.crew_vessel or "",
            ),
            pickup_address=row.pickup_address,
            drop_address=row.drop_address,
            vehicle_name=row.vehicle_name,
            vehicle_type=(row.vehicle_type or "").lower() if row.vehicle_type else None,
            ride_type=ride_type_value,
            ride_type_label=TRIP_TYPE_LABELS.get(row.trip_type) or ride_type_labels.get(ride_type_value),
            estimated_price=float(row.estimated_price),
            **frozen_provider_terms(row.quote_snapshot),
            final_fare=float(row.final_fare) if row.final_fare is not None else None,
            fare_breakdown=breakdowns.get(row.id),
            status=status_value,
            status_label=status_labels.get(status_value, row.status),
            created_at=row.created_at,
            scheduled_time=row.scheduled_time,
            driver_name=row.driver_name,
            num_passengers=row.num_passengers,
            magic_link_path=f"/magic-link/{row.magic_token}" if row.magic_token else None,
            port_timezone=booking_clocks.get(row.id),
        )

    def row_visible_to_provider(row: Any) -> bool:
        # Direct assignment visibility
        if row.provider_id == agg_profile.id or row.aggregator_id == agg_profile.id:
            return True

        # Broadcast visibility only for unassigned pending requests
        if normalized_status(row) != "pending_provider_response":
            return False
        if row.provider_id is not None or row.aggregator_id is not None:
            return False
        if row.id in declined_by_me or not originally_offered(row.id):
            return False

        ride_type_value = (row.ride_type or "").lower()
        try:
            ride_type_enum = RideType(ride_type_value)
        except Exception:
            return False

        key = (ride_type_enum, row.port, row.vehicle_type or "ac", row.vehicle_name or "")
        if key not in eligibility:
            eligibility[key] = any(
                provider.id == agg_profile.id
                for provider in get_eligible_providers_for_ride(db, *key)
            )
        return eligibility[key]

    eligibility: Dict[tuple, bool] = {}
    visible_rows = [row for row in rows if row_visible_to_provider(row)]

    from sqlalchemy.orm import joinedload
    from app.services.booking_service import _booking_port_timezone
    visible_ids = [row.id for row in visible_rows]
    booking_clocks = {
        booking.id: _booking_port_timezone(booking)
        for booking in db.query(CabBooking).options(joinedload(CabBooking.vessel_call))
            .filter(CabBooking.id.in_(visible_ids)).all()
    } if visible_ids else {}

    def pick(status_values: set[str], limit: Optional[int] = None, sort_by_updated: bool = False) -> List[Any]:
        filtered = [r for r in visible_rows if normalized_status(r) in status_values]
        if sort_by_updated:
            filtered = sorted(filtered, key=lambda r: r.updated_at or r.created_at, reverse=True)
        if limit is not None:
            return filtered[:limit]
        return filtered

    new_requests_rows = pick({"pending_provider_response"})
    accepted_rows = pick({"provider_accepted"})
    active_rows = pick({"driver_assigned", "driver_accepted", "on_trip"})
    all_completed_rows = pick({"completed"})
    completed_rows = pick({"completed"}, limit=50, sort_by_updated=True)
    cancelled_rows = pick({"cancelled", "provider_rejected"}, limit=50, sort_by_updated=True)

    # M08-11: "Today" is the port's calendar day, counted over every completed
    # trip, not over the 50-row display list.
    from zoneinfo import ZoneInfo
    from app.services.port_time import strict_port_timezone
    provider_zone = strict_port_timezone(db, port_id=agg_profile.operating_port_id) or "UTC"
    now_utc = datetime.now(timezone.utc)

    def completed_today(row: Any) -> bool:
        if not row.completed_at:
            return False
        zone = ZoneInfo(booking_clocks.get(row.id) or provider_zone)
        completed = row.completed_at if row.completed_at.tzinfo else row.completed_at.replace(tzinfo=timezone.utc)
        return completed.astimezone(zone).date() == now_utc.astimezone(zone).date()

    stats = {
        "new_requests": len(new_requests_rows),
        "accepted": len(accepted_rows),
        "active_trips": len(pick({"on_trip"})),
        "completed": len(all_completed_rows),
        "cancelled": len(cancelled_rows),
        "assigned": len(pick({"driver_assigned", "driver_accepted"})),
        "pending_requests": len(new_requests_rows),
        "today_completed_trips": sum(1 for r in all_completed_rows if completed_today(r)),
    }

    return AggregatorDashboardData(
        stats=stats,
        new_requests=[transform(r) for r in new_requests_rows],
        accepted_requests=[transform(r) for r in accepted_rows],
        active_trips=[transform(r) for r in active_rows],
        completed_requests=[transform(r) for r in completed_rows],
        cancelled_requests=[transform(r) for r in cancelled_rows],
        pending_requests=[transform(r) for r in new_requests_rows],
    )

@router.post("/dashboard/assign-driver")
def assign_driver(
    body: DriverAssignIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    from app.api.v1.routes_bookings import AssignDriverIn, assign_driver_endpoint
    from app.services.booking_service import get_booking_by_identifier, serialize_booking

    # F09-08: one assignment path, so the driver binding and its link commit
    # together here too and a same-driver retry is idempotent.
    result = assign_driver_endpoint(
        body.booking_id,
        AssignDriverIn(driver_id=body.driver_id, itinerary_stops=body.itinerary_stops),
        db,
        current_user,
    )
    return {
        "message": "Driver assigned successfully",
        "booking": serialize_booking(get_booking_by_identifier(db, body.booking_id)),
        "magic_link": result["magic_link"],
    }


@router.post("/dashboard/accept-ride")
def accept_ride(
    booking_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    from app.services.booking_service import accept_booking, get_booking_by_identifier, serialize_booking

    booking = get_booking_by_identifier(db, booking_id)
    updated = accept_booking(db, booking, current_user)
    return {"message": "Ride accepted successfully", "booking": serialize_booking(updated)}


@router.post("/dashboard/decline-ride")
def decline_ride(
    booking_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    from app.services.booking_service import decline_booking

    return decline_booking(db, booking_id, current_user)
