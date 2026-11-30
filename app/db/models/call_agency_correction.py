from sqlalchemy import Column, DateTime, ForeignKey, Integer, JSON, Text
from sqlalchemy.sql import func

from app.db.base import Base


class CallAgencyCorrection(Base):
    """D05: append-only audit of one Super Admin agency/port correction of a call.

    `previous` keeps the exact prior agency/port of the call, the vessel and
    every downstream row that was moved, so the original stamps stay provable.
    """

    __tablename__ = "vessel_call_agency_corrections"

    id = Column(Integer, primary_key=True, index=True)
    vessel_call_id = Column(Integer, ForeignKey("vessel_calls.id", ondelete="RESTRICT"), nullable=False, index=True)
    from_agency_id = Column(Integer, nullable=True)
    to_agency_id = Column(Integer, nullable=False)
    from_port_id = Column(Integer, nullable=True)
    to_port_id = Column(Integer, nullable=True)
    reason = Column(Text, nullable=False)
    actor_user_id = Column(Integer, nullable=False)  # no FK: the audit outlives the user row
    previous = Column(JSON, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
