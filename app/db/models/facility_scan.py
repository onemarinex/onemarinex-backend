from sqlalchemy import Column, Integer, String, DateTime, ForeignKey, Index
from sqlalchemy.sql import func

from app.db.base import Base

class FacilityScan(Base):
    __tablename__ = "facility_scans"

    __table_args__ = (Index("uq_facility_scan_event", "user_id", "event_key", unique=True),)

    event_key = Column(String(64), nullable=True)
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    port_code = Column(String)
    scanned_data = Column(String)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
