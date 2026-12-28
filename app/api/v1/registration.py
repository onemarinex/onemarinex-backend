from datetime import timedelta, date, datetime
from typing import Annotated, Optional, List, Dict, Any
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, EmailStr, Field, StringConstraints
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.db.models.user import User
from app.db.models.crew_profile import CrewProfile
from app.db.models.aggregator_profile import AggregatorProfile
from app.db.models.agent_profile import AgentProfile
from app.db.models.shipping_company import CompanyAuditEvent
from app.db.models.email_verification import EmailVerification
from app.services.auth import NewPassword, get_password_hash, verify_password
from app.services.attempt_limits import AUTH, record_success
from app.services.auth_sessions import create_session, revoke_all_sessions
from app.services.phone_numbers import PhoneNumber, phone_taken
from app.services.email import send_email_verification_code
from app.services.crew_reference import normalize_nationality, normalize_rank
from app.api.v1.routes_auth import AuthOut
from app.api.v1.deps import require_roles
import random
import string
import secrets
import logging

router = APIRouter()
logger = logging.getLogger(__name__)

# --- Email OTP (verify-at-registration / "block") ---
OTP_TTL_MINUTES = 10
OTP_RESEND_COOLDOWN_SECONDS = 60
OTP_MAX_ATTEMPTS = 5
OTP_MAX_CODES_PER_HOUR = 5  # each code has its own guess budget, so codes are limited too


def _check_otp_locked(db: Session, email: str, code: str) -> bool:
    """Authoritative OTP check used at account creation (F05-02 / PD-01).

    Locks the latest challenge row and verifies it WITHOUT consuming it. A wrong
    code is counted and committed (monotonic attempts). On success the row lock
    stays held so a concurrent submit waits; the caller deletes the challenge in
    the same transaction that creates the account, so a correctable 409/422 or a
    failed commit leaves the challenge usable for the corrected retry."""
    rec = (
        db.query(EmailVerification)
        .filter(EmailVerification.email == email)
        .order_by(EmailVerification.id.desc())
        .populate_existing()
        .with_for_update()
        .first()
    )
    if not rec or rec.expires_at <= datetime.utcnow() or rec.attempts >= OTP_MAX_ATTEMPTS:
        return False
    if not verify_password(code, rec.code_hash):
        rec.attempts += 1
        db.commit()
        return False
    return True

# users.name holds 120 characters.
ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


class CrewRegistrationIn(BaseModel):
    # User fields
    email: EmailStr
    password: NewPassword
    mobile_number: PhoneNumber
    otp: str = Field(min_length=6, max_length=6)  # emailed verification code

    # Profile fields
    full_name: ShortText
    rank: Optional[str] = Field(default=None, max_length=64)  # chosen later in Edit Profile
    nationality: str
    passport_number: Optional[str] = Field(default=None, max_length=64)
    date_of_birth: Optional[date] = None


class SendOtpIn(BaseModel):
    email: EmailStr


class VerifyOtpIn(BaseModel):
    email: EmailStr
    code: str = Field(min_length=6, max_length=6)

class RegistrationCheckIn(BaseModel):
    email: EmailStr
    mobile_number: Optional[PhoneNumber] = None

class RegistrationCheckOut(BaseModel):
    email_exists: bool
    mobile_exists: bool

class AgentRegistrationIn(BaseModel):
    # User fields
    email: EmailStr
    password: NewPassword
    full_name: ShortText
    mobile_number: PhoneNumber
    
    # Profile fields
    agency_name: str
    location: str
    assigned_port: Optional[str] = None
    agent_identifier: Optional[str] = None

class AggregatorRegistrationIn(BaseModel):
    # User fields
    email: EmailStr
    password: NewPassword
    full_name: ShortText
    mobile_number: PhoneNumber
    
    # Profile fields
    company_name: str
    provider_type: str = Field(default="aggregator", pattern="^(partnered_driver|aggregator)$")
    operating_port_id: int
    aggregator_identifier: Optional[str] = None
    status: str = Field(default="Active", pattern="^(Active|Suspended|Inactive)$")
    crew_requests_enabled: bool = True
    agency_transfers_enabled: bool = True
    authorized_agency_ids: List[int] = Field(default_factory=list, max_length=200)

