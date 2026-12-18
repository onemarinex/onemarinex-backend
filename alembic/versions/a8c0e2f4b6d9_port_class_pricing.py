"""Port-by-port class pricing switch (founder decision 3.4). New table only; no existing rows change."""
from alembic import op
from sqlalchemy import text

from app.db.models.pricing_controls import PortClassPricing

revision = "a8c0e2f4b6d9"
down_revision = "f7b9d1e3a5c7"
branch_labels = depends_on = None


def upgrade():
    PortClassPricing.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    connection = op.get_bind()
    connection.execute(text("LOCK TABLE port_class_pricing IN ACCESS EXCLUSIVE MODE"))
    if connection.scalar(text("SELECT EXISTS (SELECT FROM port_class_pricing)")):
        raise RuntimeError("Retain the schema while a port has a class pricing decision.")
    op.drop_table("port_class_pricing")
