"""Key pending assignments by passport and nationality."""
from alembic import op
import sqlalchemy as sa

revision = "f9d1b3c5e7a9"
down_revision = "f3a5c7e9b1d2"
branch_labels = None
depends_on = None
INDEX = "uq_crew_assignments_active_pending_passport"
WHERE = "ended_at IS NULL AND crew_profile_id IS NULL AND passport_number IS NOT NULL AND trim(passport_number) <> ''"


def upgrade():
    if op.get_bind().dialect.name == "postgresql":
        from app.db.handoff_schema import ensure_pending_identity_index
        ensure_pending_identity_index(op.get_bind())
        return
    op.drop_index(INDEX, table_name="crew_assignments")
    op.create_index(INDEX, "crew_assignments", [
        "vessel_call_id", sa.text("upper(replace(trim(passport_number), ' ', ''))"),
        sa.text("upper(trim(coalesce(nationality, '')))"),
    ], unique=True, postgresql_where=sa.text(WHERE), sqlite_where=sa.text(WHERE))


def downgrade():
    duplicates = op.get_bind().execute(sa.text(f"""
        SELECT 1 FROM crew_assignments WHERE {WHERE}
        GROUP BY vessel_call_id, upper(replace(trim(passport_number), ' ', ''))
        HAVING count(*) > 1 LIMIT 1
    """)).first()
    if duplicates:
        raise RuntimeError("Distinct nationality identities share a passport. Preserve the composite index or restore the pre-upgrade backup.")
    op.drop_index(INDEX, table_name="crew_assignments")
    op.create_index(INDEX, "crew_assignments", [
        "vessel_call_id", sa.text("upper(replace(trim(passport_number), ' ', ''))")
    ], unique=True, postgresql_where=sa.text(WHERE), sqlite_where=sa.text(WHERE))