class FleetItem(BaseModel):
    type: str
    count: int
    cost_per_km: float

class AggregatorUpdate(BaseModel):
    email: Optional[EmailStr] = None
    mobile_number: Optional[PhoneNumber] = None
    password: Optional[NewPassword] = None
    company_name: Optional[str] = None
    provider_type: Optional[str] = Field(default=None, pattern="^(partnered_driver|aggregator)$")
    contact_person: Optional[str] = None
    operating_port_id: Optional[int] = None
    gst_number: Optional[str] = None
    status: Optional[str] = Field(default=None, pattern="^(Active|Suspended|Inactive)$")

    fleet: Optional[List[FleetItem]] = None
    documents: Optional[List[str]] = None
    crew_requests_enabled: Optional[bool] = None
    agency_transfers_enabled: Optional[bool] = None
    authorized_agency_ids: Optional[List[int]] = Field(default=None, max_length=200)


def _eligibility(aggregator: AggregatorProfile) -> dict:
    return {
        "crew_requests_enabled": aggregator.crew_requests_enabled,
        "agency_transfers_enabled": aggregator.agency_transfers_enabled,
        "authorized_agency_ids": aggregator.authorized_agency_ids,
    }


def _authorized_agencies(db: Session, agency_ids: List[int], port_id: int) -> List[AgentProfile]:
    """M08-15: every authorised agency must exist and serve the provider's port."""
    from app.services.agent_ports import verified_agent_port

    ids = sorted(set(agency_ids))
    agencies = db.query(AgentProfile).filter(AgentProfile.id.in_(ids)).order_by(AgentProfile.id).all() if ids else []
    if len(agencies) != len(ids):
        raise HTTPException(status_code=422, detail="Unknown agency in authorized_agency_ids")
    for agency in agencies:
        try:
            same_port = verified_agent_port(db, agency.assigned_port).id == port_id
        except HTTPException:
            same_port = False
        if not same_port:
            raise HTTPException(status_code=422, detail=f"Agency {agency.id} does not serve this provider's port")
    return agencies


def _aggregator_out(aggregator: AggregatorProfile) -> dict:
    data = {c.name: getattr(aggregator, c.name) for c in AggregatorProfile.__table__.columns}
    data["authorized_agency_ids"] = aggregator.authorized_agency_ids
    return data

@router.post("/send-otp", status_code=status.HTTP_200_OK)
def send_registration_otp(body: SendOtpIn, db: Session = Depends(get_db)):
    """Email a 6-digit verification code for a new-account signup. Rejects
    emails that are already registered (registration already reveals this via
    /registration/check, so this is not an enumeration regression)."""
    email = body.email.lower().strip()
    if db.query(User).filter(User.email == email).first():
        raise HTTPException(status_code=409, detail="Email already registered")

    # F05-03: serialise resends per address; one a minute and a few an hour, so a
    # fresh guess budget per code cannot be used to guess without limit.
    if db.bind.dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:e))"), {"e": "signup-otp:" + email})
    now = datetime.utcnow()
    previous = db.query(EmailVerification).filter(EmailVerification.email == email).order_by(EmailVerification.id.desc()).first()
    if previous and previous.created_at and now - previous.created_at < timedelta(seconds=OTP_RESEND_COOLDOWN_SECONDS):
        raise HTTPException(status_code=429, detail="Please wait a minute before requesting another code.",
                            headers={"Retry-After": str(OTP_RESEND_COOLDOWN_SECONDS)})
    # Only the newest code is ever checked; the last hour's rows stay to be counted.
    codes = db.query(EmailVerification).filter(EmailVerification.email == email)
    codes.filter(EmailVerification.created_at <= now - timedelta(hours=1)).delete()
    if codes.count() >= OTP_MAX_CODES_PER_HOUR:
        raise HTTPException(status_code=429, detail="Too many codes requested. Please try again in an hour.",
                            headers={"Retry-After": "3600"})
    code = f"{secrets.randbelow(1_000_000):06d}"
    challenge = EmailVerification(
        email=email,
        code_hash=get_password_hash(code),
        expires_at=now + timedelta(minutes=OTP_TTL_MINUTES),
    )
    db.add(challenge)
    db.commit()
    if not send_email_verification_code(to=email, code=code):
        db.delete(challenge)  # nobody received it: no wait, and it does not count
        db.commit()
        raise HTTPException(status_code=503, detail="Could not send verification code. Try again shortly.")
    return {"message": "Verification code sent."}


