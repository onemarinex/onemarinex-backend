"""Independent call tariffs and Supplies galleries and receipts."""
from alembic import op
from sqlalchemy import text
from app.db.vessel_tariff_schema import TABLES, ensure_vessel_tariffs
from app.db.supplies_enhancements import downgrade_supplies_enhancements

revision = "e5a7c9d1f3b5"
down_revision = "d4f6b8c0e2a4"
branch_labels = depends_on = None


def upgrade():
    ensure_vessel_tariffs(op.get_bind())


def downgrade():
    connection = op.get_bind()
    connection.execute(text("LOCK TABLE vessel_calls, pricing_rules IN ACCESS EXCLUSIVE MODE"))
    for table in TABLES:
        if connection.scalar(text(f"SELECT EXISTS (SELECT FROM {table} WHERE vessel_classification IS NOT NULL)")):
            raise RuntimeError("Retain the schema while classified calls or tariffs exist.")
    downgrade_supplies_enhancements(connection)
    for table in TABLES:
        op.drop_column(table, "vessel_classification")
