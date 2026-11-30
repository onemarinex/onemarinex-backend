from datetime import datetime, timedelta, timezone

from jose import jwt

from app.core.config import settings
from app.services.auth import (
    create_access_token,
    create_refresh_token,
    decode_subject,
    verify_refresh_token,
    verify_token,
)


def _token(**claims):
    return jwt.encode(claims, settings.SECRET_KEY, algorithm=settings.ALGORITHM)


def test_access_requires_explicit_type_and_expiry():
    subject = "synthetic@example.test"
    future = datetime.now(timezone.utc) + timedelta(minutes=5)
    for decode in (verify_token, decode_subject):
        assert decode(create_access_token(subject)) == subject
        assert decode(_token(sub=subject, exp=future)) is None
        assert decode(_token(sub=subject, type="access")) is None
        assert decode(_token(sub=subject, type="access", exp=future - timedelta(minutes=10))) is None


def test_refresh_requires_explicit_type_and_expiry():
    subject = "synthetic@example.test"
    assert verify_refresh_token(create_refresh_token(subject)) == subject
    assert verify_refresh_token(_token(sub=subject, type="refresh")) is None