@router.post("/verify-otp", status_code=status.HTTP_200_OK)
def verify_registration_otp(body: VerifyOtpIn, db: Session = Depends(get_db)):
    """Non-consuming pre-check so the UI can confirm the code before the final
    submit. The authoritative single-use check runs in /registration/crew."""
    email = body.email.lower().strip()
    rec = (
        db.query(EmailVerification)
        .filter(EmailVerification.email == email)
        .order_by(EmailVerification.id.desc())
        .populate_existing()
        .with_for_update()
        .first()
    )
    if not rec or rec.expires_at <= datetime.utcnow():
        raise HTTPException(status_code=400, detail="Code expired — request a new one.")
    if rec.attempts >= OTP_MAX_ATTEMPTS:
        raise HTTPException(status_code=429, detail="Too many attempts — request a new code.")
    if not verify_password(body.code, rec.code_hash):
        rec.attempts += 1
        db.commit()
        raise HTTPException(status_code=400, detail="Invalid code.")
    rec.verified = True
    db.commit()
    return {"verified": True}


@router.post("/crew", response_model=AuthOut, status_code=status.HTTP_201_CREATED)
def register_crew(body: CrewRegistrationIn, db: Session = Depends(get_db)):
    email = body.email.lower().strip()

    # Block account creation until the emailed OTP is verified. It is consumed
    # only together with the account commit below (single-use, F05-02).
    if not _check_otp_locked(db, email, body.otp):
        raise HTTPException(status_code=400, detail="Invalid or expired verification code")

    # Check if user already exists
    if db.query(User).filter(User.email == email).first():
        raise HTTPException(status_code=409, detail="Email already registered")

    if phone_taken(db, body.mobile_number):
        raise HTTPException(status_code=409, detail="Mobile number already registered")

    try:
        nationality = normalize_nationality(body.nationality, strict=True)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    # A passport is the one identifier that is genuinely one per person, and it
    # becomes part of the HPID, so a placeholder typed here follows someone
    # around permanently. Sign-up checked the email and the mobile number and
    # nothing else, which is how accounts under "U" and "NOT_PROVIDED" exist —
    # three different people share the first of those.
    # D07-R01: passport and nationality are both required and identify a person
    # as a normalized pair; the same passport under a different nationality is
    # a different person.
    from app.services.crew_identity import (
        CrewIdentityConflict,
        passport_already_registered,
        validate_passport_number,
    )

    try:
        passport = validate_passport_number(body.passport_number)
    except CrewIdentityConflict as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    # Two concurrent sign-ups for one (passport, nationality) pair would both
    # pass the check below. A transaction lock serializes them without a
    # unique index, which existing duplicate legacy rows would refuse.
    if db.get_bind().dialect.name == "postgresql":
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
            {"key": f"crew-signup:{nationality.upper()}:{passport}"},
        )
    if passport_already_registered(db, passport, nationality=nationality) is not None:
        raise HTTPException(
            status_code=409,
            detail=(
                "An account already exists for this passport number. "
                "Sign in instead, or reset the password on that account."
            ),
        )

    # Every correctable check passed: consume the challenge in the same
    # transaction as the account so a failed commit restores it.
    db.query(EmailVerification).filter(EmailVerification.email == email).delete()

    # 1. Create User
    user = User(
        name=body.full_name,
        email=email,
        mobile_number=body.mobile_number,
        hashed_password=get_password_hash(body.password),
        role="crew"
    )
    db.add(user)
    db.flush()  # Get user.id without committing

    # 2. Create Crew Profile
    crew_profile = CrewProfile(
        user_id=user.id,
        full_name=body.full_name,
        rank=normalize_rank(body.rank) or "other",
        nationality=nationality,
        # Canonical form, so a later comparison is not defeated by spacing.
        passport_number=passport,
        date_of_birth=body.date_of_birth,
        # F05-07: no HPID at signup; the public reference is the assignment's.
        # F05-09: committed with the account so a failed link stays recoverable.
        linkage_status="PENDING",
    )
    db.add(crew_profile)
    db.flush() # Get crew_profile.id

    try:
        token, refresh_token = create_session(db, user, "user")
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("registration could not be saved")
        raise HTTPException(status_code=500, detail="Could not create the account. Please try again.")

    db.refresh(crew_profile)
    # Manifest and historical linkage run after the account commit (so a link
    # fault cannot lose the account) and their outcome is persisted and
    # returned instead of reporting success-as-linked.
    from app.api.v1.routes_crew import run_signup_linkage

    linkage_status = run_signup_linkage(db, crew_profile)
    db.refresh(user)

    return AuthOut(access_token=token, refresh_token=refresh_token, role=user.role, linkage_status=linkage_status)

