"""Revocable session primitives. Callers commit changes in their own transaction."""
import hashlib
import hmac
import secrets
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from jose import JWTError, jwt

from app.core.config import settings
from app.db.models.auth_session import AuthSession
from app.db.models.driver import Driver
from app.db.models.user import User
from app.services.auth import require_active_account


def _utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _hash(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _tokens(session, subject, now):
    # F05-01/F09-01: the signed claims name the principal kind and immutable id, not just an email.
    kind = "driver" if session.driver_id is not None else "user"
    claims = {"sub": subject or "", "sid": session.id, "pk": kind, "pid": session.driver_id if kind == "driver" else session.user_id}
    access = jwt.encode({**claims, "type": "access", "exp": min(_utc(session.expires_at), now + timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES))}, settings.SECRET_KEY, algorithm=settings.ALGORITHM)
    refresh = jwt.encode({**claims, "type": "refresh", "exp": _utc(session.expires_at), "jti": secrets.token_urlsafe(32)}, settings.SECRET_KEY, algorithm=settings.ALGORITHM)
    session.refresh_hash = _hash(refresh)
    return access, refresh


def create_session(db, principal, kind):
    expected = {"user": User, "driver": Driver}.get(kind)
    if expected is None or not isinstance(principal, expected) or principal.id is None:
        raise ValueError("A persisted user or driver is required")
    now = datetime.now(timezone.utc)
    session = AuthSession(
        id=str(uuid.uuid4()), user_id=principal.id if kind == "user" else None,
        driver_id=principal.id if kind == "driver" else None,
        created_at=now, expires_at=now + timedelta(minutes=settings.REFRESH_TOKEN_EXPIRE_MINUTES),
        refresh_hash="",
    )
    access, refresh = _tokens(session, principal.email, now)
    db.add(session)
    db.flush()
    return access, refresh


def resolve_session(db, token, kind, token_type="access", *, lock=False, require_active=True, allow_rotated_refresh=False):
    if kind not in ("user", "driver") or token_type not in ("access", "refresh"):
        return None
    try:
        claims = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM], options={"require_exp": True})
    except (JWTError, TypeError):
        return None
    if claims.get("type") != token_type or not isinstance(claims.get("sid"), str):
        return None
    query = db.query(AuthSession).filter(AuthSession.id == claims["sid"])
    if lock:
        query = query.with_for_update()
    session = query.populate_existing().first()
    if not session or session.revoked_at is not None or _utc(session.expires_at) <= datetime.now(timezone.utc):
        return None
    if token_type == "refresh" and not allow_rotated_refresh and not hmac.compare_digest(session.refresh_hash, _hash(token)):
        return None
    principal_id = session.user_id if kind == "user" else session.driver_id
    if principal_id is None:
        return None
    # Owner decision: tokens minted before the typed claims existed are refused,
    # so every pre-release session signs in once more. No session row is written.
    if claims.get("pk") != kind or claims.get("pid") != principal_id:
        return None
    model = User if kind == "user" else Driver
    principal = db.query(model).filter(model.id == principal_id).populate_existing().first()
    if principal is None or (principal.email or "") != claims.get("sub"):
        return None
    if kind == "user" and require_active:
        require_active_account(db, principal)
        # A password somebody else chose only opens the change-password route.
        if token_type == "access" and principal.must_change_password:
            raise HTTPException(status_code=403, detail="Choose your own password first")
    return principal, session


def rotate_session(db, token, kind):
    resolved = resolve_session(db, token, kind, "refresh", lock=True)
    if not resolved:
        return None
    principal, session = resolved
    return principal, _tokens(session, principal.email, datetime.now(timezone.utc))


def revoke_session(session):
    if session.revoked_at is None:
        session.revoked_at = datetime.now(timezone.utc)


def revoke_all_sessions(db, principal_id, kind, *, except_session_id=None):
    if kind not in ("user", "driver"):
        raise ValueError("A user or driver is required")
    column = AuthSession.user_id if kind == "user" else AuthSession.driver_id
    query = db.query(AuthSession).filter(column == principal_id, AuthSession.revoked_at.is_(None))
    if except_session_id is not None:
        query = query.filter(AuthSession.id != except_session_id)
    return query.update(
        {AuthSession.revoked_at: datetime.now(timezone.utc)}, synchronize_session=False,
    )


def revoke_other_sessions(db, principal_id, kind, authorization):
    # resolve_session refreshes the principal, so persist pending credentials first.
    db.flush()
    token = (authorization or "").partition(" ")[2].strip()
    resolved = resolve_session(db, token, kind, lock=True)
    if not resolved or resolved[0].id != principal_id:
        raise HTTPException(status_code=401, detail="Invalid session")
    revoke_all_sessions(db, principal_id, kind, except_session_id=resolved[1].id)
