from fastapi import Response
from app.services.result_limits import capped_response
from fastapi import APIRouter, Depends, HTTPException, status, Header
from sqlalchemy.orm import Session
from sqlalchemy import func, or_, text
from typing import List, Optional
from datetime import datetime, timezone
import logging
import uuid
from app.db.session import get_db
from app.db.models.driver import Driver, RETIRED
from app.db.models.cab_booking import CabBooking, BookingStatus
from app.db.models.agency_transfer import AgencyTransfer
from app.db.models.aggregator_profile import AggregatorProfile
from app.db.models.pricing_controls import PricingVehicleCategory
from app.api.v1.routes_auth import get_current_user
from app.api.v1.deps import get_current_driver
from app.services.booking_service import CompleteRideIn
from app.services.driver_reviews import with_review_counts
from app.services.auth import NewPassword, get_password_hash, verify_password
from app.services.attempt_limits import AUTH, record_success
from app.services.auth_sessions import create_session, resolve_session, revoke_all_sessions, revoke_other_sessions, revoke_session, rotate_session
from pydantic import BaseModel, Field
import secrets
from datetime import timedelta
from app.api.v1.deps import get_provisional_driver
from app.db.models.password_reset import PasswordReset
from app.services.email import send_driver_setup_code

router = APIRouter()
logger = logging.getLogger(__name__)

SETUP_CODE_TTL_HOURS = 24
ENDED_BOOKING_STATUSES = [BookingStatus.COMPLETED, BookingStatus.CANCELLED, BookingStatus.PROVIDER_REJECTED]
ENDED_TRANSFER_STATUSES = ["COMPLETED", "CANCELLED", "DECLINED"]


def _issue_setup_code(db: Session, driver: Driver) -> bool:
    """Replace any earlier code with a fresh single-use one and email it.
    The code is stored hashed and never returned in a response."""
    db.query(PasswordReset).filter(PasswordReset.driver_id == driver.id).delete()
    if not driver.email:
        db.commit()
        return False
    code = f"{secrets.randbelow(1_000_000):06d}"
    db.add(PasswordReset(
        driver_id=driver.id,
        token=get_password_hash(code),
        expires_at=datetime.utcnow() + timedelta(hours=SETUP_CODE_TTL_HOURS),
    ))
    db.commit()
    sent = send_driver_setup_code(to=driver.email, name=driver.name, code=code, hours=SETUP_CODE_TTL_HOURS)
    if not sent:
        # Nobody holds an undelivered code; with none outstanding the provider sees "email_failed".
        db.query(PasswordReset).filter(PasswordReset.driver_id == driver.id).delete()
        db.commit()
    return sent


def _active_provider(db: Session, current_user) -> AggregatorProfile:
    """Provisioning and access resets are new work: only an Active provider may do them."""
    aggregator = db.query(AggregatorProfile).filter(AggregatorProfile.user_id == current_user.id).first()
    if not aggregator:
        raise HTTPException(status_code=403, detail="Not an aggregator")
    if (aggregator.status or "").strip().lower() != "active":
        raise HTTPException(status_code=403, detail="Provider account is not active")
    return aggregator


def _claim_driver_email(db: Session, email: str, exclude_id: Optional[int] = None) -> str:
    """Driver emails are sign-in names, so unique case-insensitively across all providers.
    shortcut: enforced in code (existing rows may hold duplicates); a DB unique index is an owner decision."""
    email = email.strip().lower()
    if db.bind.dialect.name == "postgresql":
        # Serialises concurrent claims of the same address until commit.
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:e))"), {"e": "driver-email:" + email})
    query = db.query(Driver.id).filter(func.lower(Driver.email) == email)
    if exclude_id is not None:
        query = query.filter(Driver.id != exclude_id)
    if query.first():
        raise HTTPException(status_code=409, detail="A driver with this email already exists")
    return email


def _with_setup_status(db: Session, drivers: List[Driver]) -> List[Driver]:
    """Provider-visible onboarding state; None once the driver has their own password."""
    pending = [d.id for d in drivers if d.is_temp_password == 1 and d.status != RETIRED]
    codes = {r.driver_id: r.expires_at for r in db.query(PasswordReset).filter(PasswordReset.driver_id.in_(pending))} if pending else {}
    now = datetime.utcnow()
    for d in drivers:
        if d.id not in pending:
            d.setup_status = None
        elif d.hashed_password:
            d.setup_status = "temporary_password"
        elif d.id in codes:
            d.setup_status = "code_sent" if codes[d.id] >= now else "code_expired"
        else:
            d.setup_status = "email_failed"
    return with_review_counts(db, drivers)

