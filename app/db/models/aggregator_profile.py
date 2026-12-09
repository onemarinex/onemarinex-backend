from sqlalchemy import Boolean, Column, Integer, String, ForeignKey, DateTime, JSON, Table, func, true
from sqlalchemy.orm import relationship
# from sqlalchemy.dialects.postgresql import JSONB

from app.db.base import Base

# PD-08/PD-09 (M08-15): agencies a Central Super Admin authorised to send this
# provider new agency transfers. Removing a row never touches past transfers.
aggregator_authorized_agencies = Table(
    "aggregator_authorized_agencies",
    Base.metadata,
    Column("aggregator_profile_id", Integer, ForeignKey("aggregator_profiles.id", ondelete="CASCADE"), primary_key=True),
    Column("agent_profile_id", Integer, ForeignKey("agent_profiles.id", ondelete="CASCADE"), primary_key=True),
)

class AggregatorProfile(Base):
    __tablename__ = "aggregator_profiles"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, unique=True)
    
    company_name = Column(String(255), nullable=False)
    provider_type = Column(String(32), nullable=False, server_default="aggregator")
    contact_person = Column(String(255), nullable=True)
    operating_port_id = Column(Integer, ForeignKey("ports.id"), nullable=False)
    gst_number = Column(String(64), nullable=True)
    status = Column(String(32), server_default="Active") # Active, Inactive
    profile_image = Column(String(512), nullable=True) # URL to image
    aggregator_identifier = Column(String(64), nullable=True)  # e.g., "AGG-12287-28792-87258"
    fleet = Column(JSON, nullable=True)
    documents = Column(JSON, nullable=True)
    # Independent availability: crew-direct ride requests vs agency transfers.
    crew_requests_enabled = Column(Boolean, nullable=False, default=True, server_default=true())
    agency_transfers_enabled = Column(Boolean, nullable=False, default=True, server_default=true())
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    # --- relationship back to user ---
    user = relationship("User", back_populates="aggregator_profile")
    operating_port = relationship("Port")
    authorized_agencies = relationship("AgentProfile", secondary=aggregator_authorized_agencies, order_by="AgentProfile.id")

    @property
    def authorized_agency_ids(self) -> list[int]:
        return [agency.id for agency in self.authorized_agencies]

    def accepts_agency_transfers_from(self, agency_id: int) -> bool:
        return bool(self.agency_transfers_enabled) and agency_id in self.authorized_agency_ids


    def __repr__(self) -> str:
        return f"<AggregatorProfile id={self.id} user_id={self.user_id} company={self.company_name}>"