@router.post("/agent", response_model=AuthOut, status_code=status.HTTP_201_CREATED)
def register_agent(body: AgentRegistrationIn, db: Session = Depends(get_db)):
    raise HTTPException(status_code=403, detail="Agent accounts are created by a Super Admin")

@router.post("/aggregator", status_code=status.HTTP_201_CREATED)
def register_aggregator(
    body: AggregatorRegistrationIn,
    db: Session = Depends(get_db),
    # PD-09 / F08-01 / F08-06: Central Super Admin is the only actor that onboards aggregators.
    # A dependency, so auth is decided before the body is validated.
    current_user: User = Depends(require_roles(["superadmin"])),
):
    email = body.email.lower().strip()

    # Check if user already exists
    if db.query(User).filter(User.email == email).first():
        raise HTTPException(status_code=409, detail="Email already registered")

    if phone_taken(db, body.mobile_number):
        raise HTTPException(status_code=409, detail="Mobile number already registered")
    agencies = _authorized_agencies(db, body.authorized_agency_ids, body.operating_port_id)

    # 1. Create User
    user = User(
        name=body.full_name,
        email=email,
        mobile_number=body.mobile_number,
        hashed_password=get_password_hash(body.password),
        role="aggregator",
        must_change_password=True,
    )
    db.add(user)
    db.flush()

    # 2. Create Aggregator Profile
    agg_id = body.aggregator_identifier
    if not agg_id:
        rand_part = ''.join(random.choices(string.digits, k=4))
        agg_id = f"AGG-{random.randint(10000, 99999)}-{rand_part}"

    aggregator_profile = AggregatorProfile(
        user_id=user.id,
        company_name=body.company_name,
        provider_type=body.provider_type,
        operating_port_id=body.operating_port_id,
        aggregator_identifier=agg_id,
        contact_person=body.full_name,
        status=body.status,
        crew_requests_enabled=body.crew_requests_enabled,
        agency_transfers_enabled=body.agency_transfers_enabled,
        authorized_agencies=agencies,
    )
    db.add(aggregator_profile)
    db.flush()
    db.add(CompanyAuditEvent(actor_user_id=current_user.id, target_type="aggregator",
        target_id=aggregator_profile.id, action="provider_eligibility_set",
        before_state=None, after_state=_eligibility(aggregator_profile)))

    try:
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("registration could not be saved")
        raise HTTPException(status_code=500, detail="Could not create the account. Please try again.")

    db.refresh(aggregator_profile)
    logger.info("aggregator_created actor=%s aggregator=%s user=%s", current_user.id, aggregator_profile.id, user.id)
    # No session is issued: the admin must not receive the new account's tokens.
    return {"message": "Aggregator created successfully", "data": _aggregator_out(aggregator_profile)}

