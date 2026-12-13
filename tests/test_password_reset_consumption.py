from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.db.base  # noqa: F401
from app.api.v1.routes_auth import ResetPasswordIn, reset_password
from app.db.models.password_reset import PasswordReset
from app.db.models.auth_session import AuthSession
from app.db.models.driver import Driver
from app.db.models.user import User


@pytest.mark.parametrize("case", ["valid", "wrong", "expired", "at_expiry"])
def test_reset_consumes_only_a_valid_challenge(case):
    engine = create_engine("sqlite:///:memory:")
    User.__table__.create(engine)
    Driver.__table__.create(engine)
    AuthSession.__table__.create(engine)
    PasswordReset.__table__.create(engine)
    with Session(engine) as db:
        user = User(email="crew@example.com", hashed_password="old", role="crew")
        db.add(user)
        db.flush()
        now = datetime(2026, 12, 9, 12)
        db.add(PasswordReset(user_id=user.id, token="123456", expires_at=(
            now + timedelta(minutes=-1 if case == "expired" else 0 if case == "at_expiry" else 15)
        )))
        db.commit()
        body = ResetPasswordIn(email=user.email, code="000000" if case == "wrong" else "123456",
                               new_password="new-password")
        class Clock(datetime):
            @classmethod
            def utcnow(cls):
                return now
        with patch("app.api.v1.routes_auth.verify_password", side_effect=lambda value, stored: value == stored), \
             patch("app.api.v1.routes_auth.get_password_hash", return_value="new-hash"), \
             patch("app.api.v1.routes_auth.datetime", Clock):
            if case == "valid":
                reset_password(body, db=db)
                assert user.hashed_password == "new-hash"
                assert db.query(PasswordReset).count() == 0
                with pytest.raises(HTTPException):
                    reset_password(body, db=db)
            else:
                with pytest.raises(HTTPException):
                    reset_password(body, db=db)
                assert user.hashed_password == "old"
                assert db.query(PasswordReset).count() == 1
    engine.dispose()
