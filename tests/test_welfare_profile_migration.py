"""Additive profile migration is idempotent and retains data on rollback."""
from sqlalchemy import create_engine, inspect, text
from test_welfare_onboarding_migration import revision


def test_profile_migration_retains_existing_data_and_audit():
    engine = create_engine('sqlite://')
    with engine.begin() as connection:
        connection.execute(text('CREATE TABLE users (id INTEGER PRIMARY KEY)'))
        connection.execute(text('CREATE TABLE welfare_organizations (id INTEGER PRIMARY KEY)'))
        connection.execute(text('INSERT INTO users VALUES (1)'))
        connection.execute(text('INSERT INTO welfare_organizations VALUES (1)'))
        module = revision('s5a6b7c8d9e0_welfare_profile_branding.py', connection)
        assert module.down_revision == 'r4f5a6b7c8d9'
        module.upgrade()
        connection.execute(text("INSERT INTO welfare_profiles (organization_id, display_name) VALUES (1, 'Retained')"))
        connection.execute(text("INSERT INTO welfare_profile_audit (organization_id, actor_id, action, previous, current) VALUES (1, 1, 'PROFILE_UPDATED', '{}', '{}')"))
        module.upgrade()
        module.downgrade()
        assert connection.execute(text('SELECT display_name FROM welfare_profiles')).scalar_one() == 'Retained'
        assert connection.execute(text('SELECT count(*) FROM welfare_profile_audit')).scalar_one() == 1
        assert 'ix_welfare_profile_audit_organization_id' in {row['name'] for row in inspect(connection).get_indexes('welfare_profile_audit')}
    engine.dispose()
