from sqlalchemy import Column, Integer, String, DateTime, ForeignKey, JSON, UniqueConstraint
from sqlalchemy.sql import func

from app.db.base import Base


class BookingNotice(Base):
    """F07-07: one delivery intent per booking event and approved recipient.

    Written in the booking's own transaction, so a lost process after commit
    leaves a PENDING row the worker sends later. Delivery outcome is kept
    separately from the intent.
    """
    __tablename__ = "booking_notices"

    id = Column(Integer, primary_key=True, index=True)
    booking_id = Column(Integer, ForeignKey("cab_bookings.id", ondelete="CASCADE"), nullable=False, index=True)
    event = Column(String(64), nullable=False)
    recipient_kind = Column(String(16), nullable=False)  # crew | provider | vendor
    recipient_id = Column(Integer, nullable=False)
    template = Column(String(64), nullable=False)
    params = Column(JSON, nullable=False)
    status = Column(String(16), nullable=False, default="PENDING", index=True)  # PENDING | SENDING | SENT | FAILED | UNKNOWN (F11-03)
    attempts = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    sent_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("booking_id", "event", "recipient_kind", "recipient_id", name="uq_booking_notice_recipient"),
    )
