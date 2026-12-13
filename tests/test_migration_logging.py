"""An in-process Alembic stamp must not replace application log handlers."""
import logging

from alembic import command

from app.db.migrate import _alembic_config


def test_programmatic_stamp_preserves_handlers_and_enabled_loggers(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", "sqlite:///" + str(tmp_path / "baseline.sqlite"))
    root = logging.getLogger()
    handler = logging.NullHandler()
    root.addHandler(handler)
    logger = logging.getLogger("app.startup")
    was_disabled = logger.disabled
    before = tuple(root.handlers)
    try:
        command.stamp(_alembic_config(), "heads")
        assert tuple(root.handlers) == before
        assert logger.disabled == was_disabled
    finally:
        root.removeHandler(handler)