class DriverBase(BaseModel):
    name: str
    email: Optional[str] = None
    phone: str
    license_number: Optional[str] = None
    vehicle_number: str
    vehicle_type: Optional[str] = None
    vehicle_name: Optional[str] = None
    profile_image: Optional[str] = None

class DriverCreate(DriverBase):
    # Many drivers have no usable email; without one they sign in with their Driver ID.
    email: Optional[str] = Field(None, min_length=3, pattern=r"^[^@\s]+@[^@\s]+$")

class DriverResponse(DriverBase):
    id: int
    hpid: Optional[str] = None
    status: str
    rating: float
    review_count: Optional[int] = None
    total_rides: int = 0
    today_rides: int = 0
    today_rides_timezone: Optional[str] = None
    is_reset_requested: int = 0
    setup_status: Optional[str] = None

    class Config:
        from_attributes = True

def _with_ride_counts(db: Session, aggregator: AggregatorProfile, drivers: List[Driver]) -> None:
    """Use one port-day window and one aggregate query for list and detail."""
    if not drivers:
        return
    from app.services.port_time import port_day_bounds, strict_port_timezone

    zone = strict_port_timezone(db, port_id=aggregator.operating_port_id) or "UTC"
    start, end, _ = port_day_bounds(None, zone)
    rows = db.query(
        CabBooking.driver_id,
        func.count(),
        func.count().filter(CabBooking.created_at >= start, CabBooking.created_at < end),
    ).filter(CabBooking.driver_id.in_([d.id for d in drivers])).group_by(CabBooking.driver_id)
    counts = {driver_id: (total, today) for driver_id, total, today in rows}
    for driver in drivers:
        driver.total_rides, driver.today_rides = counts.get(driver.id, (0, 0))
        driver.today_rides_timezone = zone


@router.get("/", response_model=List[DriverResponse])
async def get_drivers(
    db: Session = Depends(get_db),
    current_user = Depends(get_current_user)
):
    aggregator = db.query(AggregatorProfile).filter(AggregatorProfile.user_id == current_user.id).first()
    if not aggregator:
        raise HTTPException(status_code=403, detail="Not an aggregator")
    
    drivers = db.query(Driver).filter(Driver.aggregator_id == aggregator.id).all()
    _with_ride_counts(db, aggregator, drivers)
    return _with_setup_status(db, drivers)

class DriverCreated(DriverResponse):
    email_sent: bool
    temporary_password: str  # shown once to the provider, who hands it to the driver


@router.post("/", response_model=DriverCreated)
async def create_driver(
    driver_in: DriverCreate,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_user)
):
    aggregator = _active_provider(db, current_user)

    driver_data = driver_in.model_dump()
    if driver_data["email"]:
        driver_data["email"] = _claim_driver_email(db, driver_data["email"])
    temporary_password = secrets.token_urlsafe(9)

    if driver_data.get("vehicle_type"):
        vehicle_category = (
            db.query(PricingVehicleCategory)
            .filter(
                PricingVehicleCategory.port_id == aggregator.operating_port_id,
                PricingVehicleCategory.is_active == True,
                or_(
                    PricingVehicleCategory.name == driver_data["vehicle_type"],
                    PricingVehicleCategory.code == driver_data["vehicle_type"],
                ),
            )
            .first()
        )
        if not vehicle_category:
            raise HTTPException(
                status_code=400,
                detail="Vehicle type must be one of the active SuperAdmin vehicle categories for this port",
            )
    
    driver = Driver(
        **driver_data,
        hashed_password=get_password_hash(temporary_password),
        aggregator_id=aggregator.id,
        is_temp_password=1
    )

    # Generate HPID if not provided
    if not driver.hpid:
        driver.hpid = f"HPID-D-{uuid.uuid4().hex[:6].upper()}"

    db.add(driver)
    db.flush()
    email_sent = _issue_setup_code(db, driver)
    _with_setup_status(db, [driver])
    return DriverCreated(**DriverResponse.model_validate(driver).model_dump(), email_sent=email_sent,
                         temporary_password=temporary_password)

class DriverLoginIn(BaseModel):
    email: str
    password: str

