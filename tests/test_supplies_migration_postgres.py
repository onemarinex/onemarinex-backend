"""Disposable local PostgreSQL only. Never use a live or shared revision ledger."""
import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from app.db.supplies_schema import ensure_supplies_schema
from app.services.supplies_orders import install as install_preview_orders
from scripts.import_supplies import DDL as PREVIEW_CATALOG
from test_empty_database_build import alembic, current, databases, python  # noqa: F401
from test_welfare_onboarding_migration import revision


BEFORE = "c3e5a7b9d1f2"
AFTER = "d4f6b8c0e2a4"
FILE = f"{AFTER}_supplies_and_welfare_images.py"
TABLES = {"supplies_requests", "supplies_orders", "supplies_order_events", "supplies_products", "supplies_settings"}


@pytest.fixture
def database(databases):
    url = databases()
    engine = create_engine(url)
    try:
        yield url, engine
    finally:
        engine.dispose()


def _step(url, direction, target):
    result = alembic(url, direction, target)
    assert result.returncode == 0, result.stderr[-1800:]
    assert current(url) == {target}


def test_real_cli_installs_downgrades_and_preserves_welfare(database):
    url, engine = database
    python(url, "-m", "app.db.migrate")
    with engine.begin() as conn:
        assert TABLES <= set(inspect(conn).get_table_names())
        assert conn.scalar(text("SELECT count(*) FROM supplies_settings")) == 0
        user = conn.scalar(text("""INSERT INTO users (email, hashed_password)
                                 VALUES ('test@example.invalid','fixture') RETURNING id"""))
        conn.execute(text("""INSERT INTO welfare_facilities
            (canonical_name,facility_type,source_reference,created_by_user_id,updated_by_user_id)
            VALUES ('Centre','WELFARE','private reference',:uid,:uid)"""), {"uid": user})
        assert conn.scalar(text("SELECT public_image_urls FROM welfare_facilities")) == []
    _step(url, "downgrade", BEFORE)
    with engine.connect() as conn:
        assert TABLES.isdisjoint(inspect(conn).get_table_names())
        assert "public_image_urls" not in {c["name"] for c in inspect(conn).get_columns("welfare_facilities")}
        assert conn.scalar(text("SELECT source_reference FROM welfare_facilities")) == "private reference"

    _step(url, "upgrade", AFTER)
    with engine.begin() as conn:
        assert conn.scalar(text("SELECT public_image_urls FROM welfare_facilities")) == []
        with pytest.raises(IntegrityError, match="ck_welfare_facilities_public_image_urls_array"):
            with conn.begin_nested():
                conn.execute(text("UPDATE welfare_facilities SET public_image_urls='{}'::jsonb"))
        conn.execute(text("""UPDATE welfare_facilities
                              SET public_image_urls='["https://example.invalid/image.jpg"]'::jsonb"""))
        ensure_supplies_schema(conn)
    result = alembic(url, "downgrade", BEFORE)
    assert result.returncode != 0 and "Retained public images" in result.stderr
    assert current(url) == {AFTER}
    with engine.connect() as conn:
        assert conn.scalar(text("SELECT public_image_urls FROM welfare_facilities")) == [
            "https://example.invalid/image.jpg"]
        assert TABLES <= set(inspect(conn).get_table_names())


def _previous_preview(conn):
    for table in ("users", "ports", "welfare_facilities"):
        conn.execute(text(f"CREATE TABLE {table} (id integer PRIMARY KEY)"))
        conn.execute(text(f"INSERT INTO {table} VALUES (1)"))
    conn.execute(text(PREVIEW_CATALOG))
    conn.execute(text("""CREATE TABLE supplies_settings (
        port_id integer PRIMARY KEY REFERENCES ports(id), config jsonb NOT NULL)"""))
    install_preview_orders(conn)


def test_legacy_preview_survives_upgrade_and_blocks_destructive_rollback(database):
    url, engine = database
    with engine.begin() as conn:
        _previous_preview(conn)
        conn.execute(text("""INSERT INTO supplies_products VALUES
            (1,'AA','Snacks','Crisps','80 g',85,'https://example.invalid/item.jpg',TRUE,'Active')"""))
        conn.execute(text("""INSERT INTO supplies_settings VALUES (1,'{"enabled": true}')"""))
        conn.execute(text("""INSERT INTO supplies_requests (id,port_id,user_id,details)
                             VALUES ('R1',1,1,'{"status": "Accepted"}')"""))
        conn.execute(text("""INSERT INTO supplies_orders
            (id,port_id,user_id,request_id,snapshot,pricing,otp_nonce,otp_verifier,paid)
            VALUES ('HP1',1,1,'R1','{"total": 100}', '{}','local','test',true)"""))
        conn.execute(text("""INSERT INTO supplies_order_events (actor_id,order_id,event)
                             VALUES (1,'HP1','Paid')"""))
        conn.execute(text("DROP INDEX supplies_requests_by_port"))
    # Only the synthetic fixture gets this previous stamp.
    _step(url, "stamp", BEFORE)
    _step(url, "upgrade", AFTER)
    with engine.begin() as conn:
        ensure_supplies_schema(conn)
        assert conn.scalar(text("SELECT to_regclass('supplies_requests_by_port')")) is not None
        assert conn.scalar(text("SELECT config FROM supplies_settings")) == {"enabled": True}
        assert conn.scalar(text("SELECT base_price_inr FROM supplies_products")) == 85
    result = alembic(url, "downgrade", BEFORE)
    assert result.returncode != 0 and "Retained data in supplies_order_events" in result.stderr
    assert current(url) == {AFTER}
    with engine.connect() as conn:
        for table in TABLES:
            assert conn.scalar(text(f"SELECT count(*) FROM {table}")) == 1
        assert conn.scalar(text("SELECT snapshot FROM supplies_orders WHERE paid")) == {"total": 100}


def test_refuse_wrong_open_code_index(database):
    _, engine = database
    with engine.begin() as conn:
        _previous_preview(conn)
        conn.execute(text("DROP INDEX supplies_open_delivery_code"))
        conn.execute(text("CREATE INDEX supplies_open_delivery_code ON supplies_orders(otp_verifier)"))
        with pytest.raises(RuntimeError, match="unique open delivery codes"):
            revision(FILE, conn).upgrade()


def test_refuse_partial_catalog(database):
    _, engine = database
    with engine.begin() as conn:
        _previous_preview(conn)
        conn.execute(text("ALTER TABLE supplies_products DROP COLUMN image_url"))
        with pytest.raises(RuntimeError, match="Missing columns on supplies_products"):
            revision(FILE, conn).upgrade()
