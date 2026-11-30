from typing import Optional
from sqlalchemy.orm import Session
from app.db.session import get_db
from app.db.models.user import User
from app.db.models.driver import RETIRED
from app.services.auth_sessions import resolve_session


from fastapi import Depends, Header, HTTPException, status
# ... existing imports ...

def get_current_user(authorization: Optional[str] = Header(None), db: Session = Depends(get_db)) -> User:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    token = authorization.split()[1]
    resolved = resolve_session(db, token, "user")
    if not resolved:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
    return resolved[0]

def get_provisional_driver(authorization: Optional[str] = Header(None), db: Session = Depends(get_db)) -> any:
    """Any signed-in driver, including one still on a temporary password.
    Only the enrollment route (choosing an own password) may use this."""
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    token = authorization.split()[1]
    resolved = resolve_session(db, token, "driver")
    if not resolved:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
    if resolved[0].status == RETIRED:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Driver account retired")
    return resolved[0]


def get_current_driver(driver=Depends(get_provisional_driver)) -> any:
    # F09-04: a provisional driver stays out of operational routes until enrollment.
    if driver.is_temp_password == 1:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Account setup required: choose your own password first")
    return driver

def require_roles(allowed_roles: list[str]):
    from typing import List
    def dependency(current_user: User = Depends(get_current_user)):
        if current_user.role not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access denied for role '{current_user.role}'"
            )
        return current_user
    return dependency
