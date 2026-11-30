"""Additive migration is retryable and does not activate publication."""
from sqlalchemy import create_engine, inspect, text

from test_welfare_onboarding_migration import revision


def test_catalogue_migration_retry_preserves_rows_and_stays_inactive():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY)"))
        migration = revision("r4f5a6b7c8d9_welfare_publication_catalogue.py", connection)
        migration.upgrade()
        assert connection.execute(text("SELECT count(*) FROM welfare_publication_policy")).scalar_one() == 0
        connection.execute(text("INSERT INTO welfare_publication_months (month) VALUES ('2026-12-01')"))
        migration.upgrade()
        migration.downgrade()
        assert connection.execute(text("SELECT count(*) FROM welfare_publication_months")).scalar_one() == 1
        assert "ix_welfare_published_responses_cell" in {
            row["name"] for row in inspect(connection).get_indexes("welfare_published_responses")}
    engine.dispose()
