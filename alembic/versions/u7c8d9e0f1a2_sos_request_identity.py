"""Add SOS request identity and enforce one open case per owner."""
from alembic import op
import sqlalchemy as sa

revision = "u7c8d9e0f1a2"
down_revision = "t6b7c8d9e0f1"
branch_labels = None
depends_on = None


def upgrade():
    connection = op.get_bind()
    duplicates = connection.execute(sa.text(
        "SELECT count(*) FROM (SELECT user_id FROM crew_sos_requests "
        "WHERE user_id IS NOT NULL AND status IN ('ACTIVE', 'ACKNOWLEDGED') "
        "GROUP BY user_id HAVING count(*) > 1) AS duplicate_owners"
    )).scalar_one()
    if duplicates:
        raise RuntimeError("Cannot enforce SOS uniqueness: existing open cases need reconciliation")
    inspector = sa.inspect(connection)
    columns = {column["name"] for column in inspector.get_columns("crew_sos_requests")}
    if "client_request_id" not in columns:
        op.add_column("crew_sos_requests", sa.Column("client_request_id", sa.String(64), nullable=True))
    indexes = {index["name"] for index in sa.inspect(connection).get_indexes("crew_sos_requests")}
    if "uq_crew_sos_active_owner" not in indexes:
        predicate = sa.text("user_id IS NOT NULL AND status IN ('ACTIVE', 'ACKNOWLEDGED')")
        op.create_index("uq_crew_sos_active_owner", "crew_sos_requests", ["user_id"], unique=True,
                        postgresql_where=predicate, sqlite_where=predicate)
    if "uq_crew_sos_owner_request" not in indexes:
        op.create_index("uq_crew_sos_owner_request", "crew_sos_requests", ["user_id", "client_request_id"], unique=True)


def downgrade():
    # Keep identity and uniqueness when rolling back application code.
    pass
