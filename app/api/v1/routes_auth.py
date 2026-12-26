import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    status,
    Header,
    Response,
)
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import case, func, or_
from sqlalchemy.orm import Session

from app.db.session import get_db
    # ensure these models are imported so relationships are configured
from app.db.models.user import User
from app.services.auth import (
    NewPassword,
    get_password_hash,
    verify_password,
    require_active_account,
)
from app.services.attempt_limits import AUTH, record_success
from app.services.auth_sessions import create_session, resolve_session, revoke_all_sessions, revoke_other_sessions, revoke_session, rotate_session

router = APIRouter()


# ----------------------------
# Auth helpers / dependencies
# ----------------------------
def get_current_user(
    db: Session = Depends(get_db),
    authorization: Optional[str] = Header(None),
) -> User:
    """
    Extract current user from Bearer token in the Authorization header.
    """
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing bearer token",
        )
    token = authorization.split(" ", 1)[1].strip()
    resolved = resolve_session(db, token, "user")
    if not resolved:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token",
        )

    return resolved[0]


def get_provisional_user(
    db: Session = Depends(get_db),
    authorization: Optional[str] = Header(None),
) -> User:
    """Any signed-in user, including one still on a password somebody else chose.
    Only the change-password route may use this."""
    token = (authorization or "").partition(" ")[2].strip()
    resolved = resolve_session(db, token, "user", require_active=False)
    if not resolved:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
    require_active_account(db, resolved[0])
    return resolved[0]


def get_current_user_optional(
    db: Session = Depends(get_db),
    authorization: Optional[str] = Header(None),
) -> Optional[User]:
    """The signed-in user, or None — never raises.

    For endpoints that must keep serving anonymous callers but can tailor the
    response when they do know who is asking. Port rules are the case: the
    screen is readable without signing in, yet an agent's own rules must reach
    only their crew.
    """
    try:
        return get_current_user(db=db, authorization=authorization)
    except HTTPException:
        return None


