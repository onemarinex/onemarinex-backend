from sqlalchemy import Column, Integer, String, DateTime, ForeignKey
from datetime import datetime, timedelta
from app.core.config import settings
from app.db.base import Base  

class PasswordReset(Base):
    __tablename__ = "password_resets"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    driver_id = Column(Integer, ForeignKey("drivers.id", ondelete="CASCADE"), nullable=True, index=True)
    token = Column(String, unique=True, index=True, nullable=False)
    failed_attempts = Column(Integer, nullable=False, default=0, server_default="0")
    max_attempts = Column(Integer, nullable=False, default=lambda: settings.RESET_CODE_MAX_ATTEMPTS, server_default="5")
    expires_at = Column(DateTime, default=lambda: datetime.utcnow() + timedelta(hours=1))
