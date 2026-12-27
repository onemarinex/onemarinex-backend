"""Separately gated, crew-confirmed institutional welfare visits."""
from datetime import timedelta, timezone

from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, func, text

from app.db.base import Base

# Owner rule (27 Dec 2026): a visit nobody checked out of is closed after this long and counts as this long.
MAX_VISIT = timedelta(hours=12)


class WelfareFacilityQr(Base):
    __tablename__ = "welfare_facility_qr"
    id = Column(Integer, primary_key=True)
    facility_id = Column(Integer, ForeignKey("welfare_facilities.id"), nullable=False, index=True)
    token_hash = Column(String(64), nullable=False, unique=True)
    created_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    revoked_at = Column(DateTime(timezone=True), nullable=True)
    __table_args__ = (Index("uq_welfare_qr_active_facility", "facility_id", unique=True,
                            postgresql_where=text("revoked_at IS NULL"), sqlite_where=text("revoked_at IS NULL")),)


class WelfareVisit(Base):
    __tablename__ = "welfare_facility_visits"
    id = Column(Integer, primary_key=True)
    facility_id = Column(Integer, ForeignKey("welfare_facilities.id"), nullable=False, index=True)
    crew_profile_id = Column(Integer, ForeignKey("crew_profiles.id"), nullable=False, index=True)
    vessel_call_id = Column(Integer, ForeignKey("vessel_calls.id"), nullable=True, index=True)
    assignment_id = Column(Integer, ForeignKey("crew_assignments.id"), nullable=True)
    checkin_request_key = Column(String(36), nullable=False)
    checkin_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    checkout_at = Column(DateTime(timezone=True), nullable=True)
    status = Column(String(16), nullable=False, server_default="OPEN")
    __table_args__ = (
        UniqueConstraint("crew_profile_id", "checkin_request_key", name="uq_welfare_visit_checkin_request"),
        Index("uq_welfare_visit_open_crew", "crew_profile_id", unique=True,
              postgresql_where=text("status = 'OPEN'"), sqlite_where=text("status = 'OPEN'")),
        CheckConstraint("status IN ('OPEN', 'COMPLETED')", name="ck_welfare_visit_status"),
        CheckConstraint("(status = 'OPEN' AND checkout_at IS NULL) OR (status = 'COMPLETED' AND checkout_at IS NOT NULL AND checkout_at >= checkin_at)", name="ck_welfare_visit_interval"),
    )

    @property
    def auto_closed(self):
        """Nobody checked out in time, so the visit ended at the limit."""
        return self.checkout_at is not None and self.checkout_at - self.checkin_at >= MAX_VISIT

    def stay_minutes(self, now):
        """How long the visit lasted, never more than the limit, or None while the person is still checked in."""
        start = self.checkin_at if self.checkin_at.tzinfo else self.checkin_at.replace(tzinfo=timezone.utc)
        end = self.checkout_at or now
        stay = min((end if end.tzinfo else end.replace(tzinfo=timezone.utc)) - start, MAX_VISIT)
        return None if self.checkout_at is None and stay < MAX_VISIT else stay.total_seconds() / 60


class WelfareVisitReview(Base):
    __tablename__ = "welfare_facility_visit_reviews"
    id = Column(Integer, primary_key=True)
    visit_id = Column(Integer, ForeignKey("welfare_facility_visits.id"), nullable=False, unique=True)
    rating = Column(Integer, nullable=False)
    comment = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
    __table_args__ = (CheckConstraint("rating BETWEEN 1 AND 5", name="ck_welfare_visit_review_rating"),)


class WelfareVisitThrottle(Base):
    __tablename__ = "welfare_facility_visit_throttle"
    crew_profile_id = Column(Integer, ForeignKey("crew_profiles.id"), primary_key=True)
    window_start = Column(DateTime(timezone=True), nullable=False)
    attempts = Column(Integer, nullable=False, server_default="0")
