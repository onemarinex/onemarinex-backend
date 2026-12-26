"""Book a Cab: per-port service switches and driver-recorded trip expenses."""
from alembic import op

revision = "d2f4b6c8e0a1"
down_revision = "c1e3a5b7d9f0"
branch_labels = depends_on = None


def upgrade():
    import app.db.base  # noqa: F401  registers every model
    from app.db.models.book_a_cab import PortCabService, TripExpense

    # Startup create_all may have built them already.
    for model in (PortCabService, TripExpense):
        model.__table__.create(op.get_bind(), checkfirst=True)


def downgrade():
    # Older builds ignore the tables; keep recorded expenses on application rollback.
    pass
