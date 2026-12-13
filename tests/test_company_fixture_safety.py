"""Connected fixture resets must fail closed outside their complete owned schema."""
import os
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from company_fixture_safety import require_owned_fixture


@pytest.fixture
def isolated_fixture(monkeypatch):
    url = os.environ.get("WELFARE_INVITATION_POSTGRES_URL")
    if not url:
        pytest.skip("Designated disposable PostgreSQL fixture unavailable")
    parsed = make_url(url)
    assert (parsed.host, parsed.port, parsed.database) == ("127.0.0.1", 55957, "company_ops_fixture")
    schema = "connected_" + uuid4().hex
    control = create_engine(url)
    with control.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema},public"})
    monkeypatch.setenv("COMPANY_OPS_BROWSER_FIXTURE", "1")
    monkeypatch.setenv("COMPANY_OPS_FIXTURE_SCHEMA", schema)
    try:
        yield engine, schema
    finally:
        engine.dispose()
        with control.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        control.dispose()


def test_incomplete_owned_schema_refuses_public_table_fallback(isolated_fixture):
    engine, schema = isolated_fixture
    assert require_owned_fixture(engine) == schema
    with pytest.raises(RuntimeError, match="model tables must all exist"):
        require_owned_fixture(engine, require_model_tables=True)


def test_wrong_schema_or_missing_enablement_is_rejected(isolated_fixture, monkeypatch):
    engine, _ = isolated_fixture
    monkeypatch.setenv("COMPANY_OPS_FIXTURE_SCHEMA", "connected_" + uuid4().hex)
    with pytest.raises(RuntimeError, match="search path"):
        require_owned_fixture(engine)
    monkeypatch.delenv("COMPANY_OPS_BROWSER_FIXTURE")
    with pytest.raises(RuntimeError, match="explicitly owned"):
        require_owned_fixture(engine)


def test_complete_owned_schema_is_accepted(isolated_fixture):
    from app.db.base import Base
    engine, schema = isolated_fixture
    # Explicit qualification prevents create_all from mistaking public fixture
    # tables for this schema's tables when public is on the search path.
    Base.metadata.create_all(engine.execution_options(schema_translate_map={None: schema}))
    assert require_owned_fixture(engine, require_model_tables=True) == schema
