from sqlalchemy import Column, Integer, String, DateTime, ForeignKey, Float, Text, Index, text
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func

from app.db.base import Base


class CrewSos(Base):
    __tablename__ = "crew_sos_requests"
    __table_args__ = (
        Index("uq_crew_sos_active_owner", "user_id", unique=True,
              postgresql_where=text("user_id IS NOT NULL AND status IN ('ACTIVE', 'ACKNOWLEDGED')"),
              sqlite_where=text("user_id IS NOT NULL AND status IN ('ACTIVE', 'ACKNOWLEDGED')")),
        Index("uq_crew_sos_owner_request", "user_id", "client_request_id", unique=True),
    )

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    crew_profile_id = Column(Integer, ForeignKey("crew_profiles.id", ondelete="SET NULL"), nullable=True)
    cab_booking_id = Column(Integer, ForeignKey("cab_bookings.id", ondelete="SET NULL"), nullable=True, index=True)
    vessel_call_id = Column(
        Integer, ForeignKey("vessel_calls.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    vessel_id = Column(
        Integer, ForeignKey("vessels.id", ondelete="SET NULL"), nullable=True, index=True
    )
    agency_id = Column(
        Integer, ForeignKey("agent_profiles.id", ondelete="SET NULL"), nullable=True, index=True
    )
    crew_assignment_id = Column(
        Integer,
        ForeignKey("crew_assignments.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    port_id = Column(
        Integer, ForeignKey("ports.id", ondelete="SET NULL"), nullable=True, index=True
    )
    context_resolution = Column(String(32), nullable=True)
    trip_id = Column(String(64), nullable=True, index=True)
    client_request_id = Column(String(64), nullable=True)
    crew_email = Column(String(255), nullable=True)
    sos_email = Column(String(255), nullable=True)
    port_name = Column(String(128), nullable=True)
    vessel = Column(String(128), nullable=True)
    lat = Column(Float, nullable=True)
    lng = Column(Float, nullable=True)
    location_captured_at = Column(DateTime(timezone=True), nullable=True)
    location_accuracy_m = Column(Float, nullable=True)
    status = Column(String(32), nullable=False, default="ACTIVE")
    # Nullable with no server default so adding it writes no existing row; NULL reads as version 1.
    _status_version = Column("status_version", Integer, nullable=True, default=1)

    @property
    def status_version(self):
        return self._status_version or 1

    @status_version.setter
    def status_version(self, value):
        self._status_version = value
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    acknowledged_at = Column(DateTime(timezone=True), nullable=True)
    closed_at = Column(DateTime(timezone=True), nullable=True)
    cancelled_at = Column(DateTime(timezone=True), nullable=True)

    user = relationship("User")
    crew_profile = relationship("CrewProfile")
    cab_booking = relationship("CabBooking")
    vessel_call = relationship("VesselCall")
    crew_assignment = relationship("CrewAssignment")
    timeline = relationship(
        "CrewSosTimelineEvent", back_populates="sos", cascade="all, delete-orphan",
        order_by="CrewSosTimelineEvent.event_time",
    )
    notes = relationship(
        "CrewSosNote", back_populates="sos", cascade="all, delete-orphan",
        order_by="CrewSosNote.created_at",
    )


class CrewSosTimelineEvent(Base):
    __tablename__ = "crew_sos_timeline_events"

    id = Column(Integer, primary_key=True, index=True)
    sos_id = Column(Integer, ForeignKey("crew_sos_requests.id", ondelete="CASCADE"), nullable=False, index=True)
    source = Column(String(16), nullable=False, default="system")
    event_type = Column(String(64), nullable=False)
    label = Column(String(255), nullable=False)
    detail = Column(Text, nullable=True)
    actor_name = Column(String(255), nullable=True)
    # Stable audit identity (SOS-27). Null on rows written before these columns
    # existed and on system-only events; actor_name stays a display snapshot.
    # No FK on purpose: the audit identity must outlive the user row.
    actor_user_id = Column(Integer, nullable=True)
    actor_role = Column(String(32), nullable=True)
    status_version = Column(Integer, nullable=True)
    event_time = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    sos = relationship("CrewSos", back_populates="timeline")


class CrewSosNote(Base):
    __tablename__ = "crew_sos_notes"

    id = Column(Integer, primary_key=True, index=True)
    sos_id = Column(Integer, ForeignKey("crew_sos_requests.id", ondelete="CASCADE"), nullable=False, index=True)
    author_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    last_edited_by_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    edited_at = Column(DateTime(timezone=True), nullable=True)
    author_name = Column(String(255), nullable=True)
    note = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)

    sos = relationship("CrewSos", back_populates="notes")
