"""Exercise checkout against an isolated, always rolled-back local schema."""
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.services import supplies_orders as orders


@pytest.fixture
def port():
    return dict(id=101, enabled=True, currency="INR", multiplier=1.2, rate=100,
                roundUp=False, timezone="Asia/Kolkata", percent=False, fee=50,
                emergency=150, products=[dict(sku="SN-01", name="Crisps", base=85,
                                               pack="80 g", stock=True, visibility="Active", minQty=1)])


@pytest.fixture
def db():
    url = os.environ.get("SUPPLIES_TEST_POSTGRES_URL") or os.environ.get("WELFARE_INVITATION_POSTGRES_URL")
    if not url:
        pytest.skip("Requires the local PostgreSQL fixture")
    parsed = make_url(url)
    assert (parsed.get_backend_name(), parsed.host, parsed.port, parsed.username, parsed.database) == (
        "postgresql", "127.0.0.1", 55957, "fixture", "company_ops_fixture")
    assert not parsed.query
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            schema = "supplies_test_" + uuid4().hex
            conn.execute(text(f"CREATE SCHEMA {schema}"))
            conn.execute(text(f"SET LOCAL search_path TO {schema}"))
            for table, values in (("ports", "(101),(102)"), ("users", "(1),(2),(3)")):
                conn.execute(text(f"CREATE TABLE {table}(id integer PRIMARY KEY)"))
                conn.execute(text(f"INSERT INTO {table} VALUES {values}"))
            orders.install(conn)
            orders.install(conn)
            # The failed-code path must commit independently of the HTTP exception.
            # Keep such commits inside the outer test transaction.
            with Session(bind=conn, join_transaction_mode="create_savepoint") as session:
                yield session
            conn.rollback()
    finally:
        engine.dispose()


def submit(db, port, action, body, *, actor=1):
    return orders.act(db, port, actor, "Sample", actor == 3, action, body)


def checkout(**changes):
    body = dict(urgent=False, currency="INR", delivery=orders.delivery_window("Asia/Kolkata"),
                total=254, items=[dict(sku="sn-01", qty=2)])
    return {**body, **changes}


@pytest.mark.parametrize("base,up,unit", [(133, False, "2.00"), (133, True, "2.25"),
                                         (125, True, "1.88"), (100, True, "1.50")])
def test_round_before_margin(port, base, up, unit):
    port.update(currency="USD", roundUp=up, multiplier=1.5)
    assert orders.unit_price(base, port) == Decimal(unit)


def test_port_delivery_cutoff_inclusive(port, monkeypatch):
    now = datetime(2026, 12, 31, 10, 30, tzinfo=timezone.utc)
    monkeypatch.setattr(orders, "_now", lambda: now)
    assert orders.delivery_window(port["timezone"]) == "31 Dec · 18:00–20:00 IST"
    now += timedelta(microseconds=1)
    assert orders.delivery_window(port["timezone"]) == "1 Jan · 18:00–20:00 IST"
    assert orders.delivery_window("Asia/Dubai").startswith("31 Dec")


def test_price_lock_payment_and_early_delivery(db, port):
    port.update(percent=True, fee=7.5)
    order_id = submit(db, port, "order", checkout(urgent=True, delivery=orders.urgent_delivery({}), total=354))["id"]
    port.update(multiplier=100, currency="USD", fee=1, emergency=1)
    port["products"][0].update(base=5, name="Other")
    order = orders.history(db, 101, 1)["orders"][0]
    assert order["currency"] == "USD" and order["total"] == Decimal("3.54")
    assert order["items"][0]["unitPrice"] == Decimal("1.02")
    crew_order = order
    order = orders.history(db, 101, None)["orders"][0]
    assert order["total"] == 354 and order["surcharge"] == 150 and order["fee"] == 0
    assert order["items"] == [dict(name="Crisps", sku="SN-01", qty=2, price=204, unitPrice=102, pack="80 g")]
    assert order["currency"] == "INR" and not order["paid"] and not order["delivered"]
    assert orders.history(db, 101, 2)["orders"] == orders.history(db, 102, None)["orders"] == []
    assert orders.history(db, 101, None)["orders"][0]["otp"] == ""
    assert db.scalar(text("SELECT snapshot ? 'otp' FROM supplies_orders")) is False
    assert db.scalar(text("SELECT pricing->>'rate' FROM supplies_orders")) == "100"
    with pytest.raises(HTTPException) as caught:
        submit(db, {**port, "id": 102}, "deliver", dict(id=order_id, otp=crew_order["otp"]), actor=3)
    assert caught.value.status_code == 404
    submit(db, port, "deliver", dict(id=order_id, otp=crew_order["otp"]), actor=3)
    delivered = orders.history(db, 101, 1)["orders"][0]
    assert delivered["delivered"] and not delivered["paid"] and not delivered["otp"]
    submit(db, port, "pay", dict(id=order_id), actor=3)
    assert orders.history(db, 101, 1)["orders"][0]["paid"]
    assert db.execute(text("SELECT actor_id,event FROM supplies_order_events ORDER BY id")).all() == [
        (1, "Placed"), (3, "Delivered"), (3, "Paid")]


