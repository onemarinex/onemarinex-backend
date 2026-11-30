from app.services.collection_pages import page_all
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field
from typing import List, Optional
from datetime import datetime

from app.db.session import get_db
from app.db.models.venue_review import VenueReview
from app.db.models.user import User
from app.api.v1.deps import get_current_user

router = APIRouter()


# ── Schemas ──────────────────────────────────────────────────────────────────

class ReviewCreate(BaseModel):
    venue_type: str = Field(..., pattern="^(hotel|restaurant|sightseeing|pub)$")
    venue_id: int
    rating: float = Field(..., ge=1, le=5)
    review_text: Optional[str] = None


class ReviewOut(BaseModel):
    id: int
    venue_type: str
    venue_id: int
    rating: float
    review_text: Optional[str]
    reviewer_name: Optional[str]
    created_at: datetime

    class Config:
        from_attributes = True


# ── Endpoints ─────────────────────────────────────────────────────────────────

@router.post("/", status_code=410)
def submit_review(
    payload: ReviewCreate,
    current_user: User = Depends(get_current_user),
):
    """PD-04 / F06-03: new standalone QR/manual venue reviews are disabled.
    Facilities are rated from a completed ride (owner-only booking review);
    historical venue_reviews rows are kept untouched."""
    raise HTTPException(
        status_code=410,
        detail="Venue reviews are no longer accepted here. Rate the facilities you visited from Ride History after a completed trip.",
    )


@router.get("/", response_model=List[ReviewOut])
def get_reviews(
    venue_type: str = Query(..., pattern="^(hotel|restaurant|sightseeing|pub)$"),
    venue_id: int = Query(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Historical venue reviews: Super Admin only (PD-04 — public, crew,
    aggregator and facility browsing is not a feature)."""
    if current_user.role != "superadmin":
        raise HTTPException(status_code=403, detail="Venue reviews are not publicly available")
    reviews = page_all(
        db.query(VenueReview)
        .filter(
            VenueReview.venue_type == venue_type,
            VenueReview.venue_id == venue_id,
        )
        .order_by(VenueReview.created_at.desc()),
        collection="routes_reviews.get_reviews.0",
        label="Reviews",
    )

    results = []
    for r in reviews:
        user = db.query(User).filter(User.id == r.user_id).first()
        results.append(
            ReviewOut(
                id=r.id,
                venue_type=r.venue_type,
                venue_id=r.venue_id,
                rating=r.rating,
                review_text=r.review_text,
                # F06-03: never fall back to the reviewer's email.
                reviewer_name=(user.name if user else None) or "Crew Member",
                created_at=r.created_at,
            )
        )
    return results