@router.post("/check", response_model=RegistrationCheckOut)
def registration_check(body: RegistrationCheckIn, db: Session = Depends(get_db)):
    email = body.email.lower().strip()

    email_exists = db.query(User).filter(User.email == email).first() is not None
    mobile_exists = False
    if body.mobile_number:
        mobile_exists = phone_taken(db, body.mobile_number)

    return RegistrationCheckOut(
        email_exists=email_exists,
        mobile_exists=mobile_exists,
    )

@router.put("/aggregator/{agg_id}")
def update_aggregator(
    agg_id: int,
    payload: AggregatorUpdate,
    db: Session = Depends(get_db),
    # PD-09 / F08-01: only the Central Super Admin edits identity, credentials, status and port.
    current_user: User = Depends(require_roles(["superadmin"])),
):
    aggregator = db.query(AggregatorProfile).filter(AggregatorProfile.id == agg_id).with_for_update().first()

    if not aggregator:
        raise HTTPException(status_code=404, detail="Aggregator not found")

    update_data = payload.dict(exclude_unset=True)
    # Explicit nulls must not blank NOT NULL profile columns.
    for key in ("company_name", "provider_type", "operating_port_id", "status",
                "crew_requests_enabled", "agency_transfers_enabled", "authorized_agency_ids"):
        if update_data.get(key, "") is None:
            update_data.pop(key)

    before_eligibility = _eligibility(aggregator)
    agency_ids = update_data.pop("authorized_agency_ids", None)
    port_id = update_data.get("operating_port_id", aggregator.operating_port_id)
    if agency_ids is not None or port_id != aggregator.operating_port_id:
        # A port move re-checks the kept list so no cross-port mapping survives.
        aggregator.authorized_agencies = _authorized_agencies(
            db, aggregator.authorized_agency_ids if agency_ids is None else agency_ids, port_id)

    # email/mobile_number/password live on the linked User row, not AggregatorProfile
    user_fields = {"email", "mobile_number", "password"}
    user_updates = {k: update_data.pop(k) for k in list(update_data.keys()) if k in user_fields}
    if user_updates:
        user = db.query(User).filter(User.id == aggregator.user_id).with_for_update().first()
        if user:
            if user_updates.get("email"):
                if user_updates["email"].lower().strip() != user.email:
                    revoke_all_sessions(db, user.id, "user")
                user.email = user_updates["email"].lower().strip()
            if user_updates.get("mobile_number"):
                user.mobile_number = user_updates["mobile_number"]
            if user_updates.get("password"):
                user.hashed_password = get_password_hash(user_updates["password"])
                user.must_change_password = True
                record_success(user, fields=AUTH)  # the lockout guarded the old password
                revoke_all_sessions(db, user.id, "user")

    # Leaving Active ends existing sessions so old bearers cannot keep operating.
    if update_data.get("status") and update_data["status"] != "Active" and aggregator.status != update_data["status"]:
        revoke_all_sessions(db, aggregator.user_id, "user")

    for key, value in update_data.items():
        setattr(aggregator, key, value)

    if set(update_data) & {"status", "operating_port_id", "provider_type", "crew_requests_enabled"}:
        db.flush()
        from app.services.booking_service import reconcile_withdrawn_provider_offers
        reconcile_withdrawn_provider_offers(db, aggregator.id, current_user.id)

    after_eligibility = _eligibility(aggregator)
    if after_eligibility != before_eligibility:
        db.add(CompanyAuditEvent(actor_user_id=current_user.id, target_type="aggregator",
            target_id=aggregator.id, action="provider_eligibility_changed",
            before_state=before_eligibility, after_state=after_eligibility))

    db.commit()
    db.refresh(aggregator)
    # shortcut: audit is a structured log line (field names only, never values); a durable aggregator audit table needs an approved migration.
    logger.info(
        "aggregator_updated actor=%s aggregator=%s fields=%s",
        current_user.id, aggregator.id, sorted(set(update_data) | set(user_updates)),
    )

    return {
        "message": "Aggregator updated successfully",
        "data": _aggregator_out(aggregator)
    }
