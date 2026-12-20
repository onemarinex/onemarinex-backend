"""Release schema shared by Alembic, first install and the startup guard."""
from sqlalchemy import inspect, text

from app.db.supplies_enhancements import ensure_supplies_enhancements

TABLES = ("vessel_calls", "pricing_rules")


def ensure_vessel_tariffs(connection):
    if connection.dialect.name != "postgresql":
        return
    connection.execute(text("SELECT pg_advisory_xact_lock(hashtext('heyports.vessel_tariffs'))"))
    for table in TABLES:
        inspector = inspect(connection)
        column = next((c for c in inspector.get_columns(table) if c['name'] == 'vessel_classification'), None)
        if column is None:
            connection.execute(text(f"ALTER TABLE {table} ADD COLUMN vessel_classification VARCHAR(20)"))
        elif not column['nullable'] or getattr(column['type'], 'length', None) != 20 or column['default']:
            raise RuntimeError(f"Unexpected vessel classification column on {table}")
        name = f"ck_{table}_vessel_classification"
        if not any(c['name'] == name for c in inspector.get_check_constraints(table)):
            connection.execute(text(f"""ALTER TABLE {table} ADD CONSTRAINT {name}
                CHECK (vessel_classification IN ('COASTAL','FOREIGN_GOING'))"""))
    ensure_supplies_enhancements(connection)
