from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, Numeric, String, UniqueConstraint, func

from app.db.base import Base


class PortCabService(Base):
    """A port's switch for one crew ride service. No row means the service's default."""

    __tablename__ = "port_cab_services"

    port_id = Column(Integer, ForeignKey("ports.id", ondelete="CASCADE"), primary_key=True)
    code = Column(String(32), primary_key=True)
    enabled = Column(Boolean, nullable=False)


class TripExpense(Base):
    """A toll or parking charge the driver recorded during a Book a Cab trip.

    Rows are never edited or deleted: Super Admin sets `approved_amount` beside
    the recorded one, and the final fare uses the approved figure when present.
    """

    __tablename__ = "trip_expenses"
    __table_args__ = (UniqueConstraint("booking_id", "client_key", name="uq_trip_expense_client_key"),)

    id = Column(Integer, primary_key=True)
    booking_id = Column(Integer, ForeignKey("cab_bookings.id", ondelete="CASCADE"), nullable=False, index=True)
    kind = Column(String(16), nullable=False)
    amount = Column(Numeric(10, 2), nullable=False)
    remarks = Column(String(200), nullable=True)
    receipt_ref = Column(String, nullable=True)
    client_key = Column(String(64), nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    approved_amount = Column(Numeric(10, 2), nullable=True)
    review_note = Column(String(300), nullable=True)
    reviewed_at = Column(DateTime(timezone=True), nullable=True)
    reviewed_by_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
