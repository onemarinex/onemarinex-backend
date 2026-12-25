from datetime import datetime, timedelta
from typing import Optional
from jose import jwt, JWTError
from passlib.context import CryptContext
from app.core.config import settings
from fastapi import HTTPException
from pydantic import AfterValidator
from pydantic_core import PydanticCustomError
from typing_extensions import Annotated

ALGORITHM = "HS256"


pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")


def check_new_password(password: str) -> str:
    """The one rule for every password a person chooses or is given."""
    if len(password) < 8:
        raise PydanticCustomError("password_length", "Use a password of at least 8 characters")
    if len(password.encode("utf-8")) > 72:  # bcrypt ignores everything after this
        raise PydanticCustomError("password_length", "Use a shorter password (at most 72 characters)")
    return password


NewPassword = Annotated[str, AfterValidator(check_new_password)]


def require_active_account(db, user):
    role = (user.role or "").lower()
    if role == "aggregator":
        from app.db.models.aggregator_profile import AggregatorProfile

        status = db.query(AggregatorProfile.status).filter(AggregatorProfile.user_id == user.id).scalar()
        if isinstance(status, str) and status.strip().lower() in ("suspended", "inactive"):
            raise HTTPException(status_code=403, detail="Provider account is not active")
        return
    if role != "agent":
        return
    from app.db.models.agent_profile import AgentProfile

    status = db.query(AgentProfile.status).filter(AgentProfile.user_id == user.id).scalar()
    if not isinstance(status, str) or status.strip().lower() != "active":
        raise HTTPException(status_code=403, detail="Agent account is not active")

def verify_password(plain: str, hashed: Optional[str]) -> bool:
    # With no hash passlib spends the same time and says no, so timing does not reveal unknown emails.
    return pwd_context.verify(plain, hashed)

def get_password_hash(password: str) -> str:
    return pwd_context.hash(password)

def create_access_token(subject: str, expires_delta: Optional[timedelta] = None) -> str:
    to_encode = {"sub": subject, "type": "access"}
    expire = datetime.utcnow() + (expires_delta or timedelta(weeks=2))
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, settings.SECRET_KEY, algorithm=settings.ALGORITHM)

def create_refresh_token(subject: str, expires_delta: Optional[timedelta] = None) -> str:
    to_encode = {"sub": subject, "type": "refresh"}
    expire = datetime.utcnow() + (expires_delta or timedelta(days=30))
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, settings.SECRET_KEY, algorithm=settings.ALGORITHM)

def verify_token(token: str) -> Optional[str]:
    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM], options={"require_exp": True})
        if payload.get("type") != "access":
            return None
        return payload.get("sub")
    except JWTError:
        return None


def decode_subject(token: str) -> Optional[str]:
    return verify_token(token)

def verify_refresh_token(token: str) -> Optional[str]:
    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM], options={"require_exp": True})
        if payload.get("type") != "refresh":
            return None
        return payload.get("sub")
    except JWTError:
        return None
