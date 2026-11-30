"""PD-04 / F06-03 / M06-03/04/13/16: new standalone venue reviews are refused,
public browsing is gone, historical rows are kept and never expose email.

SQLite in-memory, synthetic data only.
"""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.db.base  # noqa: F401
from app.api.v1.routes_reviews import ReviewCreate, get_reviews, submit_review
from app.db.models.user import User
from app.db.models.venue_review import VenueReview


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    for model in (User, VenueReview):
        model.__table__.create(engine)
    with Session(engine) as session:
        author = User(email="secret-marker@example.com", name=None, hashed_password="x", role="crew")
        session.add(author)
        session.flush()
        session.add(VenueReview(venue_type="restaurant", venue_id=901, user_id=author.id, rating=4))
        session.commit()
        yield session
    engine.dispose()


def test_new_standalone_review_is_refused_and_writes_nothing(db):
    crew = SimpleNamespace(id=1, role="crew")
    with pytest.raises(HTTPException) as exc:
        submit_review(ReviewCreate(venue_type="restaurant", venue_id=901, rating=5), current_user=crew)
    assert exc.value.status_code == 410
    assert db.query(VenueReview).count() == 1


@pytest.mark.parametrize("role", ["crew", "aggregator", "agent"])
def test_non_admin_cannot_browse(db, role):
    with pytest.raises(HTTPException) as exc:
        get_reviews("restaurant", 901, db=db, current_user=SimpleNamespace(id=2, role=role))
    assert exc.value.status_code == 403


def test_admin_sees_history_without_email(db):
    rows = get_reviews("restaurant", 901, db=db, current_user=SimpleNamespace(id=3, role="superadmin"))
    assert len(rows) == 1
    assert rows[0].reviewer_name == "Crew Member"
    assert "secret-marker" not in rows[0].model_dump_json()