def test_codes_are_order_specific_and_budget_survives_commits(db, port, monkeypatch):
    now = datetime(2026, 12, 13, 14, tzinfo=timezone.utc)
    monkeypatch.setattr(orders, "_now", lambda: now)
    for _ in range(2):
        submit(db, port, "order", checkout())
    first, second = orders.history(db, 101, 1)["orders"]
    assert first["otp"] != second["otp"]
    submit(db, port, "pay", {"id": first["id"]}, actor=3)
    db.commit()
    for attempt in range(5):
        with pytest.raises(HTTPException) as caught:
            submit(db, port, "deliver", dict(id=first["id"], otp=second["otp"]), actor=3)
        assert caught.value.status_code == (400 if attempt < 4 else 429)
        db.rollback()
        now += timedelta(seconds=2)
    with pytest.raises(HTTPException) as caught:
        submit(db, port, "deliver", dict(id=first["id"], otp=first["otp"]), actor=3)
    assert caught.value.status_code == 429
    assert orders.history(db, 101, None)["orders"][0]["attempts"] == 5
    assert not any(o["delivered"] for o in orders.history(db, 101, None)["orders"])
    assert db.scalar(text("SELECT count(*) FROM supplies_order_events WHERE event='Code rejected'")) == 5
    now += timedelta(minutes=15)
    submit(db, port, "deliver", dict(id=first["id"], otp=first["otp"]), actor=3)
    assert orders.history(db, 101, None)["orders"][0]["delivered"]


def test_quoted_total_locked_and_accepted_once(db, port):
    req = submit(db, port, "request", dict(name="Cable", qty=3))
    assert orders.history(db, 101, 2)["requests"] == []
    assert orders.history(db, 101, 1)["orders"] == []
    submit(db, port, "quote", {**req, "quote": 299.75}, actor=3)
    port["multiplier"] = 500
    body = checkout(requestId=req["id"], items=[], total=349.75)
    with pytest.raises(HTTPException) as caught:
        submit(db, port, "order", body, actor=2)
    assert caught.value.status_code == 404
    submit(db, port, "order", body)
    with pytest.raises(HTTPException) as caught:
        submit(db, port, "order", body)
    assert caught.value.status_code == 409
    state = orders.history(db, 101, 1)
    assert state["requests"][0]["status"] == "Accepted"
    assert len(state["orders"]) == 1 and state["orders"][0]["subtotal"] == Decimal("3.00")
    assert orders.history(db, 101, None)["orders"][0]["subtotal"] == 299.75


def test_reject_stale_cart_and_unauthorized_state_changes(port):
    for body in (checkout(total=1), checkout(currency="USD"), checkout(delivery="Tomorrow"),
                 checkout(items=[dict(sku="SN-01", qty=True)]), checkout(items=[])):
        with pytest.raises(HTTPException):
            submit(None, port, "order", body)
    for field, value in (("stock", False), ("visibility", "Hidden"), ("visibility", "Discontinued")):
        product = {**port["products"][0], field: value}
        with pytest.raises(HTTPException):
            submit(None, {**port, "products": [product]}, "order", checkout())
    for actor, action in ((1, "pay"), (1, "deliver"), (2, "quote"), (3, "order")):
        with pytest.raises(HTTPException) as caught:
            submit(None, port, action, {}, actor=actor)
        assert caught.value.status_code == 403


@pytest.mark.parametrize("action,status", [("decline", "Declined"), ("unavailable", "Unavailable")])
def test_no_order_for_unavailable_or_declined_request(db, port, action, status):
    req = submit(db, port, "request", dict(name="Gloves", qty=2, details="Medium"))
    if action == "decline":
        submit(db, port, "quote", {**req, "quote": 200}, actor=3)
        with pytest.raises(HTTPException) as caught:
            submit(db, port, "decline", req, actor=2)
        assert caught.value.status_code == 404
    submit(db, port, action, req, actor=3 if action == "unavailable" else 1)
    with pytest.raises(HTTPException) as caught:
        submit(db, port, "order", checkout(requestId=req["id"], items=[], total=250))
    assert caught.value.status_code == 409
    state = orders.history(db, 101, None)
    assert state["requests"][0]["status"] == status and not state["orders"]


def test_missing_clock_does_not_fabricate_standard_delivery(port):
    with pytest.raises(HTTPException) as caught:
        submit(None, {**port, "timezone": None}, "order", checkout())
    assert caught.value.status_code == 409
