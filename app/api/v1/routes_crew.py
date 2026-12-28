from app.services.collection_pages import page_all
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from sqlalchemy import cast, String, func, or_, text
from sqlalchemy.exc import IntegrityError
from typing import List, Optional
from datetime import date, datetime, timedelta, timezone
import hashlib
import logging
import re
import secrets
import uuid
import json
import urllib.request

from app.db.session import get_db
from app.db.models.user import User
from app.db.models.crew_profile import CrewProfile
from app.db.models.shore_pass import LEGACY_APP_VERIFICATION_LABEL, ShorePass
from app.db.models.cab_booking import CabBooking
from app.services.cab_tariff import quote_components
from app.db.models.vessel_call import VesselCall
from app.db.models.driver import Driver, driver_on_duty
from app.db.models.incident import Incident, IncidentStatus, IncidentType
from app.db.models.notification import Notification
from app.db.models.crew_sos import CrewSos, CrewSosTimelineEvent
from app.db.models.crew_assignment import CrewAssignment
from app.db.models.port import Port
from app.db.models.port_rule import PortRule
from app.db.models.aggregator_profile import AggregatorProfile
from app.db.models.agent_profile import AgentProfile
from app.db.models.booking_invitation import BookingInvitation
from app.db.models.pricing_controls import (
    PricingDuration,
    PricingDurationVisibility,
    PricingProviderSetting,
    PricingRideType,
    PricingRule,
    PricingVehicleCategory,
    PricingVehicleVisibility,
)
from app.api.v1.routes_auth import get_current_user
from app.services.crew_reference import normalize_nationality, normalize_rank
from app.services.crew_identity import normalize_passport_number
from app.services.assignment_source import SELF_SELECTED_UNMANAGED, is_agent_attested
from app.services.booking_service import (
    get_eligible_providers_for_ride,
    vehicle_category_matches,
    STATUS_LABELS,
)
from app.services.port_time import (
    as_port_local,
    utc_now,
    minutes_from_hhmm as _minutes_from_hhmm,
    port_clock_snapshot,
    port_closing_buffer_reason,
    port_closed_reason as _port_closed_reason,
)
from pydantic import AwareDatetime, BaseModel, EmailStr, Field

from app.services.cab_tariff import tariff_class
from app.services.cab_services import BOOK_A_CAB, BOOK_A_CAB_MINUTES, port_services
router = APIRouter()
logger = logging.getLogger(__name__)
DEFAULT_TRIP_SPEED_KMPH = 28.0
PACKAGE_CLOSING_BUFFER_MINUTES = 2 * 60
# Which way a coordinated transfer runs. Port opening hours gate trips that
# leave the port; a return leg ends at the gate, so crew already ashore must
# still be able to book one — most of all once closing time has passed.
TRANSFER_DIRECTIONS = {"to_city", "return_to_port"}
DEFAULT_TRANSFER_DIRECTION = "to_city"


def _assignment_call_or_conflict(assignment: CrewAssignment):
    call = assignment.vessel_call
    if call is None:
        raise HTTPException(
            status_code=409,
            detail="The selected vessel assignment has no vessel call context",
        )
    return call


def _port_rule_for(db: Session, port_value: Optional[str]) -> Optional[PortRule]:
    """PortRule for a port referred to by code, name, or the raw stored value.

    Bookings carry whichever of those the client happened to send, so match on
    all three rather than assuming one.
    """
    if not port_value:
        return None
    port = (
        db.query(Port)
        .filter((Port.code == port_value) | (Port.name == port_value))
        .first()
    )
    candidates = [
        c for c in ([port.code, port.name, port_value] if port else [port_value]) if c
    ]
    if not candidates:
        return None
    return db.query(PortRule).filter(PortRule.port_name.in_(candidates)).first()


def _planned_return_is_after_closing(
    pickup_at: datetime,
    planned_return: str,
    closing_time: str,
) -> bool:
    pickup_minutes = pickup_at.hour * 60 + pickup_at.minute
    return_minutes = _minutes_from_hhmm(planned_return)
    closing_minutes = _minutes_from_hhmm(closing_time)

    # A time before a late-evening pickup belongs to the following day. This
    # supports ports whose configured closing time is after midnight.
    is_late_pickup = pickup_minutes >= 12 * 60
    if is_late_pickup and return_minutes < pickup_minutes and return_minutes < 12 * 60:
        return_minutes += 24 * 60
    if is_late_pickup and closing_minutes < pickup_minutes and closing_minutes < 12 * 60:
        closing_minutes += 24 * 60

    return return_minutes > closing_minutes


def _planned_return_is_before_pickup(
    pickup_at: datetime,
    planned_return: str,
    closing_time: Optional[str] = None,
) -> bool:
    pickup_minutes = pickup_at.hour * 60 + pickup_at.minute
    return_minutes = _minutes_from_hhmm(planned_return)

    # A return earlier on the clock is next-day only when a late pickup's port
    # closing schedule actually crosses midnight. Otherwise it is an invalid
    # same-day return before pickup.
    if closing_time:
        closing_minutes = _minutes_from_hhmm(closing_time)
        closing_crosses_midnight = (
            pickup_minutes >= 12 * 60
            and closing_minutes < pickup_minutes
            and closing_minutes < 12 * 60
        )
        if (
            closing_crosses_midnight
            and return_minutes < pickup_minutes
            and return_minutes < 12 * 60
        ):
            return_minutes += 24 * 60

    return return_minutes < pickup_minutes


def _extract_package_duration_label(vehicle_name: str) -> str:
    """Package bookings encode duration into the free-text vehicle_name
    (e.g. "Sedan 3h Package (Partner)") since there's no dedicated duration
    column on CabBooking today. Best-effort extraction for WhatsApp copy."""
    match = re.search(r"(\d+)\s*h\s*Package", vehicle_name or "")
    return f"{match.group(1)} hours" if match else "N/A"


_VEHICLE_LABEL_SUFFIX = re.compile(r"\s*(?:\(.*\)|•.*|\d+(?:\.\d+)?\s*h\s*package.*)$", re.IGNORECASE)


def _vehicle_names(label: Optional[str]) -> tuple:
    """The booked label, then its category name. The app books with labels
    such as "Sedan (Guaranteed)" or "Sedan 4h Package (Aggregator)"."""
    full = " ".join((label or "").split()).lower()
    base = _VEHICLE_LABEL_SUFFIX.sub("", full).strip()
    return (full, base) if base and base != full else (full,)


def _package_minutes(vehicle_name: Optional[str]) -> int:
    """The package length booked, from its label; 5 hours when it carries none."""
    match = re.search(r"(\d+(?:\.\d+)?)\s*h\s*Package", vehicle_name or "", re.IGNORECASE)
    return int(round(float(match.group(1)) * 60)) if match else 300


def is_partnered_agency(agency_name: Optional[str]) -> bool:
    if not agency_name:
        return False
    clean = agency_name.strip().lower()
    return clean not in ["other", "others", "none", "n/a", "", "other agency"]


def booking_port_for(profile, call, assignment):
    """Which port a booking belongs to, or None if there is no answer.

    A port call takes its port from the agency's assigned_port, and a vessel
    recorded as "Other" has no agency to take it from — so an unmanaged call
    is opened with the port null, and every booking against it died one step
    past the gate that had just let the crew member in. The crew member's own
    answer, given on Select Port & Vessel, is the only one there is.

    The condition is whether an *agent attests* the assignment, not whether
    there is one. Those were the same question while unmanaged bookings had no
    assignment at all; they stopped being the same when §9 gave them one, and
    asking the old way refuses every unmanaged booking for want of a port.
    Where an agent does attest it, the call still decides, so someone on two
    ships cannot move a booking to the other.

    Extracted from the booking route so the branch can be tested. It was a
    condition buried mid-function, and the test that covered it re-implemented
    the logic rather than calling it, so changing the route's behaviour left
    the test green.
    """
    from app.services.assignment_source import is_agent_attested

    port_value = (call.port.code if call and call.port else None) or (
        call.port_name if call else None
    )
    if port_value:
        return port_value
    attested = assignment is not None and is_agent_attested(assignment.source)
    if attested:
        return None
    return (getattr(profile, "current_port", None) or "").strip() or None


def _unmanaged_vessel_call(db: Session, profile):
    """The vessel and call for crew on a ship no agency runs.

    Shore leave is an agency's to grant, so a vessel recorded as "Other" has no
    agent, no manifest and no crew assignments — and never will. Everything that
    waits for an assignment therefore waits forever, which is why cabs stayed
    locked behind "your agent has not uploaded the crew list" on a vessel that
    has no agent to do it.

    Returns the vessel the crew member selected and its open call, but only when
    that vessel really is unmanaged. A partnered vessel missing an assignment is
    a crew member their agent has not added yet, which is a genuine wait and
    still refused.
    """
    from app.db.models.vessel import Vessel
    from app.services.historical_context import active_vessel_call

    if profile is None or not profile.selected_vessel_id:
        return None, None
    vessel = db.query(Vessel).filter(Vessel.id == profile.selected_vessel_id).first()
    if vessel is None:
        return None, None

    agency = vessel.agency_name
    if not agency and vessel.agent and getattr(vessel.agent, "agent_profile", None):
        agency = vessel.agent.agent_profile.agency_name
    if is_partnered_agency(agency):
        return None, None

    return vessel, active_vessel_call(db, vessel, create=False)


def _fallback_straight_line_distance_km(
    pickup_lat: float,
    pickup_lng: float,
    drop_lat: float,
    drop_lng: float,
) -> float:
    return ((pickup_lat - drop_lat) ** 2 + (pickup_lng - drop_lng) ** 2) ** 0.5 * 111


def _compute_route_distance_km(
    pickup_lat: float,
    pickup_lng: float,
    drop_lat: float,
    drop_lng: float,
) -> float:
    distance_km, _duration_minutes = _compute_route_metrics(
        pickup_lat,
        pickup_lng,
        drop_lat,
        drop_lng,
    )
    return distance_km


def _estimate_minutes_from_distance(distance_km: float) -> float:
    speed = max(5.0, DEFAULT_TRIP_SPEED_KMPH)
    return max(1.0, (max(0.0, distance_km) / speed) * 60.0)


def _compute_route_metrics(
    pickup_lat: float,
    pickup_lng: float,
    drop_lat: float,
    drop_lng: float,
) -> tuple[float, float]:
    # Prefer routed distance over straight line so fare uses realistic road travel.
    url = (
        "https://router.project-osrm.org/route/v1/driving/"
        f"{pickup_lng},{pickup_lat};{drop_lng},{drop_lat}"
        "?overview=false&alternatives=false"
    )
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "OneMarinex/1.0"})
        with urllib.request.urlopen(req, timeout=4) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
            routes = payload.get("routes") or []
            first = routes[0] if routes else None
            meters = float((first or {}).get("distance") or 0)
            seconds = float((first or {}).get("duration") or 0)
            if meters > 0:
                distance_km = meters / 1000.0
                if seconds > 0:
                    return distance_km, max(1.0, seconds / 60.0)
                return distance_km, _estimate_minutes_from_distance(distance_km)
    except Exception:
        pass
    fallback_distance = _fallback_straight_line_distance_km(pickup_lat, pickup_lng, drop_lat, drop_lng)
    return fallback_distance, _estimate_minutes_from_distance(fallback_distance)

class ProfileUpdateIn(BaseModel):
    full_name: Optional[str] = None
    rank: Optional[str] = None
    nationality: Optional[str] = None
    passport_number: Optional[str] = None
    date_of_birth: Optional[date] = None
    current_port: Optional[str] = None
    vessel: Optional[str] = None
    # The vessel actually chosen, by id. The name beside it is a label; this is
    # what the shore leave card resolves against.
    selected_vessel_id: Optional[int] = None
    data_sharing: Optional[bool] = None
    share_visits: Optional[bool] = None
    safety_tracking: Optional[bool] = None
    communication: Optional[bool] = None
    notifications: Optional[bool] = None
    sos_email: Optional[str] = None


class CrewProfileOut(BaseModel):
    id: int
    user_id: int
    full_name: str
    rank: str
    nationality: str
    passport_number: Optional[str]
    date_of_birth: Optional[date]
    current_port: Optional[str]
    vessel: Optional[str]
    # F05-07: the selected own assignment's public_ref, never the profile's
    # legacy alias; null before any assignment (the UI shows "HPID Pending").
    hpid: Optional[str]
    # F05-09: PENDING/FAILED means post-signup linkage still needs a retry.
    linkage_status: Optional[str] = None
    sos_email: Optional[str] = None
    data_sharing: bool
    share_visits: bool
    safety_tracking: bool
    communication: bool
    notifications: bool

    # Synced fields from Vessel and VesselCrew
    vessel_imo: Optional[str] = None
    vessel_type: Optional[str] = None
    berth_assignment: Optional[str] = None
    eta: Optional[datetime] = None
    etd: Optional[datetime] = None
    vessel_status: Optional[str] = None
    expiry_date: Optional[date] = None
    mapping_status: Optional[str] = None
    shore_pass_eligible: Optional[bool] = None
    agency_name: Optional[str] = None
    has_partnered_agency: bool = False
    vessel_exists: bool = False

    # Which shore leave card to show, decided here rather than reassembled from
    # several fields by every screen that needs it.
    #
    #   ELIGIBLE      an assignment exists and the agent marked them eligible.
    #                 The agent is attesting that local immigration is likely
    #                 to permit shore leave; it is not a claim that a pass has
    #                 been issued, so the crew card must not say APPROVED.
    #   NOT_ELIGIBLE  an assignment exists and the agent marked them not
    #   PENDING       no assignment yet, on a vessel an agency manages — the
    #                 agent has not uploaded the manifest. Waiting, not allowed
    #   None          no assignment, on a vessel no agency runs here; there is
    #                 no shore leave to have a status about
    #
    # PENDING is emphatically not an assignment. Bookings and shore passes stay
    # refused until one exists; the card only says who they are waiting for.
    shore_leave_status: Optional[str] = None
    # Cab booking needs an agency to arrange it, so it is locked in exactly the
    # two states that have one but no permission yet.
    cab_booking_locked: bool = False
    current_port_call: bool = False
    vessel_context: str = "selected"
    # History only: set while no agent assignment is current on a partnered vessel.
    last_agent_assigned_vessel: Optional[str] = None
    assignment_source: Optional[str] = None
    eligibility_reason: Optional[str] = None
    shore_pass_valid_until: Optional[datetime] = None

    class Config:
        from_attributes = True

class ShorePassOut(BaseModel):
    id: int
    agent_name: Optional[str]
    shore_pass_id: str
    hpid: Optional[str]
    port_name: Optional[str]
    vessel_name: Optional[str]
    out_time: Optional[datetime]
    in_time: Optional[datetime]
    expires_at: Optional[datetime]
    is_verified: bool
    status: str
    rejection_reason: Optional[str] = None
    approved_by_name: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    can_approve: bool = False
    can_reject: bool = False
    can_renew: bool = False
    # F06-09: this is the HeyPorts app eligibility card. It is not government
    # shore-leave clearance, and out_time/in_time are never written by app
    # verification, so the card itself is never evidence of movement.
    card_type: str = "app_eligibility"
    movement_evidence: bool = False
    # Label for any out_time/in_time present: legacy app verification only.
    out_in_time_label: str = LEGACY_APP_VERIFICATION_LABEL

    class Config:
        from_attributes = True

class CabBookingCreateIn(BaseModel):
    pickup_address: str
    pickup_lat: float
    pickup_lng: float
    drop_address: str
    drop_lat: float
    drop_lng: float
    vehicle_type: str  # 'ac', 'premium', 'xl'
    vehicle_name: str
    estimated_price: float
    quote_reference: Optional[str] = Field(None, max_length=64)
    distance_km: float
    num_passengers: int = Field(default=1, ge=1)
    port: Optional[str] = None
    crew_member_ids: Optional[List[str]] = Field(default=None, max_length=0)
    scheduled_time: Optional[datetime] = None
    planned_return: Optional[str] = None
    ride_type: str  # flexible_ride | guaranteed_coordinated_ride
    package_duration_minutes: Optional[int] = Field(default=None, gt=0)
    trip_type: Optional[str] = None  # package_trip | coordinated_transfer | book_a_cab
    direction: Optional[str] = None  # to_city | return_to_port
    crew_assignment_id: Optional[int] = Field(default=None, gt=0)
    # Temporarily optional for a backend-first deployment. New clients always
    # send and reuse it; legacy callers receive no retry guarantee.
    idempotency_key: Optional[str] = Field(default=None, min_length=8, max_length=64)

