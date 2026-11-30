from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint

from app.db.base import Base


class SosDelivery(Base):
    __tablename__ = "sos_deliveries"
    __table_args__ = (
        UniqueConstraint("sos_id", "channel", "recipient_key", name="uq_sos_delivery_recipient"),
        CheckConstraint("channel IN ('EMAIL', 'WHATSAPP')", name="ck_sos_delivery_channel"),
        CheckConstraint("status IN ('PENDING', 'SENDING', 'ACCEPTED', 'NOT_SENT', 'UNKNOWN')", name="ck_sos_delivery_status"),
        CheckConstraint("attempt_count >= 0", name="ck_sos_delivery_attempt_count"),
        Index("ix_sos_deliveries_status_id", "status", "id"),
    )

    id = Column(Integer, primary_key=True)
    sos_id = Column(Integer, ForeignKey("crew_sos_requests.id", ondelete="CASCADE"), nullable=False)
    channel = Column(String(16), nullable=False)
    recipient_key = Column(String(100), nullable=False)
    destination = Column(String(255), nullable=False)
    message_kind = Column(String(32), nullable=False)
    status = Column(String(16), nullable=False, default="PENDING", server_default="PENDING")
    attempt_count = Column(Integer, nullable=False, default=0, server_default="0")
    attempt_id = Column(String(36), nullable=True)
    provider_reference = Column(String(255), nullable=True)
    outcome_code = Column(String(64), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False)
    claimed_at = Column(DateTime(timezone=True), nullable=True)
    finished_at = Column(DateTime(timezone=True), nullable=True)
