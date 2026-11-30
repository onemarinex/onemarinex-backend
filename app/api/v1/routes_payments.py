"""Retained crew checkout API. PD-10 defers live and mock financial writes."""
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.v1.routes_auth import get_current_user
from app.db.models.cab_booking import CabBooking
from app.db.models.crew_profile import CrewProfile
from app.db.models.payment import Payment
from app.db.models.user import User
from app.db.session import get_db
from app.services import payments

def _checkout_unavailable():
    raise HTTPException(status_code=503, detail="Payments are unavailable")


router = APIRouter(dependencies=[Depends(_checkout_unavailable)])


class CreateOrderIn(BaseModel):
    amount: Optional[float] = None      # ignored: the server charges the stored fare
    purpose: str = "bill"               # bill | cab | package; only cab is payable
    reference: Optional[str] = None     # CabBooking.booking_id


class CreateOrderOut(BaseModel):
    payment_id: int
    order_id: str
    amount_paise: int
    currency: str
    key_id: str                         # "" → frontend uses mock success path
    mock: bool


class VerifyIn(BaseModel):
    payment_id: int                     # our Payment.id
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: Optional[str] = None


class VerifyOut(BaseModel):
    status: str
    payment_id: int


def _crew(db: Session, user: User) -> CrewProfile:
    if user.role != "crew":
        raise HTTPException(status_code=403, detail="Only crew can make payments")
    profile = db.query(CrewProfile).filter(CrewProfile.user_id == user.id).first()
    if not profile:
        raise HTTPException(status_code=404, detail="Crew profile not found")
    return profile


@router.post("/order", response_model=CreateOrderOut)
def create_order(body: CreateOrderIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    profile = _crew(db, user)
    # bill/package have no stored payable amount, so they stay closed.
    if body.purpose != "cab":
        raise HTTPException(status_code=400, detail="Unsupported payment purpose")
    booking = body.reference and (
        db.query(CabBooking)
        .filter(CabBooking.booking_id == body.reference, CabBooking.crew_id == profile.id)
        .first()
    )
    if not booking:
        raise HTTPException(status_code=404, detail="Cab booking not found")
    amount = float(booking.estimated_price or 0)
    if amount <= 0:
        raise HTTPException(status_code=409, detail="Cab booking has no payable fare")

    receipt = f"hp_{profile.id}_{int(datetime.utcnow().timestamp())}"
    order = payments.create_order(amount, receipt, notes={"purpose": "cab", "crew_id": profile.id, "booking_id": booking.booking_id})

    row = Payment(
        crew_id=profile.id,
        purpose="cab",
        reference=booking.booking_id,
        amount=amount,
        currency=order["currency"],
        razorpay_order_id=order["order_id"],
        status="created",
        is_mock=1 if order["mock"] else 0,
    )
    db.add(row)
    db.commit()
    db.refresh(row)

    return CreateOrderOut(
        payment_id=row.id,
        order_id=order["order_id"],
        amount_paise=order["amount_paise"],
        currency=order["currency"],
        key_id=order["key_id"],
        mock=order["mock"],
    )


@router.post("/verify", response_model=VerifyOut)
def verify(body: VerifyIn, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    profile = _crew(db, user)
    row = (
        db.query(Payment)
        .filter(Payment.id == body.payment_id, Payment.crew_id == profile.id)
        .with_for_update()
        .first()
    )
    if not row:
        raise HTTPException(status_code=404, detail="Payment not found")

    if row.is_mock or not row.razorpay_order_id or row.razorpay_order_id != body.razorpay_order_id:
        raise HTTPException(status_code=400, detail="Payment verification failed")
    if not payments.verify_payment_signature(row.razorpay_order_id, body.razorpay_payment_id, body.razorpay_signature or ""):
        raise HTTPException(status_code=400, detail="Payment verification failed")
    if row.status == "paid" and row.razorpay_payment_id == body.razorpay_payment_id:
        return VerifyOut(status=row.status, payment_id=row.id)
    if row.status != "created":
        raise HTTPException(status_code=409, detail="Payment is no longer pending")

    row.razorpay_payment_id = body.razorpay_payment_id
    row.status = "paid"
    row.paid_at = datetime.utcnow()
    db.commit()
    return VerifyOut(status=row.status, payment_id=row.id)