@router.post("/login")
async def driver_login(body: DriverLoginIn, db: Session = Depends(get_db)):
    from app.api.v1.routes_auth import _check_credential

    driver = db.query(Driver).filter(Driver.email == body.email).with_for_update().first()
    if not _check_credential(db, driver, body.password,
                             driver.hashed_password if driver else ""):
        raise HTTPException(status_code=401, detail="Invalid credentials")
    if driver.status == RETIRED:
        raise HTTPException(status_code=403, detail="Driver account retired")

    token, refresh_token = create_session(db, driver, "driver")
    db.commit()
    return {
        "access_token": token,
        "refresh_token": refresh_token,
        "token_type": "bearer",
        "role": "driver",
        "must_change_password": driver.is_temp_password == 1,
        "name": driver.name,
        "aggregator_name": driver.aggregator.company_name if driver.aggregator else None
    }

class DriverRefreshIn(BaseModel):
    refresh_token: str


class DriverLogoutIn(BaseModel):
    refresh_token: Optional[str] = None


@router.post("/logout", status_code=204)
async def driver_logout(body: DriverLogoutIn, db: Session = Depends(get_db), authorization: Optional[str] = Header(None)):
    resolved = resolve_session(db, body.refresh_token, "driver", "refresh", lock=True, allow_rotated_refresh=True) if body.refresh_token else None
    if not resolved and authorization and authorization.lower().startswith("bearer "):
        resolved = resolve_session(db, authorization.split(" ", 1)[1].strip(), "driver", lock=True)
    if resolved:
        revoke_session(resolved[1])
        db.commit()
    return Response(status_code=204)

@router.post("/refresh")
async def driver_refresh(body: DriverRefreshIn, db: Session = Depends(get_db)):
    result = rotate_session(db, body.refresh_token, "driver")
    if not result:
        raise HTTPException(status_code=401, detail="Invalid refresh token")
    driver, (access_token, refresh_token) = result
    db.commit()

    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_type": "bearer",
        "role": "driver",
    }

class UpdatePasswordIn(BaseModel):
    old_password: str
    new_password: NewPassword

@router.post("/update-password")
async def update_password(
    body: UpdatePasswordIn,
    db: Session = Depends(get_db),
    # The one route a provisional driver may call: choosing an own password is enrollment.
    current_driver: Driver = Depends(get_provisional_driver),
    authorization: Optional[str] = Header(None),
):
    current_driver = db.query(Driver).filter(Driver.id == current_driver.id).populate_existing().with_for_update().first()
    if current_driver is None:
        raise HTTPException(status_code=401, detail="Invalid session")
    if not current_driver.hashed_password or not verify_password(body.old_password, current_driver.hashed_password):
        raise HTTPException(status_code=400, detail="Incorrect old password")
    if body.new_password == body.old_password:
        raise HTTPException(status_code=400, detail="Choose a password different from the old one")

    current_driver.hashed_password = get_password_hash(body.new_password)
    current_driver.is_temp_password = 0
    db.query(PasswordReset).filter(PasswordReset.driver_id == current_driver.id).delete()
    revoke_other_sessions(db, current_driver.id, "driver", authorization)
    db.commit()
    return {"message": "Password updated successfully"}

class ProfileUpdateIn(BaseModel):
    name: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    old_password: Optional[str] = None
    new_password: Optional[NewPassword] = None

@router.get("/profile", response_model=DriverResponse)
async def get_driver_profile(current_driver: Driver = Depends(get_current_driver), db: Session = Depends(get_db)):
    aggregator = db.get(AggregatorProfile, current_driver.aggregator_id)
    if aggregator is not None:
        _with_ride_counts(db, aggregator, [current_driver])
    return current_driver

@router.patch("/profile", response_model=DriverResponse)
async def update_driver_profile(
    body: ProfileUpdateIn,
    db: Session = Depends(get_db),
    current_driver: Driver = Depends(get_current_driver),
    authorization: Optional[str] = Header(None),
):
    current_driver = db.query(Driver).filter(Driver.id == current_driver.id).populate_existing().with_for_update().first()
    if current_driver is None:
        raise HTTPException(status_code=401, detail="Invalid session")
    new_email = _claim_driver_email(db, body.email, exclude_id=current_driver.id) if body.email else None
    email_changes = bool(new_email and new_email != (current_driver.email or "").lower())
    if body.new_password:
        if not body.old_password:
            raise HTTPException(status_code=400, detail="Old password required to set new password")
        if not current_driver.hashed_password or not verify_password(body.old_password, current_driver.hashed_password):
            raise HTTPException(status_code=400, detail="Incorrect old password")
        current_driver.hashed_password = get_password_hash(body.new_password)
        current_driver.is_temp_password = 0
    # A sign-in name change ends every session; a password change ends all but this one.
    if email_changes:
        revoke_all_sessions(db, current_driver.id, "driver")
    elif body.new_password:
        revoke_other_sessions(db, current_driver.id, "driver", authorization)
    if body.name:
        current_driver.name = body.name
    if new_email:
        current_driver.email = new_email
    if body.phone:
        current_driver.phone = body.phone

    db.commit()
    db.refresh(current_driver)
    return current_driver

