from sqlalchemy import CheckConstraint, Column, Integer, String, DateTime, ForeignKey, UniqueConstraint
from sqlalchemy.sql import func

from app.db.base import Base


class ShorePassReminder(Base):
    """One logical return/critical-return reminder per shore pass and stage.

    The unique pair deduplicates the *logical* reminder across app instances;
    `status` records what actually happened to the delivery, so a send that
    definitely did not go out can be retried and an uncertain one is never
    reported as delivered (F11-05)."""
    __tablename__ = "shore_pass_reminders"

    id = Column(Integer, primary_key=True, index=True)
    shore_pass_id = Column(Integer, ForeignKey("shore_passes.id", ondelete="CASCADE"), nullable=False, index=True)
    reminder_type = Column(String(32), nullable=False)  # "return_2h" | "critical_30m"
    # When the logical record was created. Not a delivery time, despite the name.
    sent_at = Column(DateTime(timezone=True), server_default=func.now())
    # PENDING | SENDING | ACCEPTED | NOT_SENT | UNKNOWN. The server default is
    # UNKNOWN because rows written before this column existed recorded only an
    # attempt, never its outcome; the scheduler always sets it explicitly.
    status = Column(String(16), nullable=False, server_default="UNKNOWN")
    attempt_count = Column(Integer, nullable=False, server_default="0")
    attempt_id = Column(String(36), nullable=True)
    outcome_code = Column(String(64), nullable=True)
    provider_reference = Column(String(255), nullable=True)
    claimed_at = Column(DateTime(timezone=True), nullable=True)
    finished_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("shore_pass_id", "reminder_type", name="uq_shore_pass_reminder"),
        CheckConstraint("status IN ('PENDING','SENDING','ACCEPTED','NOT_SENT','UNKNOWN')",
                        name="ck_shore_pass_reminder_status"),
    )
