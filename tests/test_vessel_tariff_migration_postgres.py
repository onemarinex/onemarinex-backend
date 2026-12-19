"""VC-75–78. Only disposable databases from the guarded local fixture."""
from sqlalchemy import text

from app.db.vessel_tariff_schema import ensure_vessel_tariffs
from test_empty_database_build import alembic, current, databases, python  # noqa: F401
from test_supplies_migration_postgres import database, _step  # noqa: F401


BEFORE = "d4f6b8c0e2a4"
AFTER = "e5a7c9d1f3b5"
HEAD = "a8c0e2f4b6d9"  # S12 Supplies audit, then the port class pricing switch, follow it


def test_populated_tariffs_and_legacy_booking_survive_upgrade_and_rollback(database):
    url, engine = database
    python(url, "-m", "app.db.migrate")
    assert current(url) == {HEAD}
    _step(url, "downgrade", BEFORE)
    with engine.begin() as conn:
        conn.execute(text("""
            INSERT INTO ports (id,name,code,canonical_key) VALUES (1,'Vizag','VIZAG','vizag');
            INSERT INTO vessels (id,name,imo_number,vessel_type) VALUES (1,'MV Legacy','9000003','Carrier');
            INSERT INTO vessel_calls (id,vessel_id,port_id,vessel_name,imo_number)
                VALUES (1,1,1,'MV Legacy','9000003');
            INSERT INTO pricing_ride_types
                (id,code,name,pricing_mode,supports_duration,supports_adjustments,is_active,sort_order)
                VALUES (1,'package_trip','Package','package',true,true,true,1);
            INSERT INTO pricing_vehicle_categories (id,port_id,code,name,seating_capacity,is_active)
                VALUES (1,1,'sedan','Sedan',4,true);
            INSERT INTO pricing_rules
                (id,port_id,ride_type_id,provider_type,vehicle_category_id,base_fare,is_active,is_archived,version)
                VALUES (1,1,1,'aggregators',1,1234,true,false,7);
            INSERT INTO cab_bookings (booking_id,vessel_id,vessel_call_id,pickup_address,pickup_lat,pickup_lng,
                drop_address,drop_lat,drop_lng,vehicle_type,vehicle_name,estimated_price,final_fare,distance_km,
                num_passengers,status,created_at,updated_at,quote_snapshot)
                VALUES ('OLD',1,1,'Pier',1,2,'Hotel',3,4,'AC','Sedan',1200,1500,10,1,'completed',now(),now(),
                        '{"included_hours": 4}');
            INSERT INTO supplies_products VALUES
                (1,'SN-01','Snacks','Chips','100 g',55,'https://example.invalid/photo.jpg',TRUE,'Active')
        """))
    _step(url, "upgrade", AFTER)
    with engine.begin() as conn:
        ensure_vessel_tariffs(conn)
        assert conn.execute(text("SELECT vessel_name,vessel_classification FROM vessel_calls")).one() == ('MV Legacy', None)
        assert conn.execute(text("SELECT base_fare,version,vessel_classification FROM pricing_rules")).one() == (1234,7,None)
        assert conn.execute(text("SELECT image_url,secondary_images FROM supplies_products")).one() == (
            "https://example.invalid/photo.jpg", [])
        assert conn.execute(text("SELECT estimated_price,final_fare,quote_snapshot FROM cab_bookings")).one() == (
            1200,1500,{"included_hours":4})

    def refused(reason):
        result = alembic(url, "downgrade", BEFORE)
        assert result.returncode != 0 and reason in result.stderr, result.stderr[-900:]
        assert current(url) == {AFTER}

    for table in ("vessel_calls", "pricing_rules"):
        with engine.begin() as conn:
            conn.execute(text(f"UPDATE {table} SET vessel_classification='FOREIGN_GOING'"))
        refused("Retain the schema while classified")
        with engine.begin() as conn:
            assert conn.scalar(text(f"SELECT vessel_classification FROM {table}")) == "FOREIGN_GOING"
            conn.execute(text(f"UPDATE {table} SET vessel_classification=NULL"))
    with engine.begin() as conn:
        conn.execute(text("""UPDATE supplies_products SET secondary_images='["https://example.invalid/second.jpg"]'"""))
    refused("Retain the schema while gallery")
    with engine.begin() as conn:
        conn.execute(text("UPDATE supplies_products SET secondary_images='[]'"))
        conn.execute(text("INSERT INTO supplies_media (id,private,content,thumbnail) VALUES ('img',true,'a','b')"))
    refused("Retain the schema while gallery")
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM supplies_media WHERE id='img'"))
        uid = conn.scalar(text("INSERT INTO users (email,hashed_password) VALUES ('crew@example.invalid','test') RETURNING id"))
        conn.execute(text("INSERT INTO supplies_receipts VALUES (:uid,'op','test','{}')"), {"uid":uid})
    refused("Retain the schema while gallery")
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM supplies_receipts WHERE operation='op'"))
    _step(url, "downgrade", BEFORE)
    with engine.connect() as conn:
        assert conn.scalar(text("SELECT final_fare FROM cab_bookings")) == 1500
        assert conn.scalar(text("SELECT base_fare FROM pricing_rules")) == 1234
        assert conn.scalar(text("SELECT vessel_name FROM vessel_calls")) == "MV Legacy"
        assert conn.scalar(text("SELECT image_url FROM supplies_products")) == "https://example.invalid/photo.jpg"