def _driver_ride(ride, driver_id=None):
    result = {field: getattr(ride, field) for field in (
        "id", "booking_id", "pickup_address", "pickup_lat", "pickup_lng",
        "drop_address", "drop_lat", "drop_lng", "vehicle_name", "estimated_price",
        "num_passengers", "agent_number", "port", "status", "scheduled_time",
        "arrived_at", "created_at", "trip_started_at", "trip_completed_at", "final_return_at",
    )}
    if driver_id is not None and driver_id == (ride.assigned_driver_id or ride.driver_id):
        result["planned_return_time"] = getattr(ride, "planned_return_time", None)
        # Stops, immigration checkpoints and expenses are recorded on the trip link, not in this app.
        if ride.status in ("on_trip", "in_progress") and ride.magic_link:
            result["trip_link"] = f"/magic-link/{ride.magic_link.token}"
    result["crew"] = {"full_name": ride.crew.full_name} if ride.crew else None
    return result


@router.get("/assigned-rides")
async def get_assigned_rides(
    db: Session = Depends(get_db),
    driver: Driver = Depends(get_current_driver),
):
    from app.db.models.cab_booking import CabBooking
    from sqlalchemy.orm import joinedload
    from app.db.models.cab_booking import BookingStatus
    rides = db.query(CabBooking).options(joinedload(CabBooking.crew), joinedload(CabBooking.magic_link)).filter(
        or_(CabBooking.driver_id == driver.id, CabBooking.assigned_driver_id == driver.id),
        CabBooking.status.in_([
            BookingStatus.DRIVER_ASSIGNED,
            BookingStatus.DRIVER_ACCEPTED,
            BookingStatus.ARRIVED,
            BookingStatus.ON_TRIP,
            BookingStatus.CONFIRMED,
            BookingStatus.IN_PROGRESS,
        ])
    ).all()
    
    return [_driver_ride(ride, driver.id) for ride in rides]

@router.get("/rides")
async def get_driver_rides(
    response: Response,
    limit: Optional[int] = None,
    db: Session = Depends(get_db),
    driver: Driver = Depends(get_current_driver),
):
    from app.db.models.cab_booking import CabBooking
    from sqlalchemy.orm import joinedload

    # Every ride this driver has ever done, newest first. Ordered already, so
    # a ceiling loses the oldest -- the right end to lose.
    rides = capped_response(
        response,
        db.query(CabBooking).options(joinedload(CabBooking.crew)).filter(
            or_(CabBooking.driver_id == driver.id,
                CabBooking.assigned_driver_id == driver.id)
        ).order_by(CabBooking.created_at.desc(), CabBooking.id.desc()),
        limit=limit,
    )
    return [_driver_ride(ride, driver.id) for ride in rides]

@router.post("/rides/{ride_id}/accept")
async def accept_ride(
    ride_id: int,
    db: Session = Depends(get_db),
    current_driver: Driver = Depends(get_current_driver)
):
    from app.db.models.cab_booking import CabBooking
    from app.services.booking_service import driver_accept_booking, serialize_booking

    ride = db.query(CabBooking).filter(
        CabBooking.id == ride_id,
        or_(CabBooking.driver_id == current_driver.id, CabBooking.assigned_driver_id == current_driver.id),
    ).first()
    if not ride:
        raise HTTPException(status_code=404, detail="Ride not found or not assigned to you")

    updated = driver_accept_booking(db, ride, current_driver)
    return {
        "message": "Ride accepted",
        "booking": serialize_booking(updated),
    }

