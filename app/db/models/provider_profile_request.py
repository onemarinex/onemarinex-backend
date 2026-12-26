from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, Text, func

from app.db.base import Base


class ProviderProfileRequest(Base):
    """A transport provider's request to change its profile, worked by Super Admin."""

    __tablename__ = "provider_profile_requests"

    id = Column(Integer, primary_key=True)
    provider_id = Column(Integer, ForeignKey("aggregator_profiles.id", ondelete="CASCADE"), nullable=False, index=True)
    message = Column(Text, nullable=False)
    status = Column(String(16), nullable=False, default="OPEN", server_default="OPEN", index=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    resolved_at = Column(DateTime(timezone=True), nullable=True)
    resolved_by_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
