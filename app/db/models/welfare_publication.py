"""Frozen weighted survey cohorts with separately erasable identity/source links."""
from datetime import timedelta

from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, Index, Integer, JSON, String, func, null
from sqlalchemy.orm import column_property, relationship, synonym

from app.db.base import Base


class WelfarePublicationPolicy(Base):
    __tablename__ = "welfare_publication_policy"
    __table_args__ = (CheckConstraint("id = 1", name="ck_welfare_publication_singleton"),)
    id = Column(Integer, primary_key=True)
    activated_at = Column(DateTime(timezone=True), nullable=False)
    first_month = Column(DateTime(timezone=True), nullable=False)
    policy_version = Column(Integer, nullable=False)
    minimum_respondents = Column(Integer, nullable=False)


class WelfarePublicationMonth(Base):
    __tablename__ = "welfare_publication_months"
    month = Column(DateTime(timezone=True), primary_key=True)
    published_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class WelfarePublicationCohort(Base):
    __tablename__ = "welfare_publication_cohorts"
    __table_args__ = (CheckConstraint("weight > 0", name="ck_welfare_cohort_weight"),)
    id = Column(Integer, primary_key=True)
    weight = Column(Integer, nullable=False)


class WelfarePublishedResponse(Base):
    __tablename__ = "welfare_published_responses"
    __table_args__ = (Index("ix_welfare_published_responses_cell", "month", "port_id", "vessel_id"),)
    id = Column(Integer, primary_key=True)
    cohort_id = Column(Integer, ForeignKey("welfare_publication_cohorts.id"), nullable=False, index=True)
    month = Column(DateTime(timezone=True), nullable=False, index=True)
    vessel_id = Column(Integer, index=True)
    port_id = Column(Integer, index=True)
    port_timezone = Column(String(64), nullable=False)
    period_start = Column(DateTime(timezone=True), nullable=False)
    period_end = Column(DateTime(timezone=True), nullable=False)
    sequence = Column(Integer, nullable=False)
    answers = Column(JSON, nullable=False)
    message = Column(String(255), nullable=False)
    cohort = relationship(WelfarePublicationCohort, lazy="joined")
    # Shared reducers use aggregate cohort identity, never a source person ID.
    user_id = synonym("cohort_id")
    experience_at = synonym("month")
    vessel_call_id = column_property(null())

    @property
    def weight(self):
        return self.cohort.weight

    @property
    def updated_at(self):
        # Synthetic ordering only: no precise source timestamp is retained.
        return self.month + timedelta(microseconds=self.sequence)


class WelfarePublicationMember(Base):
    __tablename__ = "welfare_publication_members"
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    cohort_id = Column(Integer, ForeignKey("welfare_publication_cohorts.id"), nullable=False, index=True)


class WelfarePublicationSource(Base):
    __tablename__ = "welfare_publication_sources"
    source_id = Column(Integer, primary_key=True, autoincrement=False)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)


class WelfarePublicationEmbargo(Base):
    __tablename__ = "welfare_publication_embargoes"
    cohort_id = Column(Integer, ForeignKey("welfare_publication_cohorts.id"), primary_key=True)
