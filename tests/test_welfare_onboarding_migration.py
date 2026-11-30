"""Upgrade both previously migrated and startup-created welfare schemas."""
import importlib.util
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError


def revision(name, connection):
    path = Path(__file__).resolve().parents[1] / 'alembic' / 'versions' / name
    spec = importlib.util.spec_from_file_location('migration_' + name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.op = Operations(MigrationContext.configure(connection))
    return module


def test_existing_foundation_upgrades_and_backfills():
    engine = create_engine('sqlite://')
    with engine.begin() as connection:
        connection.execute(text('CREATE TABLE users (id INTEGER PRIMARY KEY)'))
        connection.execute(text('CREATE TABLE ports (id INTEGER PRIMARY KEY)'))
        foundation = revision('m9b0c1d2e3f4_welfare_organization_foundation.py', connection)
        foundation.upgrade()
        connection.execute(text("INSERT INTO welfare_organizations (id, legal_name) VALUES (1, '  Sea   Care  ' )"))
        onboarding = revision('q3f4a5b6c7d8_welfare_onboarding.py', connection)
        onboarding.upgrade()
        onboarding.upgrade()
        assert connection.execute(text('SELECT normalized_name FROM welfare_organizations')).scalar_one() == 'SEA CARE'
        assert {'welfare_onboarding_drafts', 'welfare_onboarding_audit', 'welfare_invitations'} <= set(inspect(connection).get_table_names())
        with pytest.raises(IntegrityError):
            connection.execute(text("INSERT INTO welfare_organizations (legal_name, normalized_name) VALUES ('Other', 'SEA CARE')"))
    engine.dispose()


def test_startup_created_organization_schema_is_preserved():
    engine = create_engine('sqlite://')
    with engine.begin() as connection:
        connection.execute(text('CREATE TABLE users (id INTEGER PRIMARY KEY)'))
        connection.execute(text('CREATE TABLE ports (id INTEGER PRIMARY KEY)'))
        connection.execute(text('CREATE TABLE welfare_organizations (id INTEGER PRIMARY KEY, legal_name VARCHAR(255) NOT NULL, normalized_name VARCHAR(255) NOT NULL UNIQUE)'))
        connection.execute(text("INSERT INTO welfare_organizations VALUES (1, 'Sea Care', 'SEA CARE')"))
        revision('m9b0c1d2e3f4_welfare_organization_foundation.py', connection).upgrade()
        revision('q3f4a5b6c7d8_welfare_onboarding.py', connection).upgrade()
        assert connection.execute(text('SELECT normalized_name FROM welfare_organizations')).scalar_one() == 'SEA CARE'
        assert 'welfare_invitations' in inspect(connection).get_table_names()
    engine.dispose()


def test_retry_after_duplicate_names_and_partial_column():
    engine = create_engine('sqlite://')
    with engine.begin() as connection:
        connection.execute(text('CREATE TABLE users (id INTEGER PRIMARY KEY)'))
        connection.execute(text('CREATE TABLE welfare_organizations (id INTEGER PRIMARY KEY, legal_name VARCHAR(255) NOT NULL, normalized_name VARCHAR(255))'))
        connection.execute(text("INSERT INTO welfare_organizations (id, legal_name) VALUES (1, 'Sea Care'), (2, ' sea  care ' )"))
        onboarding = revision('q3f4a5b6c7d8_welfare_onboarding.py', connection)
        with pytest.raises(RuntimeError, match='Duplicate'):
            onboarding.upgrade()
        connection.execute(text("UPDATE welfare_organizations SET legal_name = 'Other' WHERE id = 2"))
        onboarding.upgrade()
        assert connection.execute(text('SELECT normalized_name FROM welfare_organizations ORDER BY id')).scalars().all() == ['SEA CARE', 'OTHER']
        assert not next(c for c in inspect(connection).get_columns('welfare_organizations') if c['name'] == 'normalized_name')['nullable']
        with pytest.raises(IntegrityError):
            connection.execute(text("INSERT INTO welfare_organizations (legal_name, normalized_name) VALUES ('Duplicate', 'SEA CARE')"))
    engine.dispose()
