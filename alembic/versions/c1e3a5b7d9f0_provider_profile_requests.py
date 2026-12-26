"""Store transport providers' profile edit requests for Super Admin."""
from alembic import op

revision = "c1e3a5b7d9f0"
down_revision = "b9d1e3f5a7c9"
branch_labels = depends_on = None


def _table():
    import app.db.base  # noqa: F401  registers every model
    from app.db.models.provider_profile_request import ProviderProfileRequest

    return ProviderProfileRequest.__table__


def upgrade():
    # Startup create_all may have built it already.
    _table().create(op.get_bind(), checkfirst=True)


def downgrade():
    # Older builds ignore the table; keep the requests on application rollback.
    pass