@router.post("/rides/{ride_id}/arrive")
async def driver_arrived(
    ride_id: int,
    db: Session = Depends(get_db),
    driver: Driver = Depends(get_current_driver),
):
    from app.db.models.cab_booking import BookingStatus, CabBooking

    # F07-05: locked so a crew cancellation and this arrival cannot both win.
    ride = (db.query(CabBooking).filter(CabBooking.id == ride_id, CabBooking.driver_id == driver.id)
            .with_for_update().populate_existing().first())
    if not ride:
        raise HTTPException(status_code=404, detail="Ride not found")
    # F09-06: arrival may only follow assignment; it must never rewrite a started or terminal trip.
    if ride.status == BookingStatus.ARRIVED:
        return {"message": "Arrival recorded"}
    if ride.status not in {BookingStatus.DRIVER_ASSIGNED, BookingStatus.DRIVER_ACCEPTED}:
        raise HTTPException(status_code=400, detail="Arrival cannot be recorded in current status")

    first_arrival = ride.arrived_at is None  # the trip link may have recorded it already
    if first_arrival:
        ride.arrived_at = datetime.now(timezone.utc)
    ride.status = BookingStatus.ARRIVED
    from app.db.models.booking_timeline import TimelineEventType
    from app.services.timeline_service import create_timeline_event
    create_timeline_event(db, booking_db_id=ride.id, event_type=TimelineEventType.DRIVER_ARRIVED,
                          actor_id=driver.id, actor_type="driver", event_time=ride.arrived_at)
    # F11-03: durable intent commits with the arrival; sent after commit.
    from app.services.booking_notices import add_arrival_notice, deliver
    if first_arrival:
        add_arrival_notice(db, ride)
    db.commit()
    deliver(db, booking_id=ride.id)

    return {"message": "Arrival recorded"}

class StartRideIn(BaseModel):
    otp: str

@router.post("/rides/{ride_id}/start")
async def start_ride(
    ride_id: int,
    body: StartRideIn,
    db: Session = Depends(get_db),
    current_driver: Driver = Depends(get_current_driver)
):
    from app.db.models.cab_booking import CabBooking
    from app.services.booking_service import serialize_booking, start_trip

    ride = db.query(CabBooking).filter(
        CabBooking.id == ride_id,
        or_(CabBooking.driver_id == current_driver.id, CabBooking.assigned_driver_id == current_driver.id),
    ).first()
    if not ride:
        raise HTTPException(status_code=404, detail="Ride not found")

    # OTP check, attempt limits and the row lock live in start_trip so every
    # start path (this one and /bookings/{id}/start-trip) shares them.
    updated = start_trip(db, ride, current_driver, body.otp)
    return {"message": "Ride started", "booking": serialize_booking(updated)}

@router.post("/rides/{ride_id}/complete")
async def complete_ride(
    ride_id: int,
    body: CompleteRideIn = CompleteRideIn(),
    db: Session = Depends(get_db),
    current_driver: Driver = Depends(get_current_driver)
):
    from app.db.models.cab_booking import CabBooking
    from app.services.booking_service import complete_trip, serialize_booking

    ride = db.query(CabBooking).filter(
        CabBooking.id == ride_id,
        or_(CabBooking.driver_id == current_driver.id, CabBooking.assigned_driver_id == current_driver.id),
    ).first()
    if not ride:
        raise HTTPException(status_code=404, detail="Ride not found")

    updated = complete_trip(db, ride, current_driver, **body.model_dump())
    return {"message": "Ride completed", "booking": serialize_booking(updated)}

@router.get("/{driver_id}", response_model=DriverResponse)
async def get_driver_details(
    driver_id: int,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_user)
):
    aggregator = db.query(AggregatorProfile).filter(AggregatorProfile.user_id == current_user.id).first()
    if not aggregator:
        raise HTTPException(status_code=403, detail="Not an aggregator")
    
    driver = db.query(Driver).filter(Driver.id == driver_id, Driver.aggregator_id == aggregator.id).first()
    if not driver:
        raise HTTPException(status_code=404, detail="Driver not found")
        
    _with_ride_counts(db, aggregator, [driver])
    _with_setup_status(db, [driver])
    return driver

