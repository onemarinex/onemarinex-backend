from sqlalchemy import Column, Integer, String, Float, ForeignKey, DateTime, func
from sqlalchemy.orm import relationship
from app.db.base import Base

# PD-09: retirement is a sticky status, never a row delete, so trips and ratings keep their driver.
RETIRED = "Retired"


def driver_on_duty(driver) -> bool:
    return (driver.status or "").strip().lower() not in ("offline", RETIRED.lower())


class Driver(Base):
    __tablename__ = "drivers"

    id = Column(Integer, primary_key=True, index=True)
    aggregator_id = Column(Integer, ForeignKey("aggregator_profiles.id", ondelete="CASCADE"), nullable=False)
    
    name = Column(String(255), nullable=False)
    email = Column(String(255), nullable=True)
    phone = Column(String(20), nullable=False)
    hpid = Column(String(32), unique=True, index=True, nullable=True) # Aggregator relative driver ID
    
    license_number = Column(String(64), nullable=True)
    vehicle_number = Column(String(64), nullable=False)  # Plate number
    vehicle_type = Column(String(64), nullable=True)    # e.g. Premium, AC, XL
    vehicle_name = Column(String(255), nullable=True)   # e.g. Swift Dzire
    
    rating = Column(Float, default=5.0)
    profile_image = Column(String(512), nullable=True)
    status = Column(String(32), server_default="Available")  # Available, Busy, Offline, Retired
    
    hashed_password = Column(String(255), nullable=True) # Will be set by aggregator initially
    must_change_password = Column(DateTime(timezone=True), nullable=True, server_default=None) # Or boolean, user asked for update option
    is_temp_password = Column(Integer, server_default="1") # 1 if needs change
    is_reset_requested = Column(Integer, server_default="0") # 1 if driver requested reset

    # Password-guessing counters. Until these existed, every login route
    # compared a password and returned 401 with no counter and no cooldown,
    # so any account could be guessed at indefinitely. Same three fields as
    # DriverMagicLink and CabBooking carry for OTPs; one shared policy in
    # app/services/attempt_limits reads all of them.
    failed_auth_attempts = Column(Integer, nullable=False, default=0, server_default="0")
    last_auth_attempt_at = Column(DateTime(timezone=True), nullable=True)
    auth_locked_until = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    # --- relationships ---
    aggregator = relationship("AggregatorProfile", backref="drivers")
    cab_bookings = relationship(
        "CabBooking",
        foreign_keys="CabBooking.assigned_driver_id",
        back_populates="assigned_driver",
    )

    def __repr__(self) -> str:
        return f"<Driver id={self.id} name={self.name} vehicle={self.vehicle_number}>"
