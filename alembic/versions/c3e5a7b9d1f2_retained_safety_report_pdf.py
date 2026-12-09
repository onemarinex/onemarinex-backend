"""Retain operational PDF bytes and prevent rewriting generated artifacts."""
from alembic import op
import sqlalchemy as sa

from app.db.report_artifact_schema import ensure_report_artifact_schema

revision = "c3e5a7b9d1f2"
down_revision = "b2d4f6a8c0e1"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name == "postgresql":
        ensure_report_artifact_schema(op.get_bind())
        return
    op.add_column("report_snapshots", sa.Column("pdf_bytes", sa.LargeBinary(), nullable=True))
    op.add_column("report_snapshots", sa.Column("pdf_sha256", sa.String(64), nullable=True))
    op.add_column("report_snapshots", sa.Column("pdf_render_options", sa.JSON(), nullable=True))
    op.add_column("report_snapshots", sa.Column("pdf_retained_at", sa.DateTime(timezone=True), nullable=True))


def downgrade():
    if op.get_bind().execute(sa.text("SELECT 1 FROM report_snapshots WHERE pdf_bytes IS NOT NULL LIMIT 1")).first():
        raise RuntimeError("Retained report PDFs exist; keep the additive schema when rolling application code back")
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP TRIGGER immutable_operational_report_artifact ON report_snapshots")
        op.execute("DROP FUNCTION preserve_operational_report_artifact()")
    op.drop_column("report_snapshots", "pdf_retained_at")
    op.drop_column("report_snapshots", "pdf_render_options")
    op.drop_column("report_snapshots", "pdf_sha256")
    op.drop_column("report_snapshots", "pdf_bytes")