@router.delete("/{driver_id}")
async def delete_driver(
    driver_id: int,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_user)
):
    aggregator = db.query(AggregatorProfile).filter(AggregatorProfile.user_id == current_user.id).first()
    if not aggregator:
        raise HTTPException(status_code=403, detail="Not an aggregator")
    
    # Locked so a concurrent assignment (which locks the same row) cannot slip in.
    driver = db.query(Driver).filter(Driver.id == driver_id, Driver.aggregator_id == aggregator.id).with_for_update().first()
    if not driver:
        raise HTTPException(status_code=404, detail="Driver not found")
    if driver.status == RETIRED:
        return {"message": "Driver already retired", "id": driver.id, "status": driver.status}

    # PD-09 / F08-09: no mid-trip retirement; the driver must finish (or be reassigned off) current work first.
    active_bookings = db.query(CabBooking.id).filter(
        or_(CabBooking.assigned_driver_id == driver.id, CabBooking.driver_id == driver.id),
        CabBooking.status.notin_(ENDED_BOOKING_STATUSES),
    ).count()
    active_transfers = db.query(AgencyTransfer.id).filter(
        AgencyTransfer.driver_id == driver.id,
        AgencyTransfer.status.notin_(ENDED_TRANSFER_STATUSES),
    ).count()
    if active_bookings or active_transfers:
        raise HTTPException(
            status_code=409,
            detail="Driver has a trip in progress or assigned. Complete or reassign it before retiring the driver.",
        )

    # Soft retirement: row, ID, trips and ratings stay; access and new work stop.
    driver.status = RETIRED
    revoke_all_sessions(db, driver.id, "driver")
    db.query(PasswordReset).filter(PasswordReset.driver_id == driver.id).delete()
    db.commit()
    return {"message": "Driver retired", "id": driver.id, "status": driver.status}

class ResetRequestIn(BaseModel):
    email: str

RESET_REQUEST_MESSAGE = "If that email belongs to a driver, the request has been sent to their transport provider."


@router.post("/request-reset")
async def request_password_reset(body: ResetRequestIn, db: Session = Depends(get_db)):
    # Same answer for known and unknown emails, so this cannot probe membership.
    driver = db.query(Driver).filter(func.lower(Driver.email) == body.email.strip().lower()).first()
    if driver:
        driver.is_reset_requested = 1
        db.commit()
    return {"message": RESET_REQUEST_MESSAGE}


class SetupPasswordIn(BaseModel):
    email: str
    code: str
    new_password: NewPassword


@router.post("/setup-password")
async def setup_driver_password(body: SetupPasswordIn, db: Session = Depends(get_db)):
    """Redeem the single-use setup/reset code a provider issued."""
    from app.api.v1.routes_auth import check_reset_challenge

    generic_error = HTTPException(status_code=400, detail="Invalid or expired setup code")
    # Existing rows may share an email; only a driver holding a code can redeem one.
    driver = (
        db.query(Driver).filter(func.lower(Driver.email) == body.email.strip().lower(),
                                Driver.id.in_(db.query(PasswordReset.driver_id)))
        .order_by(Driver.id.desc()).with_for_update().first()
    )
    reset = (
        db.query(PasswordReset).filter(PasswordReset.driver_id == driver.id)
        .order_by(PasswordReset.id.desc()).with_for_update().first()
    ) if driver else None
    if not reset or reset.expires_at <= datetime.utcnow():
        raise generic_error
    if not check_reset_challenge(db, reset, body.code):
        raise generic_error

    driver.hashed_password = get_password_hash(body.new_password)
    driver.is_temp_password = 0
    driver.is_reset_requested = 0
    record_success(driver, fields=AUTH)  # the lockout guarded the old password
    revoke_all_sessions(db, driver.id, "driver")
    db.query(PasswordReset).filter(PasswordReset.driver_id == driver.id).delete()
    db.commit()
    return {"message": "Password set. You can now sign in."}


@router.post("/{driver_id}/reset-password")
async def reset_driver_password(
    driver_id: int,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_user)
):
    aggregator = _active_provider(db, current_user)

    driver = db.query(Driver).filter(Driver.id == driver_id, Driver.aggregator_id == aggregator.id).with_for_update().first()
    if not driver:
        raise HTTPException(status_code=404, detail="Driver not found")
    if driver.status == RETIRED:
        raise HTTPException(status_code=409, detail="Driver is retired")

    # Any provider-chosen value in the body is ignored; the old password and every session stop working.
    temporary_password = secrets.token_urlsafe(9)
    driver.hashed_password = get_password_hash(temporary_password)
    record_success(driver, fields=AUTH)  # the lockout guarded the old password
    if not driver.hpid:
        driver.hpid = f"HPID-D-{uuid.uuid4().hex[:6].upper()}"
    revoke_all_sessions(db, driver.id, "driver")
    driver.is_temp_password = 1
    driver.is_reset_requested = 0

    email_sent = _issue_setup_code(db, driver)
    return {"message": "Access reset. Give the driver this temporary password.", "email_sent": email_sent,
            "sign_in_name": driver.email or driver.hpid, "temporary_password": temporary_password}
