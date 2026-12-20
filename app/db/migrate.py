"""Deploy-time database migration entrypoint.

Run this before the web process starts::

    python -m app.db.migrate

Why this exists instead of a plain ``alembic upgrade head``
----------------------------------------------------------
This project's migration history cannot be replayed from base. The earliest
revision alters ``rfqs`` / ``rfq_quotes`` / ``vendor_profiles`` — tables from a
retired marketplace product — without guarding for their absence. Against an
empty database it fails with ``UndefinedTable: relation "rfq_quotes" does not
exist``; against a database built by ``create_all()`` it fails later on a
``ports_served`` type cast. Neither path can reach head.

What has always actually built the schema is ``Base.metadata.create_all()`` at
app startup, which produces a schema equivalent to head. So Alembic is usable
only as a series of deltas applied *from a baseline*, never as a replay from
zero. This module establishes that baseline and then applies deltas:

* No ``alembic_version`` row -> create the schema from the models, then stamp
  head after installing compatibility guards and verifying model columns.
* Already stamped -> ``upgrade head`` normally.

Stamping skips whatever the historical revisions did that the models do not
express. Measured against a create_all-built database that is the
``port_configs`` table and three ``cab_bookings`` columns (``accepted_at``,
``rating``, ``ride_class``) — none of which appear in
any model or anywhere in application code.
"""

import logging
import os
import sys
from contextlib import contextmanager
from typing import Optional

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text

from app.db.base import Base  # noqa: F401 — registers every model on Base
from app.db.report_artifact_schema import ensure_report_artifact_schema
from app.db.session import engine

log = logging.getLogger("app.migrate")

# Any 64-bit constant works; it only has to be stable across deploys so two
# instances starting together serialize instead of racing on DDL.
_ADVISORY_LOCK_KEY = 8_274_119_035_641_772


def _alembic_config() -> Config:
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    config = Config(os.path.join(root, "alembic.ini"))
    config.set_main_option("script_location", os.path.join(root, "alembic"))
    # In-process migrations must preserve app handlers, redaction filters and loggers.
    config.attributes["configure_logger"] = False
    return config


def current_revision() -> Optional[str]:
    """The stamped revision, or None if this database has never been stamped."""
    with engine.connect() as connection:
        if not inspect(connection).has_table("alembic_version"):
            return None
        row = connection.execute(text("SELECT version_num FROM alembic_version")).first()
        return row[0] if row else None


@contextmanager
def _deploy_lock():
    """Serialize schema work across concurrently starting instances.

    Session-level advisory lock on its own connection, held for the whole
    operation. Alembic runs on its own connections, which this does not block.
    """
    lock_connection = engine.connect()
    try:
        lock_connection.execute(
            text("SELECT pg_advisory_lock(:key)"), {"key": _ADVISORY_LOCK_KEY}
        )
        lock_connection.commit()
        yield
    finally:
        try:
            lock_connection.execute(
                text("SELECT pg_advisory_unlock(:key)"), {"key": _ADVISORY_LOCK_KEY}
            )
            lock_connection.commit()
        finally:
            lock_connection.close()


def _ensure_current_schema(connection):
    """Repair deployments that skipped the handoff DDL, including a stale head stamp."""
    from app.db.handoff_schema import ensure_handoff_schema
    from app.db.planned_return_schema import ensure_planned_return

    ensure_handoff_schema(connection)
    ensure_planned_return(connection)
    # Inspect this transaction so uncommitted repairs are visible. A missing
    # table is also an error, even when a database already claims to be at head.
    columns = inspect(connection).get_multi_columns(filter_names=list(Base.metadata.tables))
    missing = []
    for table in Base.metadata.sorted_tables:
        present = {column["name"] for column in columns.get((table.schema, table.name), [])}
        missing.extend(f"{table.name}.{col.name}" for col in table.columns if col.name not in present)
    if missing:
        raise RuntimeError("Incomplete migration, missing model columns: " + ", ".join(missing))


def baseline_if_unstamped() -> bool:
    """Stamp an unstamped database at head. Returns True if it stamped.

    Deliberately never upgrades: this also runs at web startup, where a long
    migration would stall boot and fail health checks. Applying deltas is the
    pre-deploy job's job. On first boot, the report trigger must be present
    before stamping because create_all cannot express it.
    """
    with _deploy_lock():
        if current_revision() is not None:
            return False

        log.info("no alembic_version found — baselining this database")
        # Safe on an existing database: create_all only issues CREATE TABLE for
        # tables that are absent, and never alters one that is present.
        with engine.begin() as connection:
            Base.metadata.create_all(bind=connection)
            from app.db.supplies_schema import ensure_supplies_schema
            from app.db.vessel_tariff_schema import ensure_vessel_tariffs
            ensure_report_artifact_schema(connection)
            ensure_supplies_schema(connection)
            ensure_vessel_tariffs(connection)
            from app.services.supplies_audit import ensure_supplies_audit
            ensure_supplies_audit(connection)
            _ensure_current_schema(connection)
            config = _alembic_config()
            config.attributes["connection"] = connection
            command.stamp(config, "heads")
        log.info("database baselined at head without replaying historical revisions")
        return True


def run_migrations() -> None:
    if baseline_if_unstamped():
        return

    with _deploy_lock():
        revision = current_revision()
        log.info("database stamped at %s — upgrading to head", revision)
        command.upgrade(_alembic_config(), "heads")
        with engine.begin() as connection:
            _ensure_current_schema(connection)
        log.info("migrations applied; now at %s", current_revision())


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        run_migrations()
    except Exception:
        log.exception("migration failed — aborting before the app starts")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