class CabBookingCreateOut(BaseModel):
    planned_return_time: Optional[str] = None
    booking_id: str
    otp: str
    status: str
    agent_number: Optional[str] = None


class EligibleCrewAssignmentOut(BaseModel):
    crew_assignment_id: int
    vessel_call_id: int
    vessel_id: Optional[int] = None
    vessel_name: str
    imo_number: Optional[str] = None
    agency_id: Optional[int] = None
    agency_name: Optional[str] = None
    port_id: Optional[int] = None
    port_code: Optional[str] = None
    port_name: Optional[str] = None
    started_at: datetime
    emergency_email: Optional[str] = None


@router.get("/assignments/eligible")
def list_eligible_crew_assignments(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if current_user.role != "crew":
        raise HTTPException(status_code=403, detail="Only crew can list vessel assignments")
    profile = db.query(CrewProfile).filter(CrewProfile.user_id == current_user.id).first()
    if not profile:
        raise HTTPException(status_code=404, detail="Crew profile not found")
    from app.services.historical_context import eligible_assignments_for_profile

    assignments = [
        row
        for row in eligible_assignments_for_profile(db, profile)
        if row.vessel_call is not None
        and row.vessel_call.vessel_id is not None
        and bool(row.vessel_call.vessel_name)
    ]
    # Whether an assignment is something this crew member is waiting for.
    #
    # On a vessel no agency runs there is no agent, no manifest and no
    # assignment coming, so an empty list is the settled answer rather than a
    # wait — and a screen that says "your agent has not uploaded the crew list"
    # is naming someone who does not exist. The caller needs to tell the two
    # apart, and only the server knows which vessel was selected.
    _unmanaged_vessel, _unmanaged_call = _unmanaged_vessel_call(db, profile)
    return {
        "agency_managed": _unmanaged_vessel is None,
        "assignments": [
            EligibleCrewAssignmentOut(
                crew_assignment_id=row.id,
                vessel_call_id=row.vessel_call_id,
                vessel_id=row.vessel_call.vessel_id,
                vessel_name=row.vessel_call.vessel_name,
                imo_number=row.vessel_call.imo_number,
                agency_id=row.vessel_call.agency_id,
                agency_name=row.vessel_call.agency_name,
                port_id=row.vessel_call.port_id,
                port_code=(row.vessel_call.port.code if row.vessel_call.port else None),
                port_name=row.vessel_call.port_name,
                started_at=row.started_at,
                emergency_email=row.emergency_email,
            ).model_dump()
            for row in assignments
        ],
        "requires_selection": len(assignments) > 1,
    }

class CabBookingDetailsOut(BaseModel):
    planned_return_time: Optional[str] = None
    booking_id: str
    vehicle_name: str
    estimated_price: float
    final_fare: Optional[float] = None
    trip_type: Optional[str] = None
    fare_breakdown: Optional[dict] = None
    pickup_address: Optional[str] = None
    drop_address: str
    num_passengers: int
    driver_name: Optional[str]
    driver_phone: Optional[str]
    assigned_driver_id: Optional[int] = None
    otp: Optional[str] = None
    agent_number: Optional[str] = None
    helpline_number: Optional[str] = None
    status: str
    ride_type: Optional[str] = None
    ride_type_label: Optional[str] = None
    provider_name: Optional[str] = None
    provider_type: Optional[str] = None
    driver_assigned_at: Optional[datetime] = None
    driver_accepted_at: Optional[datetime] = None
    provider_response_at: Optional[datetime] = None
    trip_started_at: Optional[datetime] = None
    trip_completed_at: Optional[datetime] = None
    distance_km: Optional[float] = None
    scheduled_time: Optional[datetime] = None
    port_timezone: Optional[str] = None
    created_at: Optional[datetime] = None
    timestamp_review_required: List[str] = Field(default_factory=list)
    is_owner: bool = True
    itinerary_stops: Optional[list] = None

    class Config:
        from_attributes = True


class BookingFareUpdateIn(BaseModel):
    estimated_price: float = Field(ge=0)

class CabBookingOut(BaseModel):
    planned_return_time: Optional[str] = None
    id: int
    booking_id: str
    pickup_address: str
    drop_address: str
    vehicle_type: str
    vehicle_name: str
    estimated_price: float
    final_fare: Optional[float] = None
    num_passengers: int
    status: str
    scheduled_time: Optional[datetime]
    trip_started_at: Optional[datetime] = None
    created_at: Optional[datetime] = None
    timestamp_review_required: List[str] = Field(default_factory=list)
    is_owner: bool = True
    port_timezone: Optional[str] = None  # TZ-01: the booking port's own zone (additive)

    class Config:
        from_attributes = True

class CabEstimate(BaseModel):
    vehicle_type: str
    name: str
    estimated_price: float
    distance_km: float
    base_fare: float
    per_km_rate: float


# ─── rich per-vehicle pricing record used by /cab/options ────────────────────
class CabVehiclePricing(BaseModel):
    vehicle_code: str
    vehicle_name: str
    seating_capacity: int
    icon_url: Optional[str]
    description: Optional[str]
    # calculated estimate for this request
    estimated_price: float
    distance_km: float
    # base fare components
    base_fare: float
    minimum_fare: Optional[float]
    # per-unit charges
    price_per_km: Optional[float]
    price_per_minute: Optional[float]
    # waiting / cancellation extras
    free_waiting_minutes: Optional[float]
    extra_waiting_charge_per_min: Optional[float]
    cancellation_fee: Optional[float]
    # package-only extras (null for coordinated_transfer)
    included_km: Optional[float]
    price_per_extra_km: Optional[float]
    price_per_extra_minute: Optional[float]
    price_per_extra_hour: Optional[float] = None
    price_per_extra_stop: Optional[float]
    # commercial
    platform_commission_pct: Optional[float] = Field(exclude=True)
    # dynamic adjustments attached to this rule
    adjustments: List[dict] = Field(exclude=True)
    # ride type to pass to /cab/book
    ride_type: str
    # Rule identity and package duration, frozen into the booking quote (F07-01).
    quote_reference: Optional[str] = None
    commercial_terms: dict = Field(default_factory=dict, exclude=True)
    pricing_rule_id: Optional[int] = None
    pricing_rule_version: Optional[int] = None
    included_minutes: Optional[int] = None


class CabOptionsResponse(BaseModel):
    port_id: Optional[int]
    port_name: Optional[str]
    distance_km: float
    flexible_cabs: List[CabVehiclePricing]
    aggregator_cabs: List[CabVehiclePricing]


def resolve_port_for_pricing(db: Session, port_value: Optional[str]) -> Optional[Port]:
    if not port_value:
        return None
    normalized = port_value.strip()
    if not normalized:
        return None
    if normalized.isdigit():
        return db.query(Port).filter(Port.id == int(normalized)).first()
    return (
        db.query(Port)
        .filter((Port.name.ilike(normalized)) | (Port.code.ilike(normalized)))
        .first()
    )


def _return_drop_address(db: Session, port_value: Optional[str]) -> Optional[str]:
    """Where a return leg ends, or None when the port cannot be resolved.

    The booking screen shows this and prices against it, so it must be the
    same string the booking is stored with — never a client-side guess.
    """
    resolved_port = resolve_port_for_pricing(db, port_value)
    port_label = (resolved_port.name if resolved_port else port_value or "").strip()
    return f"{port_label} Main Gate" if port_label else None


def _canonical_return_drop_address(db: Session, port_value: Optional[str]) -> str:
    drop_address = _return_drop_address(db, port_value)
    if not drop_address:
        raise HTTPException(
            status_code=400,
            detail="A current port is required for a return-to-port booking",
        )
    return drop_address


def map_dynamic_vehicle_type(vehicle_type: str, vehicle_name: str, passenger_count: int) -> str:
    normalized = (vehicle_type or "").strip().lower()
    if normalized in {"ac", "premium", "xl"}:
        return normalized
    label = f"{normalized} {(vehicle_name or '').lower()}"
    if any(token in label for token in ["van", "traveller", "tempo", "premium suv", "premium_suv", "xl"]):
        return "xl"
    if passenger_count > 4 or "suv" in label:
        return "xl"
    if any(token in label for token in ["bike", "auto", "sedan", "cab", "mini"]):
        return "ac"
    return "premium"


def cab_context(db, current_user, assignment_id, requested_port=None):
    """Use exactly the same call selection for prices, itinerary and booking."""
    if current_user.role != "crew":
        raise HTTPException(403, "Only crew can access cab options")
    profile = db.query(CrewProfile).filter(CrewProfile.user_id == current_user.id).first()
    if profile is None:
        raise HTTPException(404, "Crew profile not found")
    assignment, call = _cab_call(db, profile, assignment_id)
    port = resolve_port_for_pricing(db, booking_port_for(profile, call, assignment))
    if not port or not port.is_active or (call.port_id and call.port_id != port.id):
        raise HTTPException(409, "No active port is available for this vessel call")
    if requested_port:
        requested = resolve_port_for_pricing(db, requested_port)
        if not requested or requested.id != port.id:
            raise HTTPException(409, "Port changed. Confirm your vessel and port again.")
    return call, port


def _cab_call(db, profile, assignment_id):
    from app.services.historical_context import selected_assignment_for_profile
    try:
        assignment = selected_assignment_for_profile(db, profile, assignment_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    call = (_assignment_call_or_conflict(assignment) if assignment is not None
            else _unmanaged_vessel_call(db, profile)[1])
    if call is None or call.ended_at is not None:
        raise HTTPException(409, "No active vessel assignment is available for this booking")
    return assignment, call


def _quote_reference(call_id, classification, rule, vehicle, price, duration):
    # A change detector only. The server always re-resolves all terms.
    amounts = [float(v) if v is not None else None
               for v in (price, rule.price_per_extra_hour, rule.included_km)]
    terms = [call_id, classification, rule.port_id, rule.id, rule.version,
             vehicle.id, duration, *amounts]
    return hashlib.sha256(json.dumps(terms, default=str).encode()).hexdigest()


def sync_crew_manifest_helper(profile: CrewProfile, db: Session):
    """Materialise every exact manifest membership for ``profile``.

    Registration cannot choose one vessel when the same person is legitimately
    present on two manifests.  This helper therefore maps every exact identity
    match and never rewrites the profile's display vessel/port.
    """
    from app.db.models.vessel_crew import VesselCrew
    from app.db.models.vessel import Vessel
    
    # F05-07: no HPID is issued here. A legacy alias the profile already holds
    # is kept on the manifest row so old links still resolve; none is minted.
    legacy_alias = profile.hpid
    # G06 / HP-05 (D07-R01): a manifest row is this person only when its
    # normalised passport AND nationality resolve to exactly this profile.
    # Not the legacy HPID, not the passport alone, not a row with a missing or
    # unresolvable nationality, and not when two profiles share the pair --
    # each of those stays unmapped for review. The name is not compared: a
    # spelling difference is not proof of a different person.
    from app.services.crew_identity import (
        normalize_passport_number,
        normalized_passport_expression,
    )
    from app.services.historical_context import crew_profile_for_manifest

    passport = normalize_passport_number(profile.passport_number)
    passport_manifests = (
        db.query(VesselCrew)
        .filter(normalized_passport_expression(VesselCrew.passport_number) == passport)
        .all()
        if passport
        else []
    )
    manifests = [
        row
        for row in passport_manifests
        if getattr(crew_profile_for_manifest(db, row), "id", None) == profile.id
    ]

    for v_crew in manifests:
        v_crew.status = "Mapped"
        vessel = db.query(Vessel).filter(Vessel.id == v_crew.vessel_id).first()
        if vessel:
            vessel_port = None
            if vessel.agent and vessel.agent.agent_profile:
                vessel_port = vessel.agent.agent_profile.assigned_port
            if legacy_alias:
                v_crew.hp_id = legacy_alias
            from app.services.historical_context import assignment_for_manifest

            try:
                with db.begin_nested():
                    assignment = assignment_for_manifest(
                        db, vessel, v_crew, profile=profile
                    )
            except IntegrityError:
                # The call already holds this passport for someone whose
                # identity disagrees; leave it for review, map the other rows.
                logger.warning(
                    "Skipped conflicting call assignment for manifest row %s", v_crew.id
                )
                assignment = None
            if assignment and assignment.crew_profile_id is None:
                profile_collision = db.query(CrewAssignment.id).filter(
                    CrewAssignment.vessel_call_id == assignment.vessel_call_id,
                    CrewAssignment.crew_profile_id == profile.id,
                    CrewAssignment.ended_at.is_(None),
                    CrewAssignment.id != assignment.id,
                ).first()
                if profile_collision is None:
                    assignment.crew_profile_id = profile.id
                else:
                    logger.warning(
                        "Skipped duplicate active assignment link for profile %s on call %s",
                        profile.id,
                        assignment.vessel_call_id,
                    )

            agency_name = vessel.agency_name
            if not agency_name and vessel.agent and hasattr(vessel.agent, "agent_profile") and vessel.agent.agent_profile:
                agency_name = vessel.agent.agent_profile.agency_name

            if is_partnered_agency(agency_name) and assignment:
                port_to_use = assignment.vessel_call.port_name or vessel_port or "GEN"
                existing_pass = db.query(ShorePass).filter(
                    ShorePass.crew_profile_id == profile.id,
                    ShorePass.crew_assignment_id == assignment.id,
                ).first()
                if not existing_pass:
                    port_code = port_to_use.replace("port_", "")[:3].upper()
                    vessel_code = vessel.name.replace(" ", "")[:3].upper()
                    random_suffix = uuid.uuid4().hex[:8].upper()
                    shore_pass_id = f"SP-{port_code}-{vessel_code}-{random_suffix}"
                    
                    port_display = port_to_use.replace("port_", "").replace("_", " ").title()
                    agent_name = f"{port_display} Port Authority"
                    
                    new_pass = ShorePass(
                        crew_profile_id=profile.id,
                        crew_assignment_id=assignment.id,
                        vessel_call_id=assignment.vessel_call_id,
                        agent_name=agent_name,
                        shore_pass_id=shore_pass_id,
                        port_name=port_to_use,
                        vessel_name=vessel.name,
                        is_verified=False,
                        status="pending"
                    )
                    db.add(new_pass)

    try:
        db.commit()
        db.refresh(profile)
    except IntegrityError:
        db.rollback()
        logger.exception("Unable to materialise manifest assignments for crew %s", profile.id)
        raise
    except Exception:
        db.rollback()
        logger.exception("Unable to materialise manifest assignments for crew %s", profile.id)
        raise

def run_signup_linkage(db: Session, profile: CrewProfile) -> Optional[str]:
    """F05-09: link exact manifest rows and propose history, recording the outcome.

    The account is already committed. A failure leaves linkage_status FAILED
    (or PENDING if even that write fails), never a silent success, and
    POST /crew/linkage/retry runs this again; both steps are idempotent.
    """
    from app.services.historical_linkage import link_historical_assignments

    profile_id = profile.id
    try:
        from app.db.models.vessel_crew import VesselCrew
        from app.services.crew_identity import (
            normalized_passport_expression, normalize_passport_number,
            normalized_person_name, persist_identity_conflict, resolved_identity_decision,
        )
        from app.services.crew_reference import normalize_nationality

        # A claimed passport cannot override a contradictory manifest name.
        candidates = db.query(VesselCrew).filter(
            normalized_passport_expression(VesselCrew.passport_number) == normalize_passport_number(profile.passport_number)
        ).all() if profile.passport_number else []
        for manifest in candidates:
            if normalize_nationality(manifest.nationality) != normalize_nationality(profile.nationality):
                continue
            proposed = normalized_person_name(profile.full_name).replace(".", "").split()
            recorded = normalized_person_name(manifest.name).replace(".", "").split()
            remaining = list(recorded)
            for name in sorted(proposed, key=len, reverse=True):
                match = next((word for word in remaining if word == name), None)
                if match is None:
                    match = next((word for word in remaining if (len(word) == 1 or len(name) == 1) and word[0] == name[0]), None)
                if match is None:
                    break
                remaining.remove(match)
            else:
                if not remaining and proposed:
                    continue
            proposed_identity = {"name": profile.full_name, "nationality": profile.nationality,
                                 "passport_number": profile.passport_number}
            decided, selected = resolved_identity_decision(db, operation="SIGNUP_LINKAGE",
                vessel_id=manifest.vessel_id, passport_number=profile.passport_number,
                proposed_identity=proposed_identity)
            if decided and selected is not None and selected.id == profile.id:
                continue
            if not decided:
                persist_identity_conflict(db, operation="SIGNUP_LINKAGE", vessel_id=manifest.vessel_id,
                    passport_number=profile.passport_number, proposed_identity=proposed_identity,
                    message="Signup name contradicts the manifest. Review identity before linking.")
            profile.linkage_status = "AMBIGUOUS"
            db.commit()
            return profile.linkage_status

        sync_crew_manifest_helper(profile, db)
        # Historical registration is a proposal for evidence-backed review;
        # never auto-attach history.
        link_historical_assignments(db, profile, require_review=True)
        profile.linkage_status = "LINKED"
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("Signup linkage failed for crew %s", profile_id)
        try:
            db.query(CrewProfile).filter(CrewProfile.id == profile_id).update(
                {"linkage_status": "FAILED"}, synchronize_session=False
            )
            db.commit()
        except Exception:
            db.rollback()
    return db.query(CrewProfile.linkage_status).filter(CrewProfile.id == profile_id).scalar()


@router.post("/linkage/retry")
def retry_signup_linkage(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Bound, idempotent retry of the caller's own post-signup linkage (M04-18, M05-10)."""
    if current_user.role != "crew":
        raise HTTPException(status_code=403, detail="Only crew can retry account linkage")
    # Row lock serializes double-clicks; the loser sees LINKED and does nothing.
    profile = (
        db.query(CrewProfile)
        .filter(CrewProfile.user_id == current_user.id)
        .populate_existing()
        .with_for_update()
        .first()
    )
    if not profile:
        raise HTTPException(status_code=404, detail="Crew profile not found")
    if profile.linkage_status not in ("PENDING", "FAILED"):
        status_now = profile.linkage_status
        db.rollback()
        return {"linkage_status": status_now}
    return {"linkage_status": run_signup_linkage(db, profile)}


def _profile_identity(profile):
    return {field: (getattr(profile, field).isoformat() if isinstance(getattr(profile, field), (date, datetime)) else getattr(profile, field))
            for field in ("full_name", "nationality", "passport_number", "date_of_birth")}


def _audit_profile_identity(db, profile, actor, before, *, reason, evidence_reference=None):
    from app.db.models.shipping_company import CompanyAuditEvent
    after = _profile_identity(profile)
    if before != after:
        db.add(CompanyAuditEvent(actor_user_id=actor.id, target_type="crew_profile", target_id=profile.id,
            action="crew_identity_corrected", before_state=before, after_state=after,
            reason=reason, evidence_type="crew_identity_correction", evidence_reference=evidence_reference))


class PassportCorrectionIn(BaseModel):
    expected_passport_number: str
    passport_number: str
    nationality: str
    reason: str = Field(min_length=10, max_length=2000)
    evidence_reference: str = Field(min_length=1, max_length=255)


@router.post("/profile/identity-correction")
def correct_own_identity(body: PassportCorrectionIn, db: Session = Depends(get_db),
                         current_user: User = Depends(get_current_user)):
    if current_user.role != "crew":
        raise HTTPException(403, "Only crew can correct their identity evidence")
    profile = db.query(CrewProfile).filter_by(user_id=current_user.id).with_for_update().populate_existing().first()
    if profile is None:
        raise HTTPException(404, "Crew profile not found")
    from app.services.crew_identity import validate_passport_number, passport_already_registered, CrewIdentityConflict
    if normalize_passport_number(body.expected_passport_number) != normalize_passport_number(profile.passport_number):
        raise HTTPException(409, "The profile identity changed. Reload before correcting it.")
    try:
        passport = validate_passport_number(body.passport_number)
        nationality = normalize_nationality(body.nationality, strict=True)
        if not nationality or len(body.reason.strip()) < 10 or not body.evidence_reference.strip():
            raise ValueError("Provide nationality, a correction reason and evidence reference")
    except (ValueError, CrewIdentityConflict) as exc:
        raise HTTPException(422, str(exc)) from exc
    if passport_already_registered(db, passport, nationality=nationality, exclude_profile_id=profile.id):
        raise HTTPException(409, "This identity requires review before correction")
    before = _profile_identity(profile)
    profile.passport_number, profile.nationality = passport, nationality
    _audit_profile_identity(db, profile, current_user, before, reason=body.reason.strip(),
                            evidence_reference=body.evidence_reference.strip())
    db.commit()
    return {"message": "Identity evidence corrected", "linkage_status": run_signup_linkage(db, profile)}


@router.patch("/profile", response_model=dict)
def update_crew_profile(
    body: ProfileUpdateIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    if current_user.role != "crew":
        raise HTTPException(
            status_code=403, 
            detail=f"Only crew can update crew profile. Your role: '{current_user.role}'"
        )
    
    profile = db.query(CrewProfile).filter(CrewProfile.user_id == current_user.id).with_for_update().populate_existing().first()
    if not profile:
        raise HTTPException(status_code=404, detail="Crew profile not found")
    
    before_identity = _profile_identity(profile)
    # Partial update: only update if field is present in request
    update_data = body.model_dump(exclude_unset=True)
    # D07-R01: passport and nationality are a required pair; an edit may
    # correct either but never clear it.
    for field in ("passport_number", "nationality"):
        if field in update_data and not str(update_data[field] or "").strip():
            raise HTTPException(status_code=422, detail=f"{field.replace('_', ' ').capitalize()} cannot be cleared")
    if "nationality" in update_data:
        try:
            update_data["nationality"] = normalize_nationality(update_data["nationality"], strict=True)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    raw = update_data.get("passport_number")
    if raw is not None and normalize_passport_number(raw) != normalize_passport_number(profile.passport_number):
        raise HTTPException(422, "Use the identity-correction action with evidence to change a passport")

    if raw is not None or ("nationality" in update_data and profile.passport_number):
        # Registration refuses a passport that identifies nobody, and one that
        # already belongs to someone. Editing had neither check, so the same
        # value could simply be typed in here afterwards — which is how one
        # account ended up holding another person's passport.
        from app.services.crew_identity import (
            CrewIdentityConflict,
            passport_already_registered,
            validate_passport_number,
        )

        if raw is not None:
            try:
                passport = validate_passport_number(raw)
            except CrewIdentityConflict as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            update_data["passport_number"] = passport
        else:
            passport = profile.passport_number
        owner = passport_already_registered(
            db, passport, exclude_profile_id=profile.id,
            nationality=update_data.get("nationality") or profile.nationality)
        if owner is not None:
            # F05-06: never reveal the other account's email.
            raise HTTPException(
                status_code=409,
                detail="This passport number is already linked to another account.",
            )
    if "rank" in update_data:
        update_data["rank"] = normalize_rank(update_data["rank"]) or profile.rank
        # A crew member's own vessel choice copied the rank at sign-up; an agent's crew list keeps its own.
        db.query(CrewAssignment).filter(
            CrewAssignment.crew_profile_id == profile.id, CrewAssignment.ended_at.is_(None),
            CrewAssignment.source == SELF_SELECTED_UNMANAGED,
        ).update({"rank": update_data["rank"]}, synchronize_session=False)
    for field, value in update_data.items():
        setattr(profile, field, value)
    if update_data.get("current_port"):
        # Picking the same port again is still a fresh answer to "where are you?".
        profile.updated_at = datetime.now(timezone.utc)

    _audit_profile_identity(db, profile, current_user, before_identity, reason="Crew self-service profile correction")
    # F05-07: a profile edit never issues or changes an HPID.

    try:
        db.commit()
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))

    return {"message": "Profile updated successfully"}

NO_ACTIVE_CALL_REASON = "No active port call is available. Select your current vessel or contact your agent."


@router.get("/profile", response_model=CrewProfileOut)
def get_crew_profile(
    crew_assignment_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    profile = db.query(CrewProfile).filter(CrewProfile.user_id == current_user.id).first()
    if not profile:
        raise HTTPException(status_code=404, detail="Crew profile not found")
        
    from app.db.models.vessel import Vessel
    from app.services.assignment_source import is_agent_attested
    from app.services.historical_context import (
        active_vessel_call, last_agent_assignment_for_profile, last_assignment_for_profile,
        port_without_current_call, selected_assignment_for_profile,
    )
    from app.services.shore_leave_eligibility import shore_leave_decision
    from app.services.vessel_lifecycle import call_is_current, effective_vessel_status

    try:
        try:
            assignment = selected_assignment_for_profile(db, profile, crew_assignment_id)
        except ValueError:
            # A saved selection that has ended never hides the current assignment.
            if crew_assignment_id is None or not db.query(CrewAssignment.id).filter(
                CrewAssignment.id == crew_assignment_id, CrewAssignment.crew_profile_id == profile.id,
            ).first():
                raise
            assignment = selected_assignment_for_profile(db, profile, None)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    # F05-07: the legacy profile alias stays private; only an own assignment's ref is shown.
    output = CrewProfileOut.model_validate(profile).model_copy(update={"hpid": None})
    # The port Home and Supplies share while no assignment is current.
    idle_port = port_without_current_call(profile, last_assignment_for_profile(db, profile))
    last_agent = None
    if assignment is None:
        last_agent = last_agent_assignment_for_profile(db, profile)
        # Resolved from the selected vessel id rather than the profile's vessel
        # *name*: the list spans every port now, and two ships can share a name.
        selected = (
            db.query(Vessel).filter(Vessel.id == profile.selected_vessel_id).first()
            if profile.selected_vessel_id else None
        )
        selected_call = active_vessel_call(db, selected, create=False)
        if selected_call is not None:
            # A self-selected booking context, or a confirmed sign-off, on this very call.
            assignment = db.query(CrewAssignment).filter(
                CrewAssignment.vessel_call_id == selected_call.id,
                CrewAssignment.crew_profile_id == profile.id,
                or_(CrewAssignment.ended_at.is_(None), CrewAssignment.signed_off_at.isnot(None)),
            ).order_by(CrewAssignment.id.desc()).first()
        elif last_agent is not None and (selected is None or last_agent.vessel_call.vessel_id == selected.id):
            assignment = last_agent
    if assignment is None:
        # Founder rules A-C (22 Dec 2026): an agency's vessel waits for its agent, a
        # vessel no agency runs needs no card, and outside the call there is no port call.
        selected_agency = None
        if selected is not None:
            selected_agency = selected.agency_name
            if not selected_agency and selected.agent and getattr(
                selected.agent, "agent_profile", None
            ):
                selected_agency = selected.agent.agent_profile.agency_name
        agency_managed = is_partnered_agency(selected_agency)
        current = selected_call is not None
        return output.model_copy(update={
            "current_port": idle_port,
            "vessel": selected.name if selected else output.vessel,
            "mapping_status": "Unmapped",
            "shore_pass_eligible": False,
            "agency_name": selected_agency or "Other",
            "has_partnered_agency": agency_managed,
            "vessel_exists": selected is not None,
            "shore_leave_status": ("PENDING" if agency_managed else None) if current else ("NO_ACTIVE_CALL" if selected else None),
            # Waiting on an agent is still not permission to book a cab.
            "cab_booking_locked": agency_managed or not current,
            "current_port_call": current,
            "vessel_context": "selected",
            "last_agent_assigned_vessel": last_agent.vessel_call.vessel_name if agency_managed and last_agent else None,
            "eligibility_reason": None if current and not agency_managed else ("Your agent has not added you to this port call's crew list." if current else NO_ACTIVE_CALL_REASON),
            "vessel_status": effective_vessel_status(selected) if selected else None,
        })

    call = assignment.vessel_call
    if call is None:
        raise HTTPException(status_code=409, detail="The vessel assignment has no port-call context")
    vessel = call.vessel
    manifest = assignment.vessel_crew
    agency_name = call.agency_name or "Other"
    decision = shore_leave_decision(db, assignment)
    current = call_is_current(call) and assignment.ended_at is None and assignment.signed_off_at is None
    if not current:
        last_agent = last_agent or last_agent_assignment_for_profile(db, profile)
    partnered = is_partnered_agency(agency_name)
    return output.model_copy(update={
        "hpid": assignment.public_ref,
        "sos_email": assignment.emergency_email,
        "current_port": call.port_name if current else idle_port,
        "vessel": call.vessel_name,
        "vessel_imo": call.imo_number,
        "vessel_type": vessel.vessel_type if vessel else None,
        "berth_assignment": vessel.berth_assignment if vessel else None,
        "eta": call.eta,
        "etd": call.etd,
        "vessel_status": effective_vessel_status(vessel) if vessel else call.status,
        "expiry_date": manifest.expiry_date if manifest else None,
        "mapping_status": manifest.status if manifest else "Mapped",
        "shore_pass_eligible": decision.eligible and decision.status == "ELIGIBLE",
        "agency_name": agency_name,
        "has_partnered_agency": partnered,
        "vessel_exists": vessel is not None,
        # A closed membership is history, whatever its eligibility was.
        "shore_leave_status": decision.status if current else "NO_ACTIVE_CALL",
        "cab_booking_locked": not decision.eligible,
        "current_port_call": current,
        "vessel_context": ("current" if is_agent_attested(assignment.source) else "selected") if current else (
            "last_assigned" if is_agent_attested(assignment.source) else "selected"),
        "last_agent_assigned_vessel": last_agent.vessel_call.vessel_name if last_agent and (
            partnered or is_agent_attested(assignment.source)) else None,
        "assignment_source": assignment.source,
        "eligibility_reason": decision.reason if current else NO_ACTIVE_CALL_REASON,
        "shore_pass_valid_until": decision.valid_until,
    })

class SOSConfigIn(BaseModel):
    crew_assignment_id: Optional[int] = Field(default=None, gt=0)
    sos_email: EmailStr

class SOSTriggerIn(BaseModel):
    trip_id: str = Field(min_length=1, max_length=64)
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)
    location_captured_at: AwareDatetime
    location_accuracy_m: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False)
    client_request_id: Optional[str] = Field(default=None, pattern=r"^[A-Za-z0-9_-]{8,64}$")


class SosEligibilityOut(BaseModel):
    eligible: bool
    reason: Optional[str] = None
    trip_id: Optional[str] = None
    email_configured: bool

class SosActiveOut(BaseModel):
    active: bool
    id: Optional[int] = None
    status: Optional[str] = None
    status_version: Optional[int] = None
    delivery_summary: Optional[dict] = None
    created_at: Optional[datetime] = None
    port_name: Optional[str] = None
    vessel: Optional[str] = None
    lat: Optional[float] = None
    lng: Optional[float] = None
    trip_id: Optional[str] = None

class SosCancelOut(BaseModel):
    status: str
    message: str

class SosCancelIn(BaseModel):
    sos_id: int = Field(gt=0)
    status_version: int = Field(gt=0)

class FeedbackIn(BaseModel):
    message: str

@router.post("/sos-config", response_model=dict)
def update_sos_config(
    body: SOSConfigIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    if current_user.role != "crew":
        raise HTTPException(status_code=403, detail="Only crew can update SOS config")
    
    profile = db.query(CrewProfile).filter(CrewProfile.user_id == current_user.id).first()
    if not profile:
        raise HTTPException(status_code=404, detail="Crew profile not found")
        
    from app.services.historical_context import selected_assignment_for_profile

    try:
        assignment = selected_assignment_for_profile(
            db, profile, body.crew_assignment_id
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    if assignment is None:
        raise HTTPException(
            status_code=409,
            detail="No active vessel assignment is available for SOS configuration",
        )
    assignment.emergency_email = str(body.sos_email).strip()
    try:
        db.commit()
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))
        
    return {
        "message": "SOS config updated successfully",
        "sos_email": assignment.emergency_email,
        "crew_assignment_id": assignment.id,
    }


def _active_sos_bookings(db: Session, crew_profile_id: int) -> list[CabBooking]:
    from app.db.models.cab_booking import BookingStatus

    return (
        db.query(CabBooking)
        .filter(
            CabBooking.crew_id == crew_profile_id,
            CabBooking.status.in_([
                BookingStatus.DRIVER_ASSIGNED,
                BookingStatus.DRIVER_ACCEPTED,
                BookingStatus.ON_TRIP,
            ]),
        )
        .order_by(CabBooking.created_at.desc(), CabBooking.id.desc())
        .all()
    )


def _active_sos_booking_for_trip(
    db: Session, crew_profile_id: int, trip_id: str
) -> Optional[CabBooking]:
    requested = (trip_id or "").strip()
    if not requested:
        return None
    return next(
        (
            row
            for row in _active_sos_bookings(db, crew_profile_id)
            if row.booking_id == requested
        ),
        None,
    )


@router.get("/sos/eligibility", response_model=SosEligibilityOut)
def get_sos_eligibility(
    trip_id: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if current_user.role != "crew":
        raise HTTPException(status_code=403, detail="Only crew can check SOS eligibility")
    profile = db.query(CrewProfile).filter(CrewProfile.user_id == current_user.id).first()
    if not profile:
        raise HTTPException(status_code=404, detail="Crew profile not found")

    active_bookings = _active_sos_bookings(db, profile.id)
    active_booking = (
        _active_sos_booking_for_trip(db, profile.id, trip_id)
        if trip_id
        else (active_bookings[0] if len(active_bookings) == 1 else None)
    )
    if active_booking is None and len(active_bookings) > 1 and not trip_id:
        return {
            "eligible": False,
            "reason": "Select an active trip before using SOS.",
            "trip_id": None,
            # This flag describes the selected operational context. With no
            # selected trip there is intentionally no single SOS address.
            "email_configured": False,
        }

    assignment = active_booking.crew_assignment if active_booking else None
    emergency_email = (
        (assignment.emergency_email or "").strip() if assignment else ""
    )
    email_configured = bool(
        (current_user.email or "").strip() and emergency_email
    )
    reason = None
    if not email_configured:
        reason = "A crew email and ship SOS email are required."
    elif active_booking is None:
        reason = "SOS is available only when you have an active trip."

    return {
        "eligible": reason is None,
        "reason": reason,
        "trip_id": active_booking.booking_id if active_booking else None,
        "email_configured": email_configured,
    }

@router.get("/sos/active", response_model=SosActiveOut)
def get_active_sos(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    if current_user.role != "crew":
        raise HTTPException(status_code=403, detail="Only crew can view SOS status")

    active = db.query(CrewSos).filter(
        CrewSos.user_id == current_user.id,
        CrewSos.status.in_(["ACTIVE", "ACKNOWLEDGED"]),
    ).order_by(CrewSos.created_at.desc()).first()

    if not active:
        return {"active": False}

    from app.services.sos_delivery_store import summary as delivery_summary
    return {
        "active": True,
        "id": active.id,
        "status": active.status,
        "status_version": active.status_version,
        "delivery_summary": delivery_summary(db, active.id),
        "created_at": active.created_at,
        "port_name": active.port_name,
        "vessel": active.vessel,
        "lat": active.lat,
        "lng": active.lng,
        "trip_id": active.trip_id,
    }

@router.post("/sos/cancel", response_model=SosCancelOut)
def cancel_active_sos(
    body: SosCancelIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    if current_user.role != "crew":
        raise HTTPException(status_code=403, detail="Only crew can cancel SOS")

    active = db.query(CrewSos).filter(
        CrewSos.id == body.sos_id,
        CrewSos.user_id == current_user.id,
    ).with_for_update().populate_existing().first()

    if not active:
        raise HTTPException(status_code=404, detail="SOS request not found")
    current_state = {"X-SOS-Status": active.status, "X-SOS-Status-Version": str(active.status_version)}
    if body.status_version != active.status_version:
        raise HTTPException(status_code=409, detail="SOS status changed. Refresh before trying again.", headers=current_state)
    if active.status not in {"ACTIVE", "ACKNOWLEDGED"}:
        raise HTTPException(status_code=409, detail="This SOS request is no longer active", headers=current_state)

    active.status = "CANCELLED"
    active.status_version += 1
    active.cancelled_at = utc_now()
    from app.services.sos_delivery_store import stop_pending
    stop_pending(db, active.id)
    db.add(CrewSosTimelineEvent(
        sos_id=active.id,
        source="crew",
        event_type="CANCELLED",
        label="SOS cancelled by crew",
        actor_name=getattr(current_user, "name", None),
        actor_user_id=current_user.id,
        actor_role=current_user.role,
        status_version=active.status_version,
    ))
    try:
        db.commit()
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))

    return {"status": "cancelled", "message": "SOS request cancelled"}

@router.post("/trigger-sos")
def trigger_sos(
    body: SOSTriggerIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Trigger an SOS alert.
    Sends notification to:
    1. Ship's configured SOS email
    2. HeyPorts support
    """
    if current_user.role != "crew":
        raise HTTPException(status_code=403, detail="Only crew can trigger SOS")
        
    profile = db.query(CrewProfile).filter(CrewProfile.user_id == current_user.id).first()
    if not profile:
        raise HTTPException(status_code=404, detail="Crew profile not found")

    owner = db.query(User.id).filter(User.id == current_user.id).with_for_update().first()
    if owner is None:
        raise HTTPException(status_code=401, detail="User not found")
    if body.client_request_id:
        prior = db.query(CrewSos).filter(
            CrewSos.user_id == current_user.id,
            CrewSos.client_request_id == body.client_request_id,
        ).first()
        if prior:
            if prior.trip_id != body.trip_id.strip():
                raise HTTPException(status_code=409, detail="SOS request key belongs to another trip")
            return {"status": "success", "message": "SOS recorded. Alert delivery is not confirmed; contact emergency services directly.",
                    "id": prior.id, "case_status": prior.status, "incident_id": None, "trip_id": prior.trip_id}

    active = db.query(CrewSos).filter(
        CrewSos.user_id == current_user.id,
        CrewSos.status.in_(["ACTIVE", "ACKNOWLEDGED"]),
    ).order_by(CrewSos.created_at.desc()).first()
    if active:
        raise HTTPException(status_code=409, detail="An active SOS request already exists")

    age = utc_now() - body.location_captured_at
    if age > timedelta(seconds=60) or age < timedelta(seconds=-5):
        raise HTTPException(status_code=400, detail="A fresh device location is required")

    if not (current_user.email or "").strip():
        raise HTTPException(status_code=400, detail="Crew email is required for SOS")
    # The submitted trip selects the exact assignment. A profile-level email
    # cannot safely identify the ship when this person sails on two vessels.
    requested_trip_id = body.trip_id.strip()
    active_booking = _active_sos_booking_for_trip(
        db, profile.id, requested_trip_id
    )
    if active_booking is None:
        raise HTTPException(
            status_code=400,
            detail="SOS requires an existing active trip belonging to this crew member",
        )
    assignment = active_booking.crew_assignment
    emergency_email = (
        (assignment.emergency_email or "").strip() if assignment else ""
    )
    if not emergency_email:
        raise HTTPException(status_code=400, detail="Ship SOS email is not configured")

    port_name = active_booking.port
    from app.services.historical_context import event_context

    historical = event_context(db, booking=active_booking, profile=profile)
    vessel_snapshot = (
        historical["vessel_call"].vessel_name
        if historical["vessel_call"]
        else None
    )

    # Record SOS request
    new_sos = CrewSos(
        user_id=current_user.id,
        crew_profile_id=profile.id,
        cab_booking_id=active_booking.id,
        vessel_call_id=(
            historical["vessel_call"].id if historical["vessel_call"] else None
        ),
        vessel_id=historical["vessel_id"],
        agency_id=historical["agency_id"],
        crew_assignment_id=historical["crew_assignment_id"],
        port_id=historical["port_id"],
        context_resolution=historical["context_resolution"],
        trip_id=active_booking.booking_id,
        client_request_id=body.client_request_id,
        crew_email=current_user.email.strip(),
        sos_email=emergency_email,
        port_name=port_name,
        vessel=vessel_snapshot,
        lat=body.lat,
        lng=body.lng,
        location_captured_at=body.location_captured_at,
        location_accuracy_m=body.location_accuracy_m,
        status="ACTIVE",
    )
    db.add(new_sos)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        constraint = getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
        if constraint in {"uq_crew_sos_active_owner", "uq_crew_sos_owner_request"} or str(exc.orig) in {
            "UNIQUE constraint failed: crew_sos_requests.user_id",
            "UNIQUE constraint failed: crew_sos_requests.user_id, crew_sos_requests.client_request_id",
        }:
            raise HTTPException(status_code=409, detail="An active SOS request already exists")
        raise
    db.add(CrewSosTimelineEvent(
        sos_id=new_sos.id,
        source="system",
        event_type="TRIGGERED",
        label="SOS triggered by crew",
        detail="Active trip verified by the server; location reported by the device.",
        actor_name=profile.full_name,
        actor_user_id=current_user.id,
        actor_role=current_user.role,
        status_version=new_sos.status_version,
    ))

    location_text = "this location"
    if body.lat is not None and body.lng is not None:
        location_text = f"this location ({body.lat}, {body.lng})"

    sos_notification = Notification(
        title="SOS Alert",
        message=(
            f"Crew member {profile.full_name} raised SOS in {location_text}. "
            "If you are nearby please get in touch."
        ),
        port_name=port_name or None,
        vessel=vessel_snapshot or None,
        audience_type="sos",
        created_by=current_user.id,
        sos_id=new_sos.id,
    )
    db.add(sos_notification)

    from app.services.sos_delivery_intents import create_intents
    create_intents(db, new_sos, active_booking, current_user, profile)

    # An SOS is deliberately NOT mirrored into an Incident row.
    #
    # It used to be, "for Super Admin tracking", but superadmins already get the
    # full SOS list from GET /api/v1/sos/admin, and agents get their own from
    # the safety summary — both read CrewSos directly. The mirror only created
    # a second record of one event: the SOS showed up in Incident Management
    # alongside the SOS page, it inflated the open-incident counts, and because
    # nothing linked the two, closing the SOS left its twin sitting open
    # forever. The vessel report feed reads CrewSos too, so the vessel page
    # labelled the event "Incident" instead of "SOS".
    try:
        db.commit()
    except Exception as exc:
        db.rollback()
        logger.error("SOS record commit failed error_type=%s", type(exc).__name__)
        raise HTTPException(status_code=500, detail="Failed to record SOS")


    return {
        "status": "success",
        "message": "SOS recorded. Alert delivery is not confirmed; contact emergency services directly.",
        "id": new_sos.id,
        "case_status": new_sos.status,
        "incident_id": None,
        "trip_id": active_booking.booking_id,
    }

@router.post("/feedback")
def submit_feedback(
    body: FeedbackIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Retain the general feedback API without creating a safety incident."""
    from app.api.v1.routes_welfare import SurveyIn, submit
    message = body.message.strip()
    if not message or len(message) > 5000:
        raise HTTPException(status_code=422, detail="Enter a feedback message of 1 to 5,000 characters.")
    submit(SurveyIn(message=message), db=db, actor=current_user)
    return {"status": "success", "message": "Feedback received"}

class GenerateShorePassIn(BaseModel):
    crew_assignment_id: Optional[int] = Field(default=None, gt=0)
    port_name: Optional[str] = None
    vessel_name: Optional[str] = None

@router.post("/generate-shorepass", response_model=Optional[ShorePassOut])
def generate_shorepass(
    body: GenerateShorePassIn = GenerateShorePassIn(),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    if current_user.role != "crew":
        raise HTTPException(
            status_code=403, 
            detail=f"Only crew can generate shore pass. Your role: '{current_user.role}'"
        )
    
    profile = db.query(CrewProfile).filter(CrewProfile.user_id == current_user.id).first()
    if not profile:
        raise HTTPException(status_code=404, detail="Crew profile not found")
    
    from app.services.historical_context import selected_assignment_for_profile

    try:
        assignment = selected_assignment_for_profile(
            db, profile, body.crew_assignment_id
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    if assignment is None:
        raise HTTPException(status_code=409, detail="No active vessel assignment is available")
    call = _assignment_call_or_conflict(assignment)
    port = call.port_name
    vessel = call.vessel_name
    if not vessel:
        raise HTTPException(
            status_code=409,
            detail="The selected vessel assignment has no vessel context",
        )
    # Caller-supplied labels are display hints only and may not select another
    # operational context.
    if body.vessel_name and body.vessel_name.strip().lower() != vessel.strip().lower():
        raise HTTPException(status_code=409, detail="Vessel does not match selected assignment")
    if body.port_name and port and body.port_name.strip().lower() != port.strip().lower():
        raise HTTPException(status_code=409, detail="Port does not match selected assignment")
    agency_name = call.agency_name

    if not port:
        raise HTTPException(
            status_code=409,
            detail="The selected vessel assignment has no port context",
        )

    if not is_partnered_agency(agency_name):
        return None

    # Derive agent name from port (e.g. "port_singapore" -> "Singapore Port Authority")
    port_display = port.replace("port_", "").replace("_", " ").title()
    agent_name = f"{port_display} Port Authority"

    # Build unique shore pass ID: port code + vessel code + random
    port_code = port.replace("port_", "")[:3].upper()          # e.g. "SIN"
    vessel_code = vessel.replace("vessel_", "V")[:3].upper()   # e.g. "V1"
    random_suffix = uuid.uuid4().hex[:8].upper()
    shore_pass_id = f"SP-{port_code}-{vessel_code}-{random_suffix}"

    # F05-07: no profile HPID is issued here; the pass shows its assignment's public_ref.

    # Generate shore pass. F06-04: take the same exact-assignment locks, in the
    # same order, as verify/agent review, so concurrent generates serialize and
    # the loser returns the winner's pass instead of a second pending one.
    from app.services.shore_leave_eligibility import lock_shore_leave_context
    _, locked_passes = lock_shore_leave_context(db, assignment.id)
    existing = next((p for p in locked_passes if p.crew_profile_id == profile.id), None)
    if existing:
        return existing

    new_pass = ShorePass(
        crew_profile_id=profile.id,
        crew_assignment_id=assignment.id,
        vessel_call_id=assignment.vessel_call_id,
        agent_name=agent_name,
        shore_pass_id=shore_pass_id,
        port_name=port,
        vessel_name=vessel,
        out_time=None,
        in_time=None,
        expires_at=None,
        is_verified=False,
        status="pending"
    )
    
    db.add(new_pass)
    try:
        db.commit()
        db.refresh(new_pass)
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    
    return new_pass

@router.get("/shorepass", response_model=Optional[ShorePassOut])
def get_current_shorepass(
    crew_assignment_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    profile = db.query(CrewProfile).filter(CrewProfile.user_id == current_user.id).first()
    if not profile:
        return None

    from app.services.historical_context import selected_assignment_for_profile
    try:
        assignment = selected_assignment_for_profile(db, profile, crew_assignment_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    if assignment is None:
        return None
    call = _assignment_call_or_conflict(assignment)
    agency_name = call.agency_name

    if not is_partnered_agency(agency_name):
        return None

    last_pass = db.query(ShorePass).filter(
        ShorePass.crew_profile_id == profile.id,
        ShorePass.crew_assignment_id == assignment.id,
    ).order_by(ShorePass.created_at.desc()).first()
    return last_pass

@router.get("/shorepass/eligibility")
def check_shorepass_eligibility(
    crew_assignment_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Check if the crew member's vessel is managed by any agent.
    Returns under_agent=true only if the vessel name AND the crew's HPID
    are both found in some agent's vessel_crew mapping AND agency is NOT 'Other'.
    """
    if current_user.role != "crew":
        return {"under_agent": False, "agent_name": None}

    profile = db.query(CrewProfile).filter(CrewProfile.user_id == current_user.id).first()
    if not profile:
        return {"under_agent": False, "agent_name": None}
    from app.services.historical_context import selected_assignment_for_profile
    try:
        assignment = selected_assignment_for_profile(db, profile, crew_assignment_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    if assignment is None:
        return {"under_agent": False, "agent_name": None}
    call = _assignment_call_or_conflict(assignment)
    agency_name = call.agency_name

    if not is_partnered_agency(agency_name):
        return {"under_agent": False, "agent_name": None}

    from app.services.shore_leave_eligibility import shore_leave_decision
    decision = shore_leave_decision(db, assignment)
    return {
        "under_agent": True,
        "agent_name": agency_name,
        "crew_assignment_id": assignment.id,
        "eligible": decision.eligible,
        "shore_leave_status": decision.status,
        "reason": decision.reason,
        "valid_until": decision.valid_until,
    }

@router.post("/shorepass/{pass_id}/verify", response_model=ShorePassOut)
def verify_shorepass(
    pass_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    profile = db.query(CrewProfile).filter(CrewProfile.user_id == current_user.id).first()
    if not profile:
        raise HTTPException(status_code=404, detail="Crew profile not found")
    
    shore_pass = db.query(ShorePass).filter(
        ShorePass.id == pass_id,
        ShorePass.crew_profile_id == profile.id
    ).populate_existing().first()

    if not shore_pass:
        raise HTTPException(status_code=404, detail="Shore pass not found")

    from app.db.models.crew_assignment import CrewAssignment
    from app.services.shore_leave_eligibility import shore_leave_decision, lock_shore_leave_context
    assignment_id = db.query(CrewAssignment.id).filter(
        CrewAssignment.id == shore_pass.crew_assignment_id,
        CrewAssignment.crew_profile_id == profile.id,
        CrewAssignment.vessel_call_id == shore_pass.vessel_call_id,
    ).scalar()
    assignment, passes = lock_shore_leave_context(db, assignment_id)
    if not passes or passes[0].id != shore_pass.id:
        raise HTTPException(409, "This shore pass is historical or has been superseded")
    shore_pass = passes[0]
    if shore_pass.crew_profile_id != profile.id:
        raise HTTPException(404, "Shore pass not found")
    decision = shore_leave_decision(db, assignment, lock_pass=True)
    if not decision.eligible or decision.status != "ELIGIBLE":
        raise HTTPException(409, decision.reason or "Shore leave is not currently authorized")
    
    # Auto-match / Verify logic
    shore_pass.status = "approved"
    shore_pass.is_verified = True
    # F06-09: verifying the app card is not leaving or returning to the ship,
    # so out_time/in_time (movement evidence) are left exactly as they were.
    shore_pass.expires_at = decision.valid_until

    try:
        db.commit()
        db.refresh(shore_pass)
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    
    return shore_pass

@router.get("/shorepass/history", response_model=List[ShorePassOut])
def get_shorepass_history(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get all shore passes for the current user (newest first)"""
    profile = db.query(CrewProfile).filter(CrewProfile.user_id == current_user.id).first()
    if not profile:
        return []

    passes = page_all(
        db.query(ShorePass)
        .filter(ShorePass.crew_profile_id == profile.id)
        .order_by(ShorePass.created_at.desc()),
        collection="routes_crew.get_shorepass_history.0",
        label="Shorepass history",
    )
    return passes

# ─── Provider-type bridge ─────────────────────────────────────────────────────
# pricing_controls tables use plural keys (partner_drivers / aggregators).
# AggregatorProfile.provider_type and booking_service use singular keys
# (partnered_driver / aggregator).
# This mapping bridges the two domains so availability checks use the right key.
_PRICING_TYPE_TO_BOOKING: dict[str, str] = {
    "partner_drivers": "partnered_driver",
    "aggregators": "aggregator",
}
# Booking ride class → pricing rule provider_type (the same pairing /cab/options uses).
_RIDE_TYPE_TO_PRICING: dict[str, str] = {
    "flexible_ride": "partner_drivers",
    "guaranteed_coordinated_ride": "aggregators",
}


def _has_active_provider_for_port(
    db: Session,
    port_id: int,
    booking_provider_type: str,
) -> bool:
    """Return True if at least one Active AggregatorProfile with active drivers
    exists for the given port and provider type."""
    from app.db.models.aggregator_profile import AggregatorProfile
    from sqlalchemy.orm import joinedload as _jl

    providers = (
        db.query(AggregatorProfile)
        .options(_jl(AggregatorProfile.drivers))
        .filter(
            AggregatorProfile.operating_port_id == port_id,
            AggregatorProfile.provider_type == booking_provider_type,
            AggregatorProfile.status == "Active",
        )
        .all()
    )
    return any(
        any((d.status or "").lower() != "offline" for d in (p.drivers or []))
        for p in providers
    )


def _vehicle_has_provider(
    db: Session,
    port_id: int,
    booking_provider_type: str,
    vehicle_code: str,
    vehicle_name: str,
) -> bool:
    """Return True if at least one active driver at this port and provider type
    carries a matching vehicle."""
    from app.db.models.aggregator_profile import AggregatorProfile
    from sqlalchemy.orm import joinedload as _jl

    providers = (
        db.query(AggregatorProfile)
        .options(_jl(AggregatorProfile.drivers))
        .filter(
            AggregatorProfile.operating_port_id == port_id,
            AggregatorProfile.provider_type == booking_provider_type,
            AggregatorProfile.status == "Active",
        )
        .all()
    )
    for provider in providers:
        for driver in provider.drivers or []:
            if not driver_on_duty(driver):
                continue
            if vehicle_category_matches(db, port_id, vehicle_code, vehicle_name, driver.vehicle_type):
                return True
    return False


def _build_cab_options_for_provider(
    db: Session,
    port_id: int,
    ride_type_obj: "PricingRideType",
    pricing_provider_type: str,   # key used in PricingRule.provider_type  e.g. "partner_drivers"
    booking_ride_type: str,        # value to put in CabVehiclePricing.ride_type e.g. "flexible_ride"
    distance_km: float,
    duration_minutes: Optional[int] = None,
    estimate_minutes: Optional[float] = None,
    classification: Optional[str] = None,
    call_id: Optional[int] = None,
    lock_rules: bool = False,
) -> List[CabVehiclePricing]:
    """
    Return one CabVehiclePricing per vehicle for the given provider type and port.

    Steps:
    1. Resolve the booking-system provider_type from the pricing provider_type.
    2. Quick check: if no active provider of this type exists at the port, return [].
    3. Pull all active, non-archived PricingRules for (port, ride_type, provider_type).
    4. For each vehicle category keep the cheapest rule.
    5. Filter out vehicles for which no active driver at this port can serve
       (provider has matching vehicle type on any active driver).
    """
    booking_provider_type = _PRICING_TYPE_TO_BOOKING.get(pricing_provider_type, pricing_provider_type)

    provider_setting = (
        db.query(PricingProviderSetting)
        .filter(
            PricingProviderSetting.port_id == port_id,
            PricingProviderSetting.ride_type_id == ride_type_obj.id,
            PricingProviderSetting.provider_type == pricing_provider_type,
        )
        .first()
    )
    if provider_setting is not None:
        if not bool(provider_setting.is_active):
            return []
        # Superadmin minimum duration guard for this provider type.
        if duration_minutes and provider_setting.minimum_bookable_hours:
            min_minutes = int(round(float(provider_setting.minimum_bookable_hours) * 60))
            if duration_minutes < min_minutes:
                return []
        cfg = provider_setting.config or {}
        if isinstance(cfg, dict):
            allow_package = cfg.get("allow_package_trips")
            if allow_package is False:
                return []

    # Every quote needs a currently serving provider, including package trips.
    if not _has_active_provider_for_port(db, port_id, booking_provider_type):
        return []

    selected_duration: Optional[PricingDuration] = None
    duration_is_visible = True
    vehicle_visibility_by_id: dict[int, bool] = {}
    duration_minutes_value = duration_minutes if duration_minutes and duration_minutes > 0 else None
    if bool(getattr(ride_type_obj, "supports_duration", False)):
        if duration_minutes_value is None:
            return []
        durations = (
            db.query(PricingDuration)
            .filter(
                PricingDuration.port_id == port_id,
                PricingDuration.ride_type_id == ride_type_obj.id,
                PricingDuration.is_active.is_(True),
            )
            .all()
        )
        if not durations:
            return []
        selected_duration = next((d for d in durations if d.duration_minutes == duration_minutes_value), None)
        if selected_duration is None:
            return []

        duration_visibility = (
            db.query(PricingDurationVisibility)
            .filter(
                PricingDurationVisibility.port_id == port_id,
                PricingDurationVisibility.ride_type_id == ride_type_obj.id,
                PricingDurationVisibility.provider_type == pricing_provider_type,
                PricingDurationVisibility.duration_id == selected_duration.id,
            )
            .first()
        )
        # If a row exists, honor it. If no row exists, default to visible for
        # backward compatibility on ports that have not configured visibility yet.
        if duration_visibility is not None:
            duration_is_visible = bool(duration_visibility.is_visible)
        if not duration_is_visible:
            return []

        vehicle_visibility_rows = (
            db.query(PricingVehicleVisibility)
            .filter(
                PricingVehicleVisibility.port_id == port_id,
                PricingVehicleVisibility.ride_type_id == ride_type_obj.id,
                PricingVehicleVisibility.provider_type == pricing_provider_type,
                PricingVehicleVisibility.duration_id == selected_duration.id,
            )
            .all()
        )
        vehicle_visibility_by_id = {
            row.vehicle_category_id: bool(row.is_visible)
            for row in vehicle_visibility_rows
        }

    rules_query = (
        db.query(PricingRule, PricingVehicleCategory)
        .join(PricingVehicleCategory, PricingVehicleCategory.id == PricingRule.vehicle_category_id)
        .filter(
            PricingRule.port_id == port_id,
            PricingRule.vessel_classification == tariff_class(db, port_id, classification),
            PricingRule.ride_type_id == ride_type_obj.id,
            PricingRule.provider_type == pricing_provider_type,
            PricingRule.is_active.is_(True),
            PricingRule.is_archived.is_(False),
            PricingVehicleCategory.is_active.is_(True),
        )
    )
    rules_query = rules_query.order_by(PricingRule.id)
    if lock_rules:
        rules_query = rules_query.with_for_update(read=True, of=PricingRule)
    if selected_duration:
        rules = rules_query.filter(PricingRule.duration_id == selected_duration.id).all()
        # Backward compatibility: if this duration has no explicit rules,
        # fall back to generic (duration_id is NULL) rules.
        if not rules:
            rules = rules_query.filter(PricingRule.duration_id.is_(None)).all()
    else:
        rules = rules_query.filter(PricingRule.duration_id.is_(None)).all()

    best = {}
    for rule, vehicle in rules:
        minutes = float(estimate_minutes if estimate_minutes is not None else (duration_minutes_value or 0))
        terms = quote_components(rule, ride_type_obj.pricing_mode, distance_km, minutes,
                                  selected_duration.duration_minutes if selected_duration else None)
        final = terms["final_customer_price"]
        existing = best.get(vehicle.id)
        if existing is None or final < existing[0]:
            best[vehicle.id] = (final, rule, vehicle, terms)

    result = []
    for final_price, rule, vehicle, terms in sorted(best.values(), key=lambda x: x[0]):
        if selected_duration and vehicle_visibility_by_id:
            if vehicle_visibility_by_id.get(vehicle.id) is False:
                continue
        # Per-vehicle availability: only include if a matching driver exists at this port
        if not _vehicle_has_provider(db, port_id, booking_provider_type, vehicle.code, vehicle.name):
            continue
        result.append(
            CabVehiclePricing(
                vehicle_code=vehicle.code,
                vehicle_name=vehicle.name,
                seating_capacity=vehicle.seating_capacity,
                icon_url=vehicle.icon_url,
                description=vehicle.description,
                estimated_price=final_price,
                distance_km=round(distance_km, 2),
                base_fare=float(rule.base_fare or 0),
                minimum_fare=rule.minimum_fare,
                price_per_km=rule.price_per_km,
                price_per_minute=rule.price_per_minute,
                free_waiting_minutes=rule.free_waiting_minutes,
                extra_waiting_charge_per_min=rule.extra_waiting_charge,
                cancellation_fee=rule.cancellation_fee,
                included_km=rule.included_km,
                price_per_extra_km=rule.price_per_extra_km,
                price_per_extra_minute=rule.price_per_extra_minute,
                price_per_extra_hour=rule.price_per_extra_hour,
                price_per_extra_stop=rule.price_per_extra_stop,
                platform_commission_pct=rule.platform_commission_pct,
                adjustments=rule.adjustments or [],
                ride_type=booking_ride_type,
                quote_reference=_quote_reference(call_id, classification, rule, vehicle, final_price, duration_minutes),
                commercial_terms=terms,
                pricing_rule_id=rule.id,
                pricing_rule_version=rule.version,
                included_minutes=selected_duration.duration_minutes if selected_duration else None,
            )
        )
    return result


def _resolve_server_side_fare(
    db: Session,
    *,
    pickup_lat: float,
    pickup_lng: float,
    drop_lat: float,
    drop_lng: float,
    port_value: Optional[str],
    booking_ride_type: str,
    vehicle_type: str,
    vehicle_name: str,
    trip_type: str = "coordinated_transfer",
    quote_out: Optional[dict] = None,
    distance_km_hint: float = 0,
    package_duration_minutes: Optional[int] = None,
    classification: Optional[str] = None,
    call_id: Optional[int] = None,
) -> tuple[Optional[float], float]:
    """`quote_out`, when given, receives the matched rule's frozen quote (F07-01).

    Without coordinates (all zero) the trip distance the client was quoted is used.
    """
    if not any((pickup_lat, pickup_lng, drop_lat, drop_lng)) and distance_km_hint and distance_km_hint > 0:
        distance_km = float(distance_km_hint)
        estimated_minutes = _estimate_minutes_from_distance(distance_km)
    else:
        distance_km, estimated_minutes = _compute_route_metrics(pickup_lat, pickup_lng, drop_lat, drop_lng)
    resolved_port = resolve_port_for_pricing(db, port_value)
    if not resolved_port:
        return None, round(distance_km, 2)

    ride_type_obj = (
        db.query(PricingRideType)
        .filter(PricingRideType.code == trip_type, PricingRideType.is_active.is_(True))
        .first()
    )
    if not ride_type_obj:
        return None, round(distance_km, 2)

    # booking_ride_type is the ride class, not the provider type the old lookup expected.
    pricing_provider_type = _RIDE_TYPE_TO_PRICING.get(booking_ride_type)
    if not pricing_provider_type:
        return None, round(distance_km, 2)

    package_minutes = (BOOK_A_CAB_MINUTES if trip_type == BOOK_A_CAB
                       else package_duration_minutes if trip_type == "package_trip" else None)
    if trip_type == "package_trip" and not package_minutes:
        raise HTTPException(422, "Select the package duration explicitly.")
    options = _build_cab_options_for_provider(
        db,
        port_id=resolved_port.id,
        ride_type_obj=ride_type_obj,
        pricing_provider_type=pricing_provider_type,
        booking_ride_type=booking_ride_type,
        distance_km=distance_km,
        duration_minutes=package_minutes,
        classification=classification, call_id=call_id, lock_rules=True,
        estimate_minutes=package_minutes if package_minutes else estimated_minutes,
    )
    if not options:
        return None, round(distance_km, 2)

    match = None
    for name in _vehicle_names(vehicle_name):
        match = next((option for option in options
                      if name in {(option.vehicle_name or "").strip().lower(), (option.vehicle_code or "").lower()}),
                     None)
        if match:
            break
    if match is None:
        resolved_vehicle = map_dynamic_vehicle_type(vehicle_type, vehicle_name, 1)
        match = next((option for option in options if (option.vehicle_code or "").lower() == resolved_vehicle), None)
    if match is None:
        return None, round(distance_km, 2)
    if quote_out is not None:
        quote_out.update(
            trip_type=trip_type,
            quoted_price=float(match.estimated_price),
            vessel_call_id=call_id,
            vessel_classification=classification,
            quote_reference=match.quote_reference,
            commercial_terms=match.commercial_terms,
            included_km=match.included_km,
            price_per_extra_km=match.price_per_extra_km,
            price_per_extra_stop=match.price_per_extra_stop,
            commission_pct=match.platform_commission_pct,
            pricing_rule_id=match.pricing_rule_id,
            pricing_rule_version=match.pricing_rule_version,
            base_fare=match.base_fare,
            included_minutes=match.included_minutes,
            price_per_extra_minute=match.price_per_extra_minute,
            extra_hour_rate=extra_hour_rate(match),
            vehicle_code=match.vehicle_code,
            port_id=resolved_port.id,
        )
    return float(match.estimated_price), round(distance_km, 2)


def extra_hour_rate(option) -> float:
    """PD-05: the configured per-extra-hour charge; a rule without one keeps
    billing each started hour at 60 x its per-minute rate."""
    if option.price_per_extra_hour is not None:
        return float(option.price_per_extra_hour)
    if option.price_per_extra_minute is not None:
        return round(float(option.price_per_extra_minute) * 60, 2)
    return 0.0


@router.get("/cab/options", response_model=CabOptionsResponse)
def get_cab_options(
    pickup_lat: Optional[float] = None,
    pickup_lng: Optional[float] = None,
    drop_lat: Optional[float] = None,
    drop_lng: Optional[float] = None,
    port: Optional[str] = None,
    ride_type_code: str = "coordinated_transfer",
    duration_hours: Optional[float] = None,
    distance_km_override: Optional[float] = None,
    num_passengers: Optional[int] = None,
    crew_assignment_id: Optional[int] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Returns all cabs available for a port split by provider type.

    - flexible_cabs    → HeyPorts partnered drivers  (ride_type = "flexible_ride")
    - aggregator_cabs  → Fleet aggregators            (ride_type = "guaranteed_coordinated_ride")

    A cab appears only when:
      1. An active pricing rule exists for this port + provider type + vehicle.
      2. An active provider of the matching type operates at this port.
      3. That provider has at least one active driver carrying a matching vehicle type.

    Each entry carries the full pricing breakdown so the UI can display fare
    estimates without an additional call. Pass `vehicle_code` as `vehicle_type`
    and the `ride_type` value directly to POST /api/v1/crew/cab/book.

    Port accepts: port name (e.g. "Mumbai Port"), port code, or numeric port ID.
    """
    call, resolved_port = cab_context(db, current_user, crew_assignment_id, port)
    if distance_km_override is not None and distance_km_override >= 0:
        distance_km = float(distance_km_override)
        route_minutes = _estimate_minutes_from_distance(distance_km)
    else:
        if None in (pickup_lat, pickup_lng, drop_lat, drop_lng):
            raise HTTPException(status_code=400, detail="pickup/drop coordinates or distance_km_override are required")
        distance_km, route_minutes = _compute_route_metrics(
            float(pickup_lat),
            float(pickup_lng),
            float(drop_lat),
            float(drop_lng),
        )

    duration_minutes = int(round(duration_hours * 60)) if duration_hours and duration_hours > 0 else None
    if ride_type_code == BOOK_A_CAB:
        duration_minutes = BOOK_A_CAB_MINUTES
    effective_estimate_minutes = float(duration_minutes if duration_minutes is not None else route_minutes)

    ride_type_obj = (
        db.query(PricingRideType)
        .filter(PricingRideType.code == ride_type_code, PricingRideType.is_active.is_(True))
        .first()
    )
    if not ride_type_obj:
        return CabOptionsResponse(
            port_id=resolved_port.id,
            port_name=resolved_port.name,
            distance_km=round(distance_km, 2),
            flexible_cabs=[],
            aggregator_cabs=[],
        )

    from app.db.models.cab_booking import RideType as BookingRideType

    flexible_cabs = _build_cab_options_for_provider(
        db,
        port_id=resolved_port.id,
        ride_type_obj=ride_type_obj,
        pricing_provider_type="partner_drivers",
        booking_ride_type=BookingRideType.FLEXIBLE_RIDE.value,
        distance_km=distance_km,
        duration_minutes=duration_minutes,
        estimate_minutes=effective_estimate_minutes,
        classification=call.vessel_classification, call_id=call.id,
    )
    aggregator_cabs = _build_cab_options_for_provider(
        db,
        port_id=resolved_port.id,
        ride_type_obj=ride_type_obj,
        pricing_provider_type="aggregators",
        booking_ride_type=BookingRideType.GUARANTEED_COORDINATED_RIDE.value,
        distance_km=distance_km,
        duration_minutes=duration_minutes,
        estimate_minutes=effective_estimate_minutes,
        classification=call.vessel_classification, call_id=call.id,
    )

    if num_passengers and num_passengers > 0:
        flexible_cabs = [cab for cab in flexible_cabs if (cab.seating_capacity or 0) >= num_passengers]
        aggregator_cabs = [cab for cab in aggregator_cabs if (cab.seating_capacity or 0) >= num_passengers]

    return CabOptionsResponse(
        port_id=resolved_port.id,
        port_name=resolved_port.name,
        distance_km=round(distance_km, 2),
        flexible_cabs=flexible_cabs,
        aggregator_cabs=aggregator_cabs,
    )


@router.get("/cab/services")
def get_cab_services(crew_assignment_id: Optional[int] = None, db: Session = Depends(get_db),
                     current_user: User = Depends(get_current_user)):
    """Which ride services Super Admin has switched on at the crew member's port."""
    _, port = cab_context(db, current_user, crew_assignment_id)
    return port_services(db, port.id)


@router.get("/cab/ride-availability")
def get_ride_availability(
    port: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    crew_assignment_id: Optional[int] = None,
):
    from app.services.booking_service import get_ride_availability as compute_availability
    call, active_port = cab_context(db, current_user, crew_assignment_id, port)
    result = compute_availability(db, active_port.code)
    providers = _tariff_providers(db, active_port.id, call.vessel_classification)
    rides = [r for r in result["available_rides"] if _RIDE_TYPE_TO_PRICING[r["ride_type"]] in providers]
    result.update(available_rides=rides,
                  flexible_ride_available=result["flexible_ride_available"] and "partner_drivers" in providers,
                  guaranteed_ride_available=result["guaranteed_ride_available"] and "aggregators" in providers)
    if not rides:
        result["message"] = "No rides available for this vessel at this port."
    return result


def _tariff_providers(db, port_id, classification, trip_type=None):
    query = (db.query(PricingRule.provider_type)
             .join(PricingRideType, PricingRideType.id == PricingRule.ride_type_id)
             .join(PricingVehicleCategory, PricingVehicleCategory.id == PricingRule.vehicle_category_id)
             .filter(PricingRule.port_id == port_id,
                     PricingRule.vessel_classification == tariff_class(db, port_id, classification),
                     PricingRule.is_active.is_(True), PricingRule.is_archived.is_(False),
                     PricingVehicleCategory.is_active.is_(True), PricingRideType.is_active.is_(True)))
    if trip_type:
        query = query.filter(PricingRideType.code == trip_type, PricingRideType.is_active.is_(True))
    return {row[0] for row in query.distinct()}


class PickupAvailabilityOut(BaseModel):
    available: bool
    reason: Optional[str] = None
    timezone: str
    server_time: datetime
    port_date: str
    port_time: str
    port_day: str
    suggested_pickup_date: str
    suggested_pickup_time: str
    opening_time: Optional[str] = None
    closing_time: Optional[str] = None
    return_drop_address: Optional[str] = None
    notice: Optional[str] = None


def _pickup_availability(
    db: Session,
    port_value: Optional[str],
    scheduled_time: Optional[datetime],
    trip_type: str,
    direction: str = DEFAULT_TRANSFER_DIRECTION,
) -> dict:
    rule = _port_rule_for(db, port_value)
    from app.services.port_time import strict_port_timezone
    configured_timezone = strict_port_timezone(db, port_name=port_value)
    if not configured_timezone:
        raise HTTPException(409, "The port time zone is unavailable. Contact port support.")
    clock = port_clock_snapshot(port_value, configured_timezone)
    port_now = clock["port_now"]

    # Coordinated transfers default to the configured advance-booking buffer;
    # package trips start at the current authoritative port time.
    buffer_minutes = max(0, int(rule.advance_booking_buffer_minutes or 0)) if rule else 30
    suggested_pickup = port_now + timedelta(
        minutes=0 if trip_type == "package_trip" else buffer_minutes
    )
    # Package exploration always means "leave now". Ignore any client-supplied
    # scheduled time so a crafted request cannot move the server clock forward
    # past the port's opening time.
    try:
        pickup_at = (
            as_port_local(scheduled_time, clock["zone"])
            if trip_type in ("coordinated_transfer", BOOK_A_CAB) and scheduled_time is not None
            else suggested_pickup
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc

    # A return leg is a ride back to the gate, so opening hours, closing time
    # and non-working days must not block it. Crew stranded ashore after the
    # gate closes are exactly the people who need this booking.
    is_return_leg = (
        trip_type == "coordinated_transfer" and direction == "return_to_port"
    )

    reason = notice = None
    port = resolve_port_for_pricing(db, port_value)
    # Crew already ashore can always book the ride back to the port.
    if port and not is_return_leg and not port_services(db, port.id)[trip_type]:
        reason = "This service is not available at your port."
    elif trip_type in ("coordinated_transfer", BOOK_A_CAB) and scheduled_time is not None and pickup_at < port_now:
        reason = "Pickup time cannot be earlier than the current port time."
    elif rule and not is_return_leg:
        reason = _port_closed_reason(
            pickup_at,
            rule.opening_time,
            rule.closing_time,
            rule.working_days,
        )
        if reason is None and trip_type == "package_trip":
            reason = port_closing_buffer_reason(
                port_now,
                rule.opening_time,
                rule.closing_time,
                PACKAGE_CLOSING_BUFFER_MINUTES,
            )
    if trip_type == BOOK_A_CAB and rule and rule.closing_time:
        notice, too_late = _book_a_cab_cutoff(pickup_at, port_now, rule.opening_time, rule.closing_time)
        # After closing, "closed for today" says more than "the port closed at 23:00".
        if too_late and (reason is None or reason.startswith("The port closed at")):
            reason = too_late

    return {
        "notice": notice,
        "available": reason is None,
        "reason": reason,
        "timezone": clock["timezone"],
        "server_time": clock["server_time"],
        "port_date": clock["port_date"],
        "port_time": clock["port_time"],
        "port_day": clock["port_day"],
        "suggested_pickup_date": suggested_pickup.strftime("%Y-%m-%d"),
        "suggested_pickup_time": suggested_pickup.strftime("%H:%M"),
        "opening_time": rule.opening_time if rule else None,
        "closing_time": rule.closing_time if rule else None,
        # Only the return screen needs this; skip the lookup otherwise.
        "return_drop_address": _return_drop_address(db, port_value) if is_return_leg else None,
        "pickup_at": pickup_at,
    }


def _book_a_cab_cutoff(pickup_at, port_now, opening_time, closing_time):
    """The two-hour rule in the owner's words: (notice, reason when the pickup is too late)."""
    blocked = port_closing_buffer_reason(pickup_at, opening_time, closing_time, PACKAGE_CLOSING_BUFFER_MINUTES)
    try:
        cutoff = (_minutes_from_hhmm(closing_time) - PACKAGE_CLOSING_BUFFER_MINUTES) % (24 * 60)
    except ValueError:
        return None, blocked
    last = f"{cutoff // 60:02d}:{cutoff % 60:02d}"
    notice = (f"Port closes at {closing_time[:5]}. New cab bookings close at {last}, two hours before port "
              "closing. Please plan your return accordingly.")
    if not blocked:
        return notice, None
    rule = "New cab bookings close two hours before the port closing time."
    if port_closing_buffer_reason(port_now, opening_time, closing_time, PACKAGE_CLOSING_BUFFER_MINUTES) \
            and pickup_at.date() == port_now.date():
        return notice, f"Bookings closed for today. {rule}"
    return notice, f"Choose a pickup time before {last}. {rule}"


@router.get("/cab/pickup-availability", response_model=PickupAvailabilityOut)
def get_pickup_availability(
    port: Optional[str] = None,
    scheduled_time: Optional[datetime] = None,
    trip_type: str = "coordinated_transfer",
    direction: str = DEFAULT_TRANSFER_DIRECTION,
    db: Session = Depends(get_db),
    crew_assignment_id: Optional[int] = None,
    current_user: User = Depends(get_current_user),
):
    if current_user.role != "crew":
        raise HTTPException(status_code=403, detail="Only crew can check pickup availability")
    if trip_type not in {"coordinated_transfer", "package_trip", BOOK_A_CAB}:
        raise HTTPException(status_code=400, detail="Invalid trip type")
    if direction not in TRANSFER_DIRECTIONS:
        raise HTTPException(status_code=400, detail="Invalid transfer direction")
    call, active_port = cab_context(db, current_user, crew_assignment_id)
    result = _pickup_availability(db, active_port.code, scheduled_time, trip_type, direction)
    if result["available"] and not _tariff_providers(db, active_port.id, call.vessel_classification, trip_type):
        result.update(available=False, reason="Pricing unavailable for this trip and vessel.")
    return result


def _require_booking_entitlement(db, assignment, *, refresh=False):
    from app.services.shore_leave_eligibility import shore_leave_decision, lock_shore_leave_context
    if refresh and assignment is not None:
        assignment, _ = lock_shore_leave_context(db, assignment.id)
    decision = shore_leave_decision(db, assignment, lock_pass=refresh)
    if not decision.eligible:
        raise HTTPException(409, decision.reason or "Shore leave is not currently authorized")
    return decision


def _require_vehicle_capacity(db, port_value, vehicle_name, passengers):
    port = resolve_port_for_pricing(db, port_value)
    categories = []
    for name in _vehicle_names(vehicle_name):
        categories = (
            db.query(PricingVehicleCategory)
            .filter(
                PricingVehicleCategory.port_id == (port.id if port else None),
                PricingVehicleCategory.is_active.is_(True),
                or_(func.lower(PricingVehicleCategory.name) == name,
                    func.lower(PricingVehicleCategory.code) == name),
            )
            .all()
        )
        if categories:
            break
    if len(categories) != 1 or categories[0].seating_capacity < passengers:
        raise HTTPException(422, "Selected vehicle has insufficient or unverified passenger capacity")


@router.post("/cab/book", response_model=CabBookingCreateOut)
def book_cab(
    body: CabBookingCreateIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    if current_user.role != "crew":
        raise HTTPException(403, "Only crew can book cab services")
    profile = db.query(CrewProfile).filter(CrewProfile.user_id == current_user.id).first()
    if not profile:
        raise HTTPException(status_code=404, detail="Crew profile not found")
    from app.services.booking_owner_guard import lock_booking_owner, require_no_unfinished_booking
    lock_booking_owner(db, profile.id)

    # Resolve retries before checking availability or broadcasting to
    # providers. A retry may arrive after the port window changed, but must
    # still receive the booking originally created for this action.
    server_generated_idempotency_key = not bool(body.idempotency_key)
    idempotency_key = (
        body.idempotency_key.strip()
        if body.idempotency_key
        else f"legacy-{uuid.uuid4().hex}"
    )
    fingerprint_payload = body.model_dump(
        mode="json", exclude={"idempotency_key"} if body.quote_reference else {"idempotency_key", "quote_reference"}
    )
    request_fingerprint = hashlib.sha256(
        json.dumps(
            fingerprint_payload, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    ).hexdigest()
    # PostgreSQL transaction-scoped advisory locks serialize identical client
    # actions before any provider notification/timeline side effect is made.
    # SQLite test/dev databases rely on the unique index as the final guard.
    bind = db.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        lock_material = hashlib.sha256(
            f"{profile.id}:{idempotency_key}".encode("utf-8")
        ).digest()[:8]
        lock_key = int.from_bytes(lock_material, "big", signed=True)
        db.execute(
            text("SELECT pg_advisory_xact_lock(:lock_key)"),
            {"lock_key": lock_key},
        )
    existing_booking = (
        db.query(CabBooking)
        .filter(
            CabBooking.crew_id == profile.id,
            CabBooking.client_idempotency_key == idempotency_key,
        )
        .first()
    )
    if existing_booking is not None:
        if existing_booking.request_fingerprint != request_fingerprint:
            raise HTTPException(
                status_code=409,
                detail="This idempotency key was already used for a different booking",
            )
        return CabBookingCreateOut(
            booking_id=existing_booking.booking_id,
            otp=existing_booking.otp,
            planned_return_time=getattr(existing_booking, "planned_return_time", None),
            status=(
                existing_booking.status.value
                if hasattr(existing_booking.status, "value")
                else existing_booking.status
            ),
            agent_number=existing_booking.agent_number,
        )

    require_no_unfinished_booking(db, profile.id)

    booking_assignment, booking_call = _cab_call(db, profile, body.crew_assignment_id)
    # Match the vessel -> call lock order used by corrections and shore leave.
    from app.db.models.vessel import Vessel
    vessel_id = booking_call.vessel_id
    if vessel_id is not None:
        db.query(Vessel).filter(Vessel.id == vessel_id).populate_existing().with_for_update().first()
    booking_call = (db.query(VesselCall).filter(VesselCall.id == booking_call.id,
                    VesselCall.ended_at.is_(None)).populate_existing().with_for_update().first())
    if booking_call is None or booking_call.vessel_id != vessel_id:
        raise HTTPException(409, "Vessel call changed. Refresh the available rides.")
    booking_vessel = booking_call.vessel
    if booking_assignment is None:
        from app.services.historical_context import self_selected_assignment

        booking_assignment = self_selected_assignment(db, profile, booking_call)

    _require_booking_entitlement(db, booking_assignment)


    from app.db.models.cab_booking import VehicleType, BookingStatus, RideType
    from app.db.models.booking_timeline import TimelineEventType
    from app.services.booking_service import is_ride_type_available
    from app.services.timeline_service import create_timeline_event

    try:
        ride_type = RideType(body.ride_type)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid ride type")

    # The selected vessel call owns the operation. Device storage and mutable
    # CrewProfile fields cannot choose another port when the person has two
    # concurrent assignments — except on an unmanaged call, which has no port
    # for the call to own. See booking_port_for.
    booking_is_self_selected = booking_assignment is None or not is_agent_attested(
        booking_assignment.source
    )
    port_value = booking_port_for(profile, booking_call, booking_assignment)
    if not port_value:
        raise HTTPException(
            status_code=409,
            detail=(
                "No port is recorded for this booking. Set your port on the "
                "Select Port & Vessel screen and try again."
                if booking_is_self_selected
                else "The selected vessel assignment has no port context"
            ),
        )
    resolved_trip_type = body.trip_type or (
        "package_trip" if body.scheduled_time is None else "coordinated_transfer"
    )
    if resolved_trip_type not in {"coordinated_transfer", "package_trip", BOOK_A_CAB}:
        raise HTTPException(status_code=400, detail="Invalid trip type")

    resolved_direction = body.direction or DEFAULT_TRANSFER_DIRECTION
    if resolved_direction not in TRANSFER_DIRECTIONS:
        raise HTTPException(status_code=400, detail="Invalid transfer direction")

    resolved_drop_address = body.drop_address
    if resolved_direction == "return_to_port":
        # The return exemption must not be usable to book an arbitrary city
        # destination outside port hours. The authenticated profile selects
        # the port, and the server fixes the destination to its main gate.
        resolved_drop_address = _canonical_return_drop_address(db, port_value)

    if resolved_trip_type == BOOK_A_CAB:
        # The cab stays with the crew and brings them back, so the server sets the destination.
        resolved_drop_address = _canonical_return_drop_address(db, port_value)
        body.drop_lat, body.drop_lng, body.distance_km = body.pickup_lat, body.pickup_lng, 0
        if body.scheduled_time is None:
            raise HTTPException(400, "Choose a pickup date and time")
    if resolved_trip_type == "coordinated_transfer":
        if body.scheduled_time is None:
            raise HTTPException(
                status_code=400,
                detail="Scheduled pickup time is required for a coordinated transfer",
            )

    # The API is the authority for all clock decisions. Coordinated transfers
    # validate the selected pickup in the port's timezone; package trips use
    # the server's current port-local time. A changed phone clock cannot bypass
    # this gate.
    pickup_availability = _pickup_availability(
        db,
        port_value,
        body.scheduled_time,
        resolved_trip_type,
        resolved_direction,
    )
    if not pickup_availability["available"]:
        raise HTTPException(status_code=400, detail=pickup_availability["reason"])
    pickup_at = pickup_availability["pickup_at"]

    planned_return_time = None
    if resolved_trip_type == "coordinated_transfer" and body.planned_return:
        if resolved_direction == "return_to_port":
            raise HTTPException(400, "A return leg cannot have another planned return")
        try:
            minutes = _minutes_from_hhmm(body.planned_return)
            if len(body.planned_return.strip()) != 5:
                raise ValueError
            planned_return_time = f"{minutes // 60:02d}:{minutes % 60:02d}"
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail="Planned return time must use HH:MM format",
            )

        port = resolve_port_for_pricing(db, port_value)
        port_candidates = [
            candidate
            for candidate in [
                port.code if port else None,
                port.name if port else None,
                port_value,
            ]
            if candidate
        ]
        port_rule = (
            db.query(PortRule)
            .filter(PortRule.port_name.in_(port_candidates))
            .first()
            if port_candidates
            else None
        )
        closing_time = port_rule.closing_time if port_rule else None
        try:
            return_before_pickup = _planned_return_is_before_pickup(
                pickup_at,
                body.planned_return,
                closing_time,
            )
        except ValueError:
            # A malformed configured closing time must not disable the basic
            # same-day ordering check.
            return_before_pickup = _planned_return_is_before_pickup(
                pickup_at,
                body.planned_return,
            )

        if return_before_pickup:
            raise HTTPException(
                status_code=400,
                detail="Planned return time cannot be earlier than pickup time",
            )

        if port_rule and port_rule.closing_time:
            try:
                return_after_closing = _planned_return_is_after_closing(
                    pickup_at,
                    body.planned_return,
                    port_rule.closing_time,
                )
            except ValueError:
                logger.warning(
                    "Skipping planned-return validation for invalid closing time %r on port %r",
                    port_rule.closing_time,
                    port_value,
                )
            else:
                if return_after_closing:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            "Planned return time cannot be later than the port "
                            f"closing time ({port_rule.closing_time[:5]})"
                        ),
                    )

    resolved_vehicle_type = map_dynamic_vehicle_type(
        body.vehicle_type,
        body.vehicle_name,
        body.num_passengers,
    )
    _require_vehicle_capacity(db, port_value, body.vehicle_name, body.num_passengers)

    if not is_ride_type_available(
        db,
        ride_type,
        port_value,
        resolved_vehicle_type,
        body.vehicle_name,
    ):
        raise HTTPException(status_code=400, detail="Selected ride type is not available for this port")

    broadcast_providers = get_eligible_providers_for_ride(
        db,
        ride_type,
        port_value,
        resolved_vehicle_type,
        body.vehicle_name,
    )
    if not broadcast_providers:
        raise HTTPException(status_code=400, detail="No eligible providers available for this ride type and port")

    quote_snapshot: dict = {}
    resolved_price, resolved_distance = _resolve_server_side_fare(
        db,
        pickup_lat=body.pickup_lat,
        pickup_lng=body.pickup_lng,
        drop_lat=body.drop_lat,
        drop_lng=body.drop_lng,
        port_value=port_value,
        booking_ride_type=ride_type.value,
        vehicle_type=resolved_vehicle_type,
        vehicle_name=body.vehicle_name,
        # F07-01: price the trip the server admitted, never a package as a transfer.
        trip_type=resolved_trip_type,
        quote_out=quote_snapshot,
        classification=booking_call.vessel_classification, call_id=booking_call.id,
        distance_km_hint=body.distance_km,
        package_duration_minutes=body.package_duration_minutes,
    )
    if resolved_price is None:
        raise HTTPException(status_code=409, detail="No current fare for this vehicle and trip")
    if (body.quote_reference or booking_call.vessel_classification) and (
        body.quote_reference != quote_snapshot.get("quote_reference")
        or not body.quote_reference or body.estimated_price != resolved_price
    ):
        raise HTTPException(409, "Fare or vessel changed. Refresh rides and confirm the new fare.")
    final_price = resolved_price
    final_distance = resolved_distance if resolved_distance > 0 else body.distance_km

    booking_id = f"CAB-{uuid.uuid4().hex[:8].upper()}"
    otp = str(secrets.randbelow(9000) + 1000)
    now = datetime.utcnow()
    booking_port_rule = _port_rule_for(db, port_value)

    from app.services import agent_contact

    booking_agent_number = agent_contact.support_number_for_assignment(
        db, booking_assignment
    )
    from app.services.historical_context import port_for_reference

    booking_port = port_for_reference(db, port_value)

    from app.services.port_time import call_port_timezone
    quote_snapshot["port_timezone"] = call_port_timezone(db, booking_call)
    if resolved_trip_type == "coordinated_transfer":
        quote_snapshot["transfer_direction"] = resolved_direction  # which immigration checkpoints the driver records

    new_booking = CabBooking(
        booking_id=booking_id,
        crew_id=profile.id,
        pickup_address=body.pickup_address,
        pickup_lat=body.pickup_lat,
        pickup_lng=body.pickup_lng,
        drop_address=resolved_drop_address,
        drop_lat=body.drop_lat,
        drop_lng=body.drop_lng,
        vehicle_type=VehicleType(resolved_vehicle_type),
        vehicle_name=body.vehicle_name,
        vehicle_category=body.vehicle_name,
        estimated_price=final_price,
        quote_snapshot=quote_snapshot or None,
        distance_km=final_distance,
        num_passengers=body.num_passengers,
        port=port_value,
        crew_member_ids=body.crew_member_ids,
        # The crew's time is the port's clock; stored bare, it would be read as UTC.
        scheduled_time=pickup_at if body.scheduled_time else None,
        planned_return_time=planned_return_time,
        otp=otp,
        ride_type=ride_type,
        trip_type=resolved_trip_type,
        provider_id=None,
        aggregator_id=None,
        aggregator_name=None,
        # The ship this trip is taken from, pinned now rather than inferred
        # later — see app/services/agent_contact.py.
        vessel_id=booking_call.vessel_id,
        vessel_call_id=booking_call.id,
        crew_assignment_id=booking_assignment.id if booking_assignment else None,
        agency_id=booking_call.agency_id,
        port_id=booking_call.port_id or (booking_port.id if booking_port else None),
        context_resolution="assignment",
        client_idempotency_key=idempotency_key,
        request_fingerprint=request_fingerprint,
        # The agency's own number, not the port's. These two were previously
        # both filled from port_rules.helpline_number, so the "agent number" was
        # really the shared port helpline: an agent editing their contact number
        # changed nothing here, which is why it looked frozen.
        agent_number=booking_agent_number,
        # The helpline is whatever the super admin configured for this port.
        # No placeholder fallback: a made-up number is worse than an honest
        # unavailable state on an emergency contact row.
        helpline_number=booking_port_rule.helpline_number if booking_port_rule else None,
        status=BookingStatus.PENDING_PROVIDER_RESPONSE,
    )

    # Provider discovery and route calculations can cross expiry/departure.
    # Refresh and lock authorization sources before the final decision.
    _require_booking_entitlement(db, booking_assignment, refresh=True)
    from app.api.v1.routes_ports import require_crew_port
    from app.db.models.port import Port
    admission_port = resolve_port_for_pricing(db, port_value)
    if admission_port is not None:
        db.query(Port).filter_by(id=admission_port.id).with_for_update().populate_existing().one()
    require_crew_port(db, port_value=port_value)
    db.add(new_booking)
    db.flush()

    create_timeline_event(
        db,
        booking_db_id=new_booking.id,
        event_type=TimelineEventType.BOOKING_CREATED,
        actor_id=profile.id,
        actor_type="crew",
        metadata={"ride_type": ride_type.value},
        event_time=now,
    )
    create_timeline_event(
        db,
        booking_db_id=new_booking.id,
        event_type=TimelineEventType.PROVIDER_NOTIFIED,
        actor_id=None,
        actor_type="system",
        metadata={
            "eligible_provider_count": len(broadcast_providers),
            "eligible_provider_ids": [provider.id for provider in broadcast_providers],
        },
        event_time=now,
    )
    # F07-07: delivery intents commit with the booking, recipients frozen to
    # this broadcast; they are sent after commit and replayed if this process dies.
    from app.services.booking_notices import add_notice

    trip_type_label = {"package_trip": "Package trip", BOOK_A_CAB: "Book a Cab"}.get(
        resolved_trip_type, "Coordinated Transfer")
    status_label = STATUS_LABELS.get(new_booking.status, new_booking.status.value)
    if resolved_trip_type != "coordinated_transfer":
        duration_label = ("5 hours minimum" if resolved_trip_type == BOOK_A_CAB
                          else _extract_package_duration_label(new_booking.vehicle_name))
        add_notice(db, new_booking.id, "booking_created", "crew", profile.id, "crew_package_trip_state",
                   [status_label, booking_id, trip_type_label, new_booking.pickup_address,
                    new_booking.num_passengers, duration_label])
        provider_template = "provider_package_trip_request"
        provider_params = [booking_id, trip_type_label, new_booking.pickup_address,
                           new_booking.num_passengers, duration_label]
    else:
        add_notice(db, new_booking.id, "booking_created", "crew", profile.id, "crew_transfer_trip_state",
                   [status_label, booking_id, trip_type_label, new_booking.pickup_address,
                    new_booking.drop_address, new_booking.num_passengers])
        provider_template = "provider_transfer_trip_request"
        provider_params = [booking_id, trip_type_label, new_booking.pickup_address,
                           new_booking.drop_address, new_booking.num_passengers]
    for eligible_provider in broadcast_providers:
        add_notice(db, new_booking.id, "booking_created", "provider", eligible_provider.id,
                   provider_template, provider_params)

    try:
        db.commit()
        db.refresh(new_booking)
    except IntegrityError as exc:
        db.rollback()
        raced_booking = (
            db.query(CabBooking)
            .filter(
                CabBooking.crew_id == profile.id,
                CabBooking.client_idempotency_key == idempotency_key,
            )
            .first()
        )
        if (
            raced_booking is not None
            and raced_booking.request_fingerprint == request_fingerprint
        ):
            return CabBookingCreateOut(
                booking_id=raced_booking.booking_id,
                otp=raced_booking.otp,
                planned_return_time=getattr(raced_booking, "planned_return_time", None),
                status=(
                    raced_booking.status.value
                    if hasattr(raced_booking.status, "value")
                    else raced_booking.status
                ),
                agent_number=raced_booking.agent_number,
            )
        if raced_booking is None or server_generated_idempotency_key:
            logger.exception(
                "Booking creation failed with a non-idempotency integrity error"
            )
            raise HTTPException(
                status_code=500,
                detail="Unable to create booking",
            ) from exc
        raise HTTPException(
            status_code=409,
            detail="The booking was submitted concurrently; retry with the same idempotency key",
        )
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))

    from app.services.booking_notices import deliver

    deliver(db, booking_id=new_booking.id)

    return CabBookingCreateOut(
        booking_id=new_booking.booking_id,
        otp=new_booking.otp,
        planned_return_time=getattr(new_booking, "planned_return_time", None),
        status=new_booking.status.value,
        agent_number=new_booking.agent_number
    )

# Duplicate route removed/commented out
# @router.get("/cab/history", response_model=List[CabBookingOut])
# def get_cab_history(
#     db: Session = Depends(get_db),
#     current_user: User = Depends(get_current_user)
# ):
#     profile = db.query(CrewProfile).filter(CrewProfile.user_id == current_user.id).first()
#     if not profile:
#         return []
#
#     history = db.query(CabBooking).filter(CabBooking.crew_id == profile.id).order_by(CabBooking.created_at.desc()).all()
#     return history

@router.get("/cab/estimate", response_model=List[CabEstimate])
def get_cab_estimates(
    pickup_lat: float,
    pickup_lng: float,
    drop_lat: float,
    drop_lng: float,
    port: Optional[str] = None,
    ride_type: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    crew_assignment_id: Optional[int] = None,
):
    """Compatibility response, using the same eligible options as booking."""
    options = get_cab_options(pickup_lat, pickup_lng, drop_lat, drop_lng, port,
                              db=db, current_user=current_user, crew_assignment_id=crew_assignment_id)
    best = {}
    for option in sorted(options.flexible_cabs + options.aggregator_cabs, key=lambda o: o.estimated_price):
        if ride_type and option.ride_type != ride_type:
            continue
        best.setdefault(option.vehicle_code, CabEstimate(
            vehicle_type=option.vehicle_code, name=option.vehicle_name,
            estimated_price=option.estimated_price, distance_km=option.distance_km,
            base_fare=option.base_fare, per_km_rate=option.price_per_km or 0))
    return list(best.values())


@router.get("/cab/bookings/{booking_id}", response_model=CabBookingDetailsOut)
def get_booking_details(
    booking_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get detailed information about a specific booking (owner or invited crew)"""
    if current_user.role != "crew":
        raise HTTPException(status_code=403, detail="Only crew can view bookings")
    
    profile = db.query(CrewProfile).filter(CrewProfile.user_id == current_user.id).first()
    if not profile:
        raise HTTPException(status_code=404, detail="Crew profile not found")
    
    booking = db.query(CabBooking).filter(CabBooking.booking_id == booking_id).first()
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")
    
    is_owner = booking.crew_id == profile.id
    if not is_owner:
        inv = db.query(BookingInvitation).filter(
            BookingInvitation.booking_id == booking.id,
            BookingInvitation.invited_crew_id == profile.id,
            BookingInvitation.status == "active",
        ).first()
        if not inv:
            raise HTTPException(status_code=404, detail="Booking not found")
    
    from app.services.booking_service import serialize_booking
    serialized = serialize_booking(booking, viewer=current_user)
    if is_owner and booking.status.value == "completed":
        reached = _reviewable_reached_stops(booking)
        serialized["itinerary_stops"] = [
            dict(stop, reached=str(stop.get("id")) in reached)
            for stop in serialized.get("itinerary_stops") or [] if isinstance(stop, dict)
        ]
    return CabBookingDetailsOut(
        booking_id=booking.booking_id,
        vehicle_name=booking.vehicle_name,
        estimated_price=float(booking.estimated_price),
        final_fare=serialized.get("final_fare"),
        trip_type=booking.trip_type,
        fare_breakdown=serialized.get("fare_breakdown"),
        pickup_address=booking.pickup_address,
        drop_address=booking.drop_address,
        num_passengers=booking.num_passengers,
        driver_name=serialized.get("driver_name") or "Not Yet Assigned",
        driver_phone=serialized.get("driver_phone") or "Not Yet Assigned",
        assigned_driver_id=serialized.get("assigned_driver_id"),
        otp=booking.otp if is_owner else None,
        # Historical trip contact is a snapshot from its exact assignment.
        agent_number=booking.agent_number,
        helpline_number=serialized.get("helpline_number"),
        status=booking.status.value,
        ride_type=serialized.get("ride_type"),
        ride_type_label=serialized.get("ride_type_label"),
        provider_name=serialized.get("provider_name"),
        provider_type=serialized.get("provider_type"),
        driver_assigned_at=serialized.get("driver_assigned_at"),
        driver_accepted_at=serialized.get("driver_accepted_at"),
        provider_response_at=serialized.get("provider_response_at"),
        trip_started_at=serialized.get("trip_started_at"),
        trip_completed_at=serialized.get("trip_completed_at"),
        distance_km=float(booking.distance_km or 0),
        created_at=serialized.get("created_at"),
        scheduled_time=serialized.get("scheduled_time"),
        planned_return_time=serialized.get("planned_return_time"),
        port_timezone=serialized.get("port_timezone"),
        timestamp_review_required=serialized.get("timestamp_review_required", []),
        is_owner=is_owner,
        itinerary_stops=serialized.get("itinerary_stops"),
    )


@router.patch("/cab/bookings/{booking_id}/fare")
def update_booking_fare(
    booking_id: str,
    body: BookingFareUpdateIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Update the final fare for a crew booking."""
    if current_user.role != "crew":
        raise HTTPException(status_code=403, detail="Only crew can update booking fare")

    profile = db.query(CrewProfile).filter(CrewProfile.user_id == current_user.id).first()
    if not profile:
        raise HTTPException(status_code=404, detail="Crew profile not found")

    booking = db.query(CabBooking).filter(
        CabBooking.booking_id == booking_id,
        CabBooking.crew_id == profile.id,
    ).first()
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")

    raise HTTPException(status_code=409, detail="The saved booking fare cannot be changed here")


@router.put("/cab/bookings/{booking_id}/cancel")
def cancel_booking(
    booking_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Cancel a cab booking — only the trip owner can cancel"""
    if current_user.role != "crew":
        raise HTTPException(status_code=403, detail="Only crew can cancel bookings")
    
    profile = db.query(CrewProfile).filter(CrewProfile.user_id == current_user.id).first()
    if not profile:
        raise HTTPException(status_code=404, detail="Crew profile not found")
    
    # F07-05: lock and re-read so a driver start, arrival or provider action
    # committed meanwhile is seen; it holds this lock for its own write.
    booking = (
        db.query(CabBooking)
        .filter(CabBooking.booking_id == booking_id)
        .with_for_update()
        .populate_existing()
        .first()
    )
    
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")
    
    if booking.crew_id != profile.id:
        raise HTTPException(status_code=403, detail="Only the trip owner can cancel this ride")
    
    from app.db.models.cab_booking import BookingStatus
    if booking.status == BookingStatus.CANCELLED:
        raise HTTPException(status_code=400, detail="Booking already cancelled")
    
    if booking.status == BookingStatus.COMPLETED:
        raise HTTPException(status_code=400, detail="Cannot cancel completed booking")
    
    from app.db.models.booking_timeline import TimelineEventType
    from app.services.timeline_service import create_timeline_event

    if booking.status in {
        BookingStatus.ON_TRIP,
        BookingStatus.IN_PROGRESS,
        BookingStatus.COMPLETED,
        BookingStatus.PROVIDER_REJECTED,
    }:
        raise HTTPException(status_code=400, detail="Cannot cancel booking in current status")

    if booking.trip_started_at:
        raise HTTPException(status_code=400, detail="Cannot cancel booking after OTP has been verified")

    booking.status = BookingStatus.CANCELLED
    create_timeline_event(
        db,
        booking_db_id=booking.id,
        event_type=TimelineEventType.TRIP_CANCELLED,
        actor_id=profile.id,
        actor_type="crew",
        metadata={"reason": "cancelled_by_crew"},
    )

    try:
        db.commit()
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Failed to cancel booking: {str(e)}")

    return {"message": "Booking cancelled successfully", "booking_id": booking_id}

@router.get("/cab/history", response_model=List[CabBookingOut])
def get_booking_history(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Get all cab bookings for the current user (owned + invited)"""
    if current_user.role != "crew":
        raise HTTPException(status_code=403, detail="Only crew can view booking history")

    profile = db.query(CrewProfile).filter(CrewProfile.user_id == current_user.id).first()
    if not profile:
        raise HTTPException(status_code=404, detail="Crew profile not found")

    # Get booking IDs where user is invited
    invited_booking_ids = [
        inv.booking_id for inv in db.query(BookingInvitation).filter(
            BookingInvitation.invited_crew_id == profile.id,
            BookingInvitation.status == "active"
        ).all()
    ]

    # Fetch bookings: owned OR invited
    from sqlalchemy import or_
    query = db.query(CabBooking).filter(
        or_(
            CabBooking.crew_id == profile.id,
            CabBooking.id.in_(invited_booking_ids) if invited_booking_ids else False
        )
    ).order_by(CabBooking.created_at.desc(), CabBooking.id.desc())

    bookings = page_all(
        query, collection="routes_crew.get_booking_history.1", label="Booking history"
    )

    from app.services.booking_service import _booking_port_timezone, booking_timestamp_projection
    return [
        CabBookingOut(
            id=booking.id,
            booking_id=booking.booking_id,
            pickup_address=booking.pickup_address,
            drop_address=booking.drop_address,
            vehicle_type=(booking.vehicle_type or "").lower(),
            vehicle_name=booking.vehicle_name,
            estimated_price=float(booking.estimated_price),
            final_fare=float(booking.final_fare) if booking.final_fare is not None else None,
            num_passengers=booking.num_passengers,
            status=(booking.status or "").lower(),
            planned_return_time=booking.planned_return_time if booking.crew_id == profile.id else None,
            **booking_timestamp_projection(booking),
            is_owner=booking.crew_id == profile.id,
            port_timezone=_booking_port_timezone(booking),
        )
        for booking in bookings
    ]


# --- Booking Invitations ---

class CrewInviteIn(BaseModel):
    email: str

class InvitationOut(BaseModel):
    id: int
    booking_id: int
    invited_crew_name: str
    invited_crew_email: str
    invited_by_name: str
    status: str
    created_at: Optional[datetime] = None

    class Config:
        from_attributes = True


@router.get("/cab/bookings/{booking_id}/invitations", response_model=List[InvitationOut])
def get_booking_invitations(
    booking_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Get all invitations for a booking (owner or invited crew can view)"""
    if current_user.role != "crew":
        raise HTTPException(status_code=403, detail="Only crew can access this")

    profile = db.query(CrewProfile).filter(CrewProfile.user_id == current_user.id).first()
    if not profile:
        raise HTTPException(status_code=404, detail="Crew profile not found")

    booking = db.query(CabBooking).filter(CabBooking.booking_id == booking_id).first()
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")

    is_owner = booking.crew_id == profile.id
    is_invited = db.query(BookingInvitation).filter(
        BookingInvitation.booking_id == booking.id,
        BookingInvitation.invited_crew_id == profile.id,
        BookingInvitation.status == "active",
    ).first() is not None

    if not is_owner and not is_invited:
        raise HTTPException(status_code=403, detail="Not part of this booking")

    invitations = db.query(BookingInvitation).filter(
        BookingInvitation.booking_id == booking.id,
        BookingInvitation.status == "active",
    ).all()

    result = []
    for inv in invitations:
        invited_user = db.query(User).filter(User.id == inv.invited_crew.user_id).first() if inv.invited_crew else None
        inviter_user = db.query(User).filter(User.id == inv.invited_by.user_id).first() if inv.invited_by else None
        result.append(InvitationOut(
            id=inv.id,
            booking_id=inv.booking_id,
            invited_crew_name=inv.invited_crew.full_name if inv.invited_crew else "Unknown",
            invited_crew_email=invited_user.email if invited_user else "",
            invited_by_name=inviter_user.name if inviter_user else "Unknown",
            status=inv.status,
            created_at=inv.created_at,
        ))
    return result


@router.post("/cab/bookings/{booking_id}/invite", response_model=InvitationOut)
def invite_crew_to_booking(
    booking_id: str,
    body: CrewInviteIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Retired passenger enrollment route, retained for explicit client feedback."""
    if current_user.role != "crew":
        raise HTTPException(status_code=403, detail="Only crew can invite")
    raise HTTPException(status_code=410, detail="Booking invitations have been retired.")


@router.delete("/cab/bookings/{booking_id}/invite/{invitation_id}")
def remove_booking_invitation(
    booking_id: str,
    invitation_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Remove an invitation. Owner can remove any; invited crew can remove themselves."""
    if current_user.role != "crew":
        raise HTTPException(status_code=403, detail="Only crew can access this")

    profile = db.query(CrewProfile).filter(CrewProfile.user_id == current_user.id).first()
    if not profile:
        raise HTTPException(status_code=404, detail="Crew profile not found")

    booking = db.query(CabBooking).filter(CabBooking.booking_id == booking_id).first()
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")

    invitation = db.query(BookingInvitation).filter(
        BookingInvitation.id == invitation_id,
        BookingInvitation.booking_id == booking.id,
    ).first()
    if not invitation:
        raise HTTPException(status_code=404, detail="Invitation not found")

    is_owner = booking.crew_id == profile.id
    is_self = invitation.invited_crew_id == profile.id

    if not is_owner and not is_self:
        raise HTTPException(status_code=403, detail="Not authorized to remove this invitation")

    invitation.status = "removed"
    db.commit()

    return {"message": "Invitation removed successfully"}


# ─── Booking Reviews ──────────────────────────────────────────────────────

class BookingReviewIn(BaseModel):
    review_type: str  # "driver" or "facility_stop"
    driver_id: Optional[int] = None
    facility_name: Optional[str] = None
    facility_stop_id: Optional[str] = None
    rating: float = Field(ge=1.0, le=5.0)
    review_text: Optional[str] = None


class BookingReviewOut(BaseModel):
    id: int
    booking_id: str
    review_type: str
    driver_id: Optional[int] = None
    driver_name: Optional[str] = None
    facility_name: Optional[str] = None
    facility_stop_id: Optional[str] = None
    rating: float
    review_text: Optional[str] = None
    crew_name: Optional[str] = None
    created_at: datetime

    class Config:
        from_attributes = True


def _reviewable_reached_stops(booking) -> dict:
    link = booking.magic_link
    if link is None:
        return {}
    from app.services.magic_link_service import visible_stops
    reached = {event.stop_id for event in link.reach_events}
    return {
        str(stop["id"]): stop
        for stop in visible_stops(getattr(booking, "trip_type", None), link.itinerary_stops)
        if isinstance(stop, dict) and str(stop.get("id") or "") in reached
        and stop.get("type") in {"facility", "drop", "waypoint"}
        and stop["id"] not in {"pickup", "trip_end", "trip_start"} and stop.get("is_welfare_facility") is not False
    }


@router.post("/cab/bookings/{booking_id}/reviews", response_model=BookingReviewOut)
def submit_booking_review(
    booking_id: str,
    body: BookingReviewIn,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if current_user.role != "crew":
        raise HTTPException(status_code=403, detail="Only crew can submit reviews")

    profile = db.query(CrewProfile).filter(CrewProfile.user_id == current_user.id).first()
    if not profile:
        raise HTTPException(status_code=404, detail="Crew profile not found")

    from app.db.models.booking_review import BookingReview
    from app.db.models.cab_booking import BookingStatus

    booking = db.query(CabBooking).filter(
        CabBooking.booking_id == booking_id, CabBooking.crew_id == profile.id,
    ).with_for_update().first()
    if booking is None:
        raise HTTPException(status_code=404, detail="Booking not found")
    if booking.status != BookingStatus.COMPLETED:
        raise HTTPException(status_code=400, detail="Can only review completed bookings")

    facility_name = None
    existing = db.query(BookingReview.id).filter_by(
        booking_id=booking.id, crew_id=profile.id, review_type=body.review_type,
    )
    driver = None
    if body.review_type == "driver":
        if body.driver_id is None or body.driver_id != (booking.assigned_driver_id or booking.driver_id) or body.facility_stop_id:
            raise HTTPException(status_code=400, detail="Select the assigned driver")
        driver = db.query(Driver).filter_by(id=body.driver_id).with_for_update().first()
        if driver is None:
            raise HTTPException(status_code=400, detail="Assigned driver unavailable")
        existing = existing.filter_by(driver_id=driver.id)
    elif body.review_type == "facility_stop":
        stop = _reviewable_reached_stops(booking).get(body.facility_stop_id)
        if stop is None or body.driver_id is not None:
            raise HTTPException(status_code=400, detail="Select a reached facility on this booking")
        facility_name = stop.get("name") or stop.get("address") or body.facility_stop_id
        if str(facility_name).strip().lower() in {"drop", "stop"} and stop.get("address"):
            facility_name = stop["address"]
        existing = existing.filter_by(facility_stop_id=body.facility_stop_id)
    else:
        raise HTTPException(status_code=400, detail="Unknown review type")
    if existing.first() is not None:
        raise HTTPException(status_code=409, detail="A review for this target is already saved")

    review = BookingReview(
        booking_id=booking.id,
        crew_id=profile.id,
        review_type=body.review_type,
        driver_id=body.driver_id,
        facility_name=facility_name,
        facility_stop_id=body.facility_stop_id,
        rating=body.rating,
        review_text=body.review_text,
    )
    db.add(review)
    db.flush()

    if driver:
        avg = db.query(func.avg(BookingReview.rating)).filter_by(
            driver_id=driver.id, review_type="driver",
        ).scalar()
        driver.rating = round(float(avg), 2)

    db.commit()
    db.refresh(review)
    return _serialize_review(review, db)


@router.get("/cab/bookings/{booking_id}/reviews", response_model=List[BookingReviewOut])
def get_booking_reviews(
    booking_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    booking = db.query(CabBooking).filter(CabBooking.booking_id == booking_id).first()
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")
    from app.db.models.booking_review import BookingReview
    reviews = db.query(BookingReview).filter_by(booking_id=booking.id)
    if current_user.role != "superadmin":
        profile_id = db.query(CrewProfile.id).filter_by(user_id=current_user.id).scalar() if current_user.role == "crew" else None
        if profile_id is None or booking.crew_id != profile_id:
            raise HTTPException(status_code=404, detail="Booking not found")
        reviews = reviews.filter_by(crew_id=profile_id)
    return [_serialize_review(r, db) for r in reviews]


def _serialize_review(review, db: Session) -> dict:
    driver_name = None
    if review.driver_id:
        driver = db.query(Driver).filter(Driver.id == review.driver_id).first()
        driver_name = driver.name if driver else None

    crew = db.query(CrewProfile).filter(CrewProfile.id == review.crew_id).first()

    return {
        "id": review.id,
        "booking_id": db.query(CabBooking.booking_id).filter(CabBooking.id == review.booking_id).scalar(),
        "review_type": review.review_type,
        "driver_id": review.driver_id,
        "driver_name": driver_name,
        "facility_name": review.facility_name,
        "facility_stop_id": review.facility_stop_id,
        "rating": review.rating,
        "review_text": review.review_text,
        "crew_name": crew.full_name if crew else None,
        "created_at": review.created_at,
    }