@router.get("/workspaces")
def authorized_workspaces(response: Response, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Discover navigation from real membership; this does not grant data access."""
    from app.db.models.shipping_company import ShippingCompany, CompanyUserMembership
    response.headers["Cache-Control"] = "no-store"
    destinations = {
        "vendor": ("Services", "/select-port-vessel"),
        "crew": ("Crew", "/select-port-vessel"),
        "agent": ("Shipping agent", "/agent-dashboard"),
        "aggregator": ("Cab aggregator", "/aggregator-dashboard"),
        "superadmin": ("Super Admin", "/superadmin"),
        "shipping_company": ("Shipping company", "/shipping-company"),
    }
    spaces = []
    role = (current_user.role or "crew").lower()
    if role in destinations and role != "shipping_company":
        label, path = destinations[role]
        spaces.append({"id": role, "label": label, "path": path})
    member = (db.query(CompanyUserMembership, ShippingCompany)
              .join(ShippingCompany, ShippingCompany.id == CompanyUserMembership.company_id)
              .filter(CompanyUserMembership.user_id == current_user.id,
                      CompanyUserMembership.enabled.is_(True), ShippingCompany.status == "VERIFIED")
              .first())
    if member:
        membership, company = member
        spaces.append({"id": "company", "label": company.legal_name,
                       "path": "/shipping-company", "membership_role": membership.role})
    elif role == "shipping_company":
        spaces.append({"id": "company", "label": "Shipping company registration", "path": "/shipping-company"})
    from app.db.models.welfare_organization import WelfareMembership, WelfareOrganization, WelfareScope
    now = datetime.now(timezone.utc)
    welfare = (db.query(WelfareMembership, WelfareOrganization)
               .join(WelfareOrganization, WelfareOrganization.id == WelfareMembership.organization_id)
               .join(WelfareScope, WelfareScope.organization_id == WelfareOrganization.id)
               .filter(WelfareMembership.user_id == current_user.id, WelfareMembership.enabled.is_(True),
                       WelfareOrganization.status == "ACTIVE", WelfareScope.effective_from <= now,
                       (WelfareScope.effective_until.is_(None) | (WelfareScope.effective_until > now)))
               .order_by(WelfareOrganization.id).all())
    for membership, organization in welfare:
        spaces.append({"id": f"welfare:{organization.id}", "label": organization.legal_name,
                       "path": f"/welfare-organization/{organization.id}", "membership_role": membership.role})
    return {"identity": {"name": current_user.name, "email": current_user.email, "base_role": role},
            "workspaces": spaces}


# ----------------------------
# Schemas
# ----------------------------
class SignupIn(BaseModel):
    name: Optional[str] = Field(default=None, max_length=120)
    email: EmailStr
    password: NewPassword
    otp: str = Field(min_length=6, max_length=6)  # emailed by /registration/send-otp
    # G03/D04: no public Agent issuer. Agents are provisioned (approved) by a Super Admin.
    role: str = Field(pattern="^(shipping_company|vendor)$")


class LoginIn(BaseModel):
    email: EmailStr
    password: str


class UnifiedLoginIn(LoginIn):
    email: str = Field(max_length=255)  # or a driver's HPID-D- number


# Unified auth response for both signup & login
class AuthOut(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    role: str
    must_change_password: Optional[bool] = False
    # F05-09: crew signup only; PENDING/FAILED means linkage awaits a retry.
    linkage_status: Optional[str] = None

class RefreshIn(BaseModel):
    refresh_token: str


class LogoutIn(BaseModel):
    refresh_token: Optional[str] = None


# ----------------------------
# Auth routes
# ----------------------------
@router.post("/signup", response_model=AuthOut, status_code=status.HTTP_201_CREATED)
def signup(body: SignupIn, db: Session = Depends(get_db)):
    from app.api.v1.registration import _check_otp_locked
    from app.db.models.email_verification import EmailVerification

    email = body.email.lower().strip()

    # Same proof as crew sign-up: nobody opens an account on someone else's email.
    if not _check_otp_locked(db, email, body.otp):
        raise HTTPException(status_code=400, detail="Invalid or expired verification code")

    # enforce uniqueness
    if db.query(User).filter(User.email == email).first():
        raise HTTPException(status_code=409, detail="Email already registered")

    db.query(EmailVerification).filter(EmailVerification.email == email).delete()
    user = User(
        name=(body.name or "").strip() or None,
        email=email,
        hashed_password=get_password_hash(body.password),
        role=body.role,
    )
    db.add(user)
    db.flush()
    token, refresh_token = create_session(db, user, "user")
    db.commit()
    return AuthOut(access_token=token, refresh_token=refresh_token, role=user.role)



def record_login(db: Session, *, role: str, email: str,
                 user_id=None, driver_id=None) -> None:
    """Log one successful login.

    Deliberately swallows its own errors: an analytics row must never be the
    reason someone cannot sign in. A failure here is logged and the login
    proceeds.
    """
    from app.db.models.login_event import LoginEvent

    try:
        db.add(LoginEvent(user_id=user_id, driver_id=driver_id,
                          role=role, email=email))
        db.commit()
    except Exception:
        db.rollback()
        logging.getLogger("app.auth").exception("could not record login event")


def _check_credential(db: Session, row, password: str, hashed: str) -> bool:
    """Enforce persisted account limits while returning one public failure shape."""
    from app.services import attempt_limits

    if row is None:
        return verify_password(password, None)

    now = datetime.now(timezone.utc)
    try:
        attempt_limits.assert_attempt_allowed(row, now=now, fields=attempt_limits.AUTH)
    except HTTPException as exc:
        if exc.status_code != 429:
            raise
        return verify_password(password, None)

    if verify_password(password, hashed):
        attempt_limits.record_success(row, fields=attempt_limits.AUTH)
        return True

    attempt_limits.record_failure(row, now=now, fields=attempt_limits.AUTH)
    db.commit()
    return False


@router.post("/login", response_model=AuthOut)
def login(body: LoginIn, db: Session = Depends(get_db)):
    email = body.email.lower().strip()
    user = db.query(User).filter(User.email == email).with_for_update().first()
    if not _check_credential(db, user, body.password, user.hashed_password if user else ""):
        raise HTTPException(status_code=401, detail="Invalid credentials")
    require_active_account(db, user)

    token, refresh_token = create_session(db, user, "user")
    db.commit()
    record_login(db, role=user.role, email=user.email, user_id=user.id)
    return AuthOut(
        access_token=token,
        refresh_token=refresh_token,
        role=user.role,
        must_change_password=user.must_change_password
    )

@router.post("/login-unified")
def login_unified(body: UnifiedLoginIn, db: Session = Depends(get_db)):
    """The one sign-in for every role: checks the users table, then drivers."""
    from app.db.models.driver import RETIRED, Driver

    email = body.email.lower().strip()

    # First, check the users table (crew, agent, aggregator, superadmin)
    user = db.query(User).filter(User.email == email).with_for_update().first()
    driver = (db.query(Driver).filter(or_(func.lower(Driver.email) == email, func.lower(Driver.hpid) == email))
              .order_by(case((Driver.status == RETIRED, 1), else_=0), Driver.id.desc()).with_for_update().first())
    # An email can belong to both a user and a driver. The driver's own correct
    # password must not count as a failed attempt against the user account.
    signs_in_as_driver = bool(user and driver and not verify_password(body.password, user.hashed_password)
                              and verify_password(body.password, driver.hashed_password))
    if not signs_in_as_driver and _check_credential(db, user, body.password, user.hashed_password if user else ""):
        require_active_account(db, user)
        token, refresh_token = create_session(db, user, "user")
        db.commit()
        record_login(db, role=user.role, email=user.email, user_id=user.id)
        return {
            "access_token": token,
            "refresh_token": refresh_token,
            "token_type": "bearer",
            "role": user.role,
            "must_change_password": user.must_change_password,
        }

    if _check_credential(db, driver, body.password, driver.hashed_password if driver else ""):
        if driver.status == RETIRED:
            raise HTTPException(status_code=403, detail="Driver account retired")
        token, refresh_token = create_session(db, driver, "driver")
        db.commit()
        record_login(db, role="driver", email=driver.email or driver.hpid, driver_id=driver.id)
        return {
            "access_token": token,
            "refresh_token": refresh_token,
            "token_type": "bearer",
            "role": "driver",
            "must_change_password": driver.is_temp_password == 1,
            "name": driver.name,
            "aggregator_name": driver.aggregator.company_name if driver.aggregator else None,
        }

    raise HTTPException(status_code=401, detail="Invalid credentials")


@router.post("/refresh", response_model=AuthOut)
def refresh_token(body: RefreshIn, db: Session = Depends(get_db)):
    result = rotate_session(db, body.refresh_token, "user")
    if not result:
        raise HTTPException(status_code=401, detail="Invalid refresh token")
    user, (access_token, refresh_token) = result
    db.commit()
    return AuthOut(access_token=access_token, refresh_token=refresh_token, role=user.role)


@router.post("/logout", status_code=204)
def logout(body: LogoutIn, db: Session = Depends(get_db), authorization: Optional[str] = Header(None)):
    resolved = resolve_session(db, body.refresh_token, "user", "refresh", lock=True, require_active=False, allow_rotated_refresh=True) if body.refresh_token else None
    if not resolved and authorization and authorization.lower().startswith("bearer "):
        resolved = resolve_session(db, authorization.split(" ", 1)[1].strip(), "user", lock=True, require_active=False)
    if resolved:
        revoke_session(resolved[1])
        db.commit()
    return Response(status_code=204)

class ChangePasswordIn(BaseModel):
    old_password: str
    new_password: NewPassword

@router.post("/change-password")
def change_password(
    body: ChangePasswordIn,
    current_user: User = Depends(get_provisional_user),
    db: Session = Depends(get_db),
    authorization: Optional[str] = Header(None),
):
    current_user = db.query(User).filter(User.id == current_user.id).populate_existing().with_for_update().first()
    if current_user is None:
        raise HTTPException(status_code=401, detail="Invalid session")
    if not verify_password(body.old_password, current_user.hashed_password):
        raise HTTPException(status_code=400, detail="Incorrect old password")
    if body.new_password == body.old_password:
        raise HTTPException(status_code=400, detail="Choose a password different from the old one")

    current_user.hashed_password = get_password_hash(body.new_password)
    current_user.must_change_password = False
    revoke_other_sessions(db, current_user.id, "user", authorization)
    db.commit()
    return {"message": "Password updated successfully"}


# ---------- forgot password (email a 6-digit reset code) ----------

import secrets

from app.db.models.password_reset import PasswordReset
from app.services.email import mail_ready, send_password_reset_code

RESET_CODE_TTL_MINUTES = 15
RESET_CODE_COOLDOWN = timedelta(minutes=1)
RESET_CODES_PER_DAY = 10  # each code has its own guess budget, so codes are limited too


class ForgotPasswordIn(BaseModel):
    email: EmailStr


class ResetPasswordIn(BaseModel):
    email: EmailStr
    code: str
    new_password: NewPassword


def _send_reset_code(user_id, to, name, code):
    if not send_password_reset_code(to=to, name=name, code=code):
        logging.getLogger("app.auth").error("password reset email was not accepted for user %s", user_id)


@router.post("/forgot-password")
def forgot_password(body: ForgotPasswordIn, tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """Email a short-lived reset code. The answer never depends on whether the
    email is registered, so the endpoint can't be used to probe accounts."""
    from app.db.models.driver import RETIRED, Driver

    email = body.email.strip().lower()
    # Drivers get a setup code from their provider, which needs no email from us now.
    db.query(Driver).filter(func.lower(Driver.email) == email, Driver.status.is_distinct_from(RETIRED)).update(
        {Driver.is_reset_requested: 1}, synchronize_session=False)
    db.commit()
    # Checked for every request, before the lookup, so a broken mail server is
    # reported to everyone instead of silently dropping the code.
    if not mail_ready():
        raise HTTPException(503, "Reset emails can't be sent right now. Please try again later or contact HeyPorts support.")
    # Hashed and sent the same way whether or not the email is known, so timing says nothing.
    code = f"{secrets.randbelow(1_000_000):06d}"
    token = get_password_hash(code)
    user = db.query(User).filter(User.email == email).with_for_update().first()
    if user:
        # Only the newest code is ever checked; the last day's rows stay to be counted.
        now = datetime.utcnow()
        issued_after = lambda age: PasswordReset.expires_at > now - age + timedelta(minutes=RESET_CODE_TTL_MINUTES)
        codes = db.query(PasswordReset).filter(PasswordReset.user_id == user.id)
        codes.filter(~issued_after(timedelta(days=1))).delete(synchronize_session=False)
        # Same answer when refused: a different one would confirm the account exists.
        if not codes.filter(issued_after(RESET_CODE_COOLDOWN)).first() and codes.count() < RESET_CODES_PER_DAY:
            db.add(PasswordReset(user_id=user.id, token=token,
                                 expires_at=now + timedelta(minutes=RESET_CODE_TTL_MINUTES)))
            tasks.add_task(_send_reset_code, user.id, user.email, user.name, code)
        db.commit()
    return {"message": "If that email is registered, a reset code has been sent."}


def check_reset_challenge(db: Session, reset: PasswordReset, code: str) -> bool:
    """The locked challenge carries its own issued guess budget."""
    if reset.failed_attempts >= reset.max_attempts:
        return False
    if verify_password(code, reset.token):
        return True
    reset.failed_attempts += 1
    db.commit()
    return False


@router.post("/reset-password")
def reset_password(body: ResetPasswordIn, db: Session = Depends(get_db)):
    generic_error = HTTPException(status_code=400, detail="Invalid or expired reset code")
    user = db.query(User).filter(User.email == body.email.strip().lower()).with_for_update().first()
    if not user:
        raise generic_error
    reset = (
        db.query(PasswordReset)
        .filter(PasswordReset.user_id == user.id)
        .order_by(PasswordReset.id.desc())
        .with_for_update()
        .first()
    )
    if not reset or reset.expires_at <= datetime.utcnow():
        raise generic_error
    if not check_reset_challenge(db, reset, body.code):
        raise generic_error

    user.hashed_password = get_password_hash(body.new_password)
    user.must_change_password = False
    record_success(user, fields=AUTH)  # the lockout guarded the old password
    revoke_all_sessions(db, user.id, "user")
    db.query(PasswordReset).filter(PasswordReset.user_id == user.id).delete()
    db.commit()
    return {"message": "Password reset successfully. You can now log in."}
