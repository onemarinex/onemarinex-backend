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
        # The current roster is authoritative. crew_count remains only as a
        # transition fallback for older vessels that have never stored a roster.
        if self.crew_manifest:
            return len(self.crew_manifest)
        return self.crew_count or 0

    @property
    def eligible_crew_count(self) -> int:
        try:
            if not self.crew_manifest:
                return 0
            return sum(1 for c in self.crew_manifest if c.shore_pass_eligible)
        except Exception:
            return 0

    @property
    def crew_ashore_count(self) -> int:
        try:
            from sqlalchemy.orm import object_session
            from app.db.models.crew_profile import CrewProfile
            
            session = object_session(self)
            if not session:
                return 0
            from app.db.models.crew_assignment import CrewAssignment
            crew_hpids = [c.hp_id for c in self.crew_manifest if c.hp_id]
            manifest_ids = [c.id for c in self.crew_manifest]
            # F05-07: legacy alias or exact assignment link (new accounts have no alias).
            crew_profile_ids = [cp.id for cp in session.query(CrewProfile).filter(CrewProfile.hpid.in_(crew_hpids)).all()] if crew_hpids else []
            if manifest_ids:
                crew_profile_ids += [
                    row.crew_profile_id for row in session.query(CrewAssignment.crew_profile_id).filter(
                        CrewAssignment.vessel_crew_id.in_(manifest_ids), CrewAssignment.crew_profile_id.isnot(None)
                    ).all()
                ]
            if not crew_profile_ids:
                return 0
            # Same evidence as the agent dashboard tile. Shore-pass out_time /
            # in_time are legacy app-verification stamps, not movement.
            from app.services.crew_ashore import crew_ashore_count
            return crew_ashore_count(session, crew_profile_ids)
        except Exception:
            return 0
