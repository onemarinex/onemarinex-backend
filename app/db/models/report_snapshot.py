from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, JSON, String, LargeBinary, event, inspect
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func

from app.db.base import Base


class ReportSnapshot(Base):
    """An immutable payload used to generate a downloaded operational report.

    Source records remain editable while an incident is handled. A snapshot is
    a separate audit artifact: later crew reassignment, profile edits, vessel
    archival, or timeline updates cannot rewrite what was generated.
    """

    __tablename__ = "report_snapshots"
    __table_args__ = (
        Index("ix_report_snapshots_source", "report_kind", "source_id"),
        Index("ix_report_snapshots_agency_created", "agency_id", "created_at"),
    )

    id = Column(Integer, primary_key=True, index=True)
    report_kind = Column(String(32), nullable=False)
    source_id = Column(Integer, nullable=True)
    source_reference = Column(String(255), nullable=False)
    agency_id = Column(
        Integer,
        ForeignKey("agent_profiles.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    vessel_call_id = Column(
        Integer,
        ForeignKey("vessel_calls.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    generated_by_user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    payload = Column(JSON, nullable=False)
    payload_sha256 = Column(String(64), nullable=False)
    pdf_bytes = Column(LargeBinary, nullable=True)
    pdf_sha256 = Column(String(64), nullable=True)
    pdf_render_options = Column(JSON, nullable=True)
    pdf_retained_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    agency = relationship("AgentProfile")
    vessel_call = relationship("VesselCall")
    generated_by = relationship("User")


@event.listens_for(ReportSnapshot, "before_update")
def _preserve_snapshot_artifact(_mapper, _connection, snapshot):
    for name in ("payload", "payload_sha256", "report_kind", "source_id", "source_reference", "created_at"):
        if inspect(snapshot).attrs[name].history.has_changes():
            raise ValueError("Report snapshots are immutable; generate a new snapshot")
    pdf_history = inspect(snapshot).attrs.pdf_bytes.history
    previous_pdf = pdf_history.deleted[0] if pdf_history.has_changes() and pdf_history.deleted else snapshot.pdf_bytes
    if previous_pdf is not None and any(inspect(snapshot).attrs[name].history.has_changes()
            for name in ("pdf_bytes", "pdf_sha256", "pdf_render_options", "pdf_retained_at")):
        raise ValueError("Retained report PDF artifacts are immutable")


@event.listens_for(ReportSnapshot, "before_delete")
def _retain_report_snapshot(_mapper, _connection, _snapshot):
    raise ValueError("Report snapshots are retained audit artifacts")
