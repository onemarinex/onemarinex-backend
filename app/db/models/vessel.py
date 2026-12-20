from sqlalchemy import Column, Integer, String, DateTime, ForeignKey, Date, Numeric
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func
from app.db.base import Base

class Vessel(Base):
    __tablename__ = "vessels"

    id = Column(Integer, primary_key=True, index=True)
    # A vessel remains canonical platform data when an agent removes it from
    # their roster. Unlinking sets this to NULL; it never deletes the vessel.
    agent_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    
    name = Column(String(255), nullable=False)
    imo_number = Column(String(100), nullable=False, unique=True)
    vessel_type = Column(String(100), nullable=False)
    berth_assignment = Column(String(100), nullable=True)
    flag = Column(String(100), nullable=True)
    agency_name = Column(String(255), nullable=True)
    crew_count = Column(Integer, default=0)
    
    eta = Column(DateTime(timezone=True), nullable=True)
    etd = Column(DateTime(timezone=True), nullable=True)
    status = Column(String(50), default="Active") # Active, Departing, Departed

    # One shore-pass expiry for the whole crew of this port call. Setting it
    # applies the date to every crew member; an individual can still be given a
    # different date afterwards, which this field does not overwrite.
    shore_pass_valid_upto = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    @property
    def vessel_classification(self):
        """The vessel master does not own a second copy of the current class."""
        from app.services.vessel_lifecycle import operational_call
        call = operational_call(self)
        return call.vessel_classification if call else None

    # Relationships
    agent = relationship("User", backref="vessels")
    crew_manifest = relationship("VesselCrew", back_populates="vessel", cascade="save-update, merge")
    calls = relationship("VesselCall", back_populates="vessel", order_by="VesselCall.id")

    @property
    def edit_revision(self):
        return self.updated_at or self.created_at

    @property
    def total_crew(self) -> int:
        from app.services.crew_roster import roster
        current = roster(self)
        return current.count if current.has_records else (self.crew_count or 0)

    @property
    def eligible_crew_count(self) -> int:
        from app.services.crew_roster import roster
        return roster(self).eligible_count

    @property
    def crew_ashore_count(self) -> int:
        from sqlalchemy.orm import object_session
        from app.services.crew_ashore import crew_ashore_count
        from app.services.crew_roster import roster_profile_ids

        session = object_session(self)
        if session is None:
            return 0
        ids = roster_profile_ids(session, [self])
        return crew_ashore_count(session, ids) if ids else 0
