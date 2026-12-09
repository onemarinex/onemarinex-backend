"""Destructive browser fixtures require an explicit owned PostgreSQL schema."""
import os
import re
from sqlalchemy import text


def require_owned_fixture(engine, *, require_model_tables=False):
    schema = os.environ.get("COMPANY_OPS_FIXTURE_SCHEMA", "")
    if (
        os.environ.get("COMPANY_OPS_BROWSER_FIXTURE") != "1"
        or engine.url.database != "company_ops_fixture"
        or engine.url.host != "127.0.0.1"
        or engine.url.port != 55957
        or not re.fullmatch(r"connected_[0-9a-f]{32}", schema)
    ):
        raise RuntimeError("Only an explicitly owned disposable connected fixture schema is allowed")
    with engine.connect() as connection:
        if connection.execute(text("SELECT current_schema()")).scalar() != schema:
            raise RuntimeError("Connected fixture schema does not match the database search path")
        if require_model_tables:
            from app.db.base import Base
            from sqlalchemy import inspect
            owned = set(inspect(connection).get_table_names(schema=schema))
            if set(Base.metadata.tables) - owned:
                raise RuntimeError("Connected fixture model tables must all exist in its owned schema")
    return schema
