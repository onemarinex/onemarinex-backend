"""Crew ordering path release checks S01, S02, S04, S05 and S09 against real PostgreSQL.

Runs in a throwaway schema with minimal ports/users tables; vessel scope is patched.
"""
import json
import os
import threading
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.api.v1 import routes_supplies as routes
from app.db.supplies_schema import _DDL
from app.services import supplies_orders as orders

CREW, OTHER, ADMIN = (SimpleNamespace(id=1, role="crew", name="Owner", crew_profile=object()),
                      SimpleNamespace(id=2, role="crew", name="Other", crew_profile=object()),
                      SimpleNamespace(id=3, role="superadmin", name="Admin", crew_profile=None))
PORTS = [SimpleNamespace(id=101, name="Vizag"), SimpleNamespace(id=102, name="Chennai")]


@pytest.fixture
def env(monkeypatch):
    url = os.environ.get("SUPPLIES_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Requires the local PostgreSQL fixture")
    schema = "supplies_crew_" + uuid4().hex
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    with engine.begin() as conn:
        conn.execute(text(f"CREATE SCHEMA {schema}"))
        conn.execute(text("CREATE TABLE ports(id integer PRIMARY KEY)"))
        conn.execute(text("CREATE TABLE users(id integer PRIMARY KEY)"))
        conn.execute(text("INSERT INTO ports VALUES (101),(102); INSERT INTO users VALUES (1),(2),(3)"))
        for ddl in _DDL.values():
            conn.execute(text(ddl))
        conn.execute(text("""ALTER TABLE supplies_products ADD COLUMN secondary_images jsonb
                             NOT NULL DEFAULT '[]'::jsonb,
                             ADD COLUMN min_qty integer NOT NULL DEFAULT 1"""))
        conn.execute(text("ALTER TABLE users ADD COLUMN mobile_number text"))
        conn.execute(text("""CREATE TABLE notifications(id serial PRIMARY KEY, title text, message text,
            port_name text, audience_type text, created_at timestamptz)"""))
        conn.execute(text("""CREATE TABLE supplies_receipts (
            user_id integer NOT NULL REFERENCES users(id), operation text NOT NULL,
            fingerprint text NOT NULL, result jsonb NOT NULL, PRIMARY KEY (user_id, operation))"""))
        conn.execute(text("ALTER TABLE supplies_orders ADD COLUMN resolution jsonb"))  # S02, as ensure_supplies_audit
        conn.execute(text("""INSERT INTO supplies_settings VALUES
            (101, '{"enabled": true, "currency": "USD", "rate": 85.0, "fee": 1.0, "emergency": 2.0}')"""))
        conn.execute(text("""INSERT INTO supplies_products
            (port_id, sku, category, name, pack_size, base_price_inr, image_url, in_stock, visibility) VALUES
            (101,'SN-01','Snacks','Crisps','80 g',85,'https://supplies.example/SN-01.svg',true,'Active'),
            (101,'NO-01','Food','Noodles','2 pack',170,'https://supplies.example/NO-01.svg',true,'Active')"""))
    monkeypatch.setattr(routes, "scope", lambda db, user, cid=None: PORTS if user is ADMIN else PORTS[:1])
    monkeypatch.setattr(routes, "strict_port_timezone", lambda db, port_id: "Asia/Kolkata")
    call = SimpleNamespace(id=5, port_id=101, vessel_name="Horizon", imo_number="9900015", agency_name="Agency")
    monkeypatch.setattr(routes, "selected_assignment_for_profile",
                        lambda db, profile, cid=None: SimpleNamespace(vessel_call=call))
    # These cases use one low-priced item; the minimum order has its own tests below.
    monkeypatch.setattr(orders, "MIN_ORDER_INR", Decimal(0))
    actor = {"user": CREW}

    def get_db():
        with Session(engine) as session:
            yield session

    api = FastAPI()
    api.include_router(routes.router, prefix="/supplies")
    api.dependency_overrides[routes.get_db] = get_db
    api.dependency_overrides[routes.get_current_user] = lambda: actor["user"]
    try:
        with TestClient(api) as client:
            yield SimpleNamespace(client=client, engine=engine, actor=actor)
    finally:
        with engine.begin() as conn:
            conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        engine.dispose()


def sql(env, query, **params):
    with env.engine.begin() as conn:
        result = conn.execute(text(query), params)
        return result.all() if result.returns_rows else None


def checkout(env, qty=None, **changes):
    port = env.client.get("/supplies").json()["ports"][0]
    qty = qty or {"SN-01": 1}
    sale = {p["sku"]: Decimal(str(p["sale"])) for p in port["products"]}
    total = sum(sale[k] * n for k, n in qty.items()) + Decimal(str(port["fee"]))
    body = dict(revision=port["revision"], items=[dict(sku=k, qty=n) for k, n in qty.items()],
                total=float(total), currency="USD", urgent=False, delivery=port["delivery"],
                operation=str(uuid4()))
    return {**body, **changes}


def place(env, body, status=200):
    response = env.client.post("/supplies/101/actions/order", json=body)
    assert response.status_code == status, response.text
    return response.json()


# S01 ---------------------------------------------------------------------------------

def test_retry_after_commit_returns_original_order_and_one_event(env):
    body = checkout(env)
    first = place(env, body)
    assert place(env, body) == first  # lost response: identical retry
    assert sql(env, "SELECT count(*) FROM supplies_orders")[0][0] == 1
    assert sql(env, "SELECT count(*) FROM supplies_order_events WHERE event='Placed'")[0][0] == 1
    assert place(env, dict(body, urgent=True), 409)  # same operation, different submission
    second = place(env, dict(body, operation=str(uuid4())))  # deliberate second purchase
    assert second["id"] != first["id"]
    assert sql(env, "SELECT count(*) FROM supplies_orders")[0][0] == 2


def test_request_retry_returns_original_request(env):
    body = dict(name="USB-C cable", qty=2, details="", instructions="", operation=str(uuid4()))
    first = env.client.post("/supplies/101/actions/request", json=body).json()
    assert env.client.post("/supplies/101/actions/request", json=body).json() == first
    assert sql(env, "SELECT count(*) FROM supplies_requests")[0][0] == 1
    assert sql(env, "SELECT count(*) FROM supplies_order_events WHERE event='Requested'")[0][0] == 1


def test_simultaneous_submissions_create_one_order(env):
    body = checkout(env)
    gate, results = threading.Barrier(2), []

    def submit():
        with Session(env.engine) as db:
            gate.wait()
            results.append(routes.mutate(101, "order", dict(body), None, db=db, user=CREW))

    threads = [threading.Thread(target=submit) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(results) == 2 and results[0] == results[1]
    assert sql(env, "SELECT count(*) FROM supplies_orders")[0][0] == 1
    assert sql(env, "SELECT count(*) FROM supplies_order_events WHERE event='Placed'")[0][0] == 1


# S04 ---------------------------------------------------------------------------------

def test_pack_change_at_same_price_requires_new_review(env):
    body = checkout(env)
    sql(env, "UPDATE supplies_products SET pack_size='40 g' WHERE sku='SN-01'")
    place(env, body, 409)
    place(env, checkout(env))


def test_offsetting_price_edits_with_unchanged_total_are_rejected(env):
    body = checkout(env, {"SN-01": 1, "NO-01": 1})
    sql(env, "UPDATE supplies_products SET base_price_inr = CASE sku WHEN 'SN-01' THEN 170 ELSE 85 END")
    assert checkout(env, {"SN-01": 1, "NO-01": 1})["total"] == body["total"]
    place(env, body, 409)
    assert sql(env, "SELECT count(*) FROM supplies_orders")[0][0] == 0


# S05 ---------------------------------------------------------------------------------

@pytest.mark.parametrize("base,round_up,multiplier,unit", [
    (Decimal("0.10"), False, 1, "0.25"), (Decimal("0.10"), True, 1, "0.25"),
    (85, False, Decimal("0.01"), "0.25"), (85, True, Decimal("0.01"), "0.25"),
    (Decimal("21.25"), False, 1, "0.25"), (Decimal("42.50"), False, 1, "0.50"),
    (Decimal("0.01"), True, 100, "25.00"), (133, True, Decimal("1.5"), "2.63"),
])
def test_positive_prices_never_round_to_zero(base, round_up, multiplier, unit):
    port = dict(currency="USD", rate=85, roundUp=round_up, multiplier=multiplier)
    assert orders.unit_price(base, port) == Decimal(unit)


def test_crew_catalog_has_no_zero_prices(env):
    sql(env, "UPDATE supplies_products SET base_price_inr=0.10")
    assert all(p["sale"] > 0 for p in env.client.get("/supplies").json()["ports"][0]["products"])
    place(env, checkout(env))


# S02 + S09 ---------------------------------------------------------------------------

def test_store_closure_keeps_owner_handover_and_lists_never_carry_codes(env):
    order_id = place(env, checkout(env))["id"]
    blocked = checkout(env)
    sql(env, """UPDATE supplies_settings SET config = config || '{"enabled": false}'""")
    state = env.client.get("/supplies")
    assert [o["id"] for o in state.json()["orders"]] == [order_id]
    assert not state.json()["ports"][0]["products"]
    assert "otp" not in state.json()["orders"][0]
    assert env.client.get("/supplies/availability").json()["openOrders"] is True
    code = env.client.get(f"/supplies/101/orders/{order_id}/code")
    assert code.headers["cache-control"] == "no-store"
    otp = code.json()["otp"]
    assert otp not in state.text
    place(env, blocked, 403)  # new orders stay disabled

    env.actor["user"] = OTHER
    assert env.client.get("/supplies").json()["orders"] == []
    assert "openOrders" not in env.client.get("/supplies/availability").json()
    assert env.client.get(f"/supplies/101/orders/{order_id}/code").status_code == 404
    assert env.client.get(f"/supplies/102/orders/{order_id}/code").status_code == 403

    env.actor["user"] = ADMIN
    assert env.client.get(f"/supplies/101/orders/{order_id}/code").status_code == 403
    assert env.client.get("/supplies?port=102").json()["orders"] == []  # no other port's history
    assert [o["id"] for o in env.client.get("/supplies?port=101").json()["orders"]] == [order_id]
    assert env.client.get("/supplies?port=101").json()["orders"][0]["otp"] == ""  # admins never get codes
    assert env.client.post("/supplies/101/actions/deliver", json=dict(id=order_id, otp=otp)).status_code == 200

    env.actor["user"] = CREW
    assert env.client.get("/supplies").json()["orders"][0]["delivered"]
    assert env.client.get(f"/supplies/101/orders/{order_id}/code").status_code == 404


# S11 (load projection) ---------------------------------------------------------------

def test_crew_catalog_drops_private_and_raw_image_references(env):
    sql(env, """UPDATE supplies_products SET image_url='http://127.0.0.1/x.png',
                secondary_images='["https://10.0.0.5/a.png", "abc123", "https://supplies.example/NO-01.svg"]'
                WHERE sku='SN-01'""")
    sql(env, "UPDATE supplies_products SET image_url='http://localhost/y.png' WHERE sku='NO-01'")
    products = {p["sku"]: p for p in env.client.get("/supplies").json()["ports"][0]["products"]}
    assert products["SN-01"]["gallery"] == ["https://supplies.example/NO-01.svg"]
    assert products["SN-01"]["image"] == "https://supplies.example/NO-01.svg"
    assert products["NO-01"]["image"] == "" and products["NO-01"]["gallery"] == []


# S09 pagination and selected-port responses ------------------------------------------

def test_order_history_pages_newest_first_with_open_handovers_kept(env):
    ids = [place(env, checkout(env))["id"] for _ in range(3)]  # oldest .. newest
    page = env.client.get("/supplies?limit=2").json()
    assert [o["id"] for o in page["orders"]] == ids[:0:-1] and page["moreOrders"] is True
    assert all("otp" not in o for o in page["orders"])
    full = env.client.get("/supplies?limit=3").json()
    assert len(full["orders"]) == 3 and full["moreOrders"] is False
    assert env.client.get("/supplies?limit=0").status_code == 422
    assert env.client.get("/supplies?limit=10001").status_code == 422
    default = env.client.get("/supplies").json()
    assert len(default["orders"]) == 3 and default["moreOrders"] is False

    # Crew: undelivered orders precede delivered ones, so a closure never pages them away.
    otp = env.client.get(f"/supplies/101/orders/{ids[2]}/code").json()["otp"]
    env.actor["user"] = ADMIN
    assert env.client.post("/supplies/101/actions/deliver", json=dict(id=ids[2], otp=otp)).status_code == 200
    admin = env.client.get("/supplies?port=101&limit=1").json()
    assert [o["id"] for o in admin["orders"]] == [ids[2]] and admin["moreOrders"] is True  # newest first
    assert admin["orders"][0]["otp"] == ""
    env.actor["user"] = CREW
    sql(env, """UPDATE supplies_settings SET config = config || '{"enabled": false}'""")
    crew = env.client.get("/supplies?limit=2").json()
    assert [o["id"] for o in crew["orders"]] == [ids[1], ids[0]] and crew["moreOrders"] is True


def test_admin_selected_port_has_no_other_port_catalog_or_history(env):
    order_id = place(env, checkout(env))["id"]
    sql(env, """INSERT INTO supplies_products
        (port_id, sku, category, name, pack_size, base_price_inr, image_url, in_stock, visibility) VALUES
        (102,'TE-01','Drinks','Tea','25 bags',120,'https://supplies.example/TE-01.svg',true,'Active')""")
    env.actor["user"] = ADMIN
    other, chosen = env.client.get("/supplies?port=102").json()["ports"]
    assert other == dict(id=101, name="Vizag", summary=True, products=[], productCount=2)
    assert [p["sku"] for p in chosen["products"]] == ["TE-01"] and "summary" not in chosen
    state = env.client.get("/supplies?port=102").json()
    assert state["orders"] == [] and order_id not in json.dumps(state)
    legacy = env.client.get("/supplies").json()  # no ?port=: every port in full (local scripts)
    assert [len(p["products"]) for p in legacy["ports"]] == [2, 1]
    assert [o["id"] for o in legacy["orders"]] == [order_id]


# Minimum quantity --------------------------------------------------------------------

def test_order_below_the_minimum_quantity_is_refused(env):
    sql(env, "UPDATE supplies_products SET min_qty=5 WHERE sku='SN-01'")
    shown = {p["sku"]: p["minQty"] for p in env.client.get("/supplies").json()["ports"][0]["products"]}
    assert shown == {"SN-01": 5, "NO-01": 1}
    refused = env.client.post("/supplies/101/actions/order", json=checkout(env, {"SN-01": 4}))
    assert refused.status_code == 422 and refused.json()["detail"] == "Crisps: the minimum order is 5."
    place(env, checkout(env, {"SN-01": 5, "NO-01": 1}))
    place(env, checkout(env, {"SN-01": 6}))  # above the minimum, no multiples needed


def test_raising_the_minimum_invalidates_an_open_cart(env):
    body = checkout(env)
    sql(env, "UPDATE supplies_products SET min_qty=2 WHERE sku='SN-01'")
    place(env, body, 409)


def test_server_paging_search_scope_and_cross_page_checkout(env):
    sql(env, """INSERT INTO supplies_products
        (port_id,sku,category,name,pack_size,base_price_inr,image_url,in_stock,visibility)
        SELECT 101,'P-' || n,'A','Pack ' || n,'100 g',85,'https://example.org/p.jpg',true,'Active'
        FROM generate_series(1,120) AS n""")
    sql(env, """INSERT INTO supplies_products
        (port_id,sku,category,name,pack_size,base_price_inr,image_url,in_stock,visibility)
        VALUES (101,'HIDE','Hidden','50% offer','1',85,'https://example.org/p.jpg',true,'Hidden'),
               (102,'FOREIGN','Another port','Private','1',85,'https://example.org/p.jpg',true,'Active')""")

    def read(**params):
        r = env.client.get("/supplies", params={"catalog_page": 0, "port": 101, **params})
        assert r.status_code == 200, r.text
        return r.json()["ports"][0]

    p = read()
    assert p["catalog"]["total"] == 122
    assert len(p["products"]) == 50
    assert p["catalog"]["categories"] == ["A", "Food", "Snacks"]
    assert read(search="cRispS")["products"][0]["sku"] == "SN-01"
    assert read(category="Food")["catalog"]["total"] == 1
    assert read(search="%")["products"] == []
    sql(env, "UPDATE supplies_products SET name='Portronics Power Bank' WHERE sku='SN-01'")
    for typed in ("Power Bank", "Powerbank", "power-bank", "POWERBANK", "power\u2011bank", " power  bank "):
        assert [x["sku"] for x in read(search=typed)["products"]] == ["SN-01"], typed
        assert read(search=typed, category="Food")["products"] == []
    for typed in ("erbank", "power bench", "Power.Bank", "(", "\\"):
        assert read(search=typed)["products"] == [], typed
    assert read(search="pack-1", catalog_page=0)["catalog"]["total"] == read(search="Pack 1")["catalog"]["total"] > 0
    assert read(search="fifty-off")["products"] == [] and read(search="-")["catalog"]["total"] > 0
    assert read(search="FOREIGN", cart="FOREIGN,HIDE")["products"] == []
    sku = p["products"][0]["sku"]
    last = read(catalog_page=999, cart=sku + ",HIDE,FOREIGN")
    assert last["catalog"]["page"] == 2
    assert len(last["catalog"]["skus"]) == 22
    assert len(last["products"]) == 23 and last["products"][-1]["sku"] == sku
    assert all("base" not in row for row in last["products"])
    items = [dict(sku=row["sku"], qty=1, revision=row["revision"]) for row in last["products"][-2:]]
    body = dict(revision=last["revision"], items=items, total=3, currency="USD",
                urgent=False, delivery=p["delivery"], operation=str(uuid4()))
    placed = place(env, body)
    sql(env, "UPDATE supplies_products SET pack_size='New size' WHERE sku=:sku", sku=sku)
    assert place(env, body) == placed
    place(env, dict(body, operation=str(uuid4())), 409)
    env.actor["user"] = ADMIN
    assert read(search="%")["products"][0]["sku"] == "HIDE"
    assert read(search="FOREIGN")["products"] == []
    assert read(catalog_page=2)["catalog"]["total"] == 123
    assert read(search="none")["productCount"] == 123


def test_auto_rate_preserves_old_orders_and_requires_cart_review(env, monkeypatch):
    from app.services import supplies_fx

    sql(env, """UPDATE supplies_settings SET config=config || '{"autoRate": true}' WHERE port_id=101""")
    original = checkout(env)
    first = place(env, original)
    pending = checkout(env)
    monkeypatch.setattr(supplies_fx, "fetch_rate", lambda today: (100, today.isoformat()))
    supplies_fx.refresh_rates(env.engine)
    assert place(env, original) == first
    place(env, pending, 409)
    fresh = checkout(env)
    assert fresh["total"] == 1.85
    place(env, fresh)
    assert sql(env, """SELECT (pricing->>'rate')::float, (snapshot->>'total')::float
                       FROM supplies_orders ORDER BY created_at""") == [(85, 2), (100, 1.85)]
    port = env.client.get("/supplies").json()["ports"][0]
    assert not {"rate", "fxStatus", "autoRate"}.intersection(port)


@pytest.mark.parametrize("currency,standard,emergency", [
    ("INR", (2.35, 0, 3.35), (0, 5.88, 6.88)),
    ("USD", (200, 0, 201), (0, 500, 501)),
])
def test_owner_starting_charges_in_either_currency(env, currency, standard, emergency):
    """200 standard, or 500 instead for emergency, on a $1.00 item at 85 INR per USD."""
    sql(env, """UPDATE supplies_settings SET config=CAST(:c AS jsonb) WHERE port_id=101""", c=json.dumps(
        dict(enabled=True, currency=currency, rate=85, fee=200, emergency=500,
             contactName="Port Desk", contactPhone="+911234567890")))
    response = env.client.get("/supplies")
    assert "Port Desk" not in response.text and "1234567890" not in response.text
    port = response.json()["ports"][0]
    entered = dict(currency="INR", fee=200, emergency=500) if currency == "INR" else None
    assert port["currency"] == "USD" and port.get("charges") == entered
    place(env, checkout(env))
    body = checkout(env)
    place(env, dict(body, urgent=True, delivery=orders.urgent_delivery({}),
                    total=float(Decimal(str(body["total"])) + Decimal(str(port["emergency"]))
                                - Decimal(str(port["fee"])))))
    placed = [row[0] for row in sql(env, "SELECT snapshot FROM supplies_orders ORDER BY created_at")]
    assert [(o["fee"], o["surcharge"], o["total"]) for o in placed] == [standard, emergency]
    assert [o.get("charges") for o in placed] == [entered and dict(entered, emergency=0), entered and dict(entered, fee=0)]
    # A later currency change never rewrites a placed order.
    sql(env, """UPDATE supplies_settings SET config=config || '{"currency": "USD", "fee": 9}'""")
    assert [o["fee"] for o in env.client.get("/supplies").json()["orders"]] == [0, standard[0]]


# Owner decision 21 Dec 2026: no vessel assignment needed ------------------------------

def test_unassigned_crew_can_request_accept_a_quote_and_order(env, monkeypatch):
    # The request is made on a vessel; the call then ends before the quote is accepted.
    asked = env.client.post("/supplies/101/actions/request", json=dict(
        name="USB-C cable", qty=1, details="1 m", instructions="Ring the gate", operation=str(uuid4()))).json()
    unassigned = SimpleNamespace(id=1, role="crew", name="Owner", crew_profile=SimpleNamespace(vessel="MV Test"))
    env.actor["user"] = unassigned
    monkeypatch.setattr(routes, "selected_assignment_for_profile", lambda db, profile, cid=None: None)

    body = checkout(env)
    placed = place(env, body)
    assert place(env, body) == placed  # retry protection works without a call
    later = env.client.post("/supplies/101/actions/request", json=dict(
        name="Adapter", qty=1, details="", instructions="Leave at gate", operation=str(uuid4()))).json()

    sql(env, "UPDATE supplies_requests SET details = details || CAST(:data AS jsonb) WHERE id=:id",
        id=asked["id"], data=json.dumps(dict(status="Quoted", quote=4, currency="USD")))
    port = env.client.get("/supplies").json()["ports"][0]
    accepted = place(env, dict(requestId=asked["id"], revision=port["revision"], total=4 + port["fee"],
                               currency="USD", urgent=False, delivery=port["delivery"], operation=str(uuid4())))

    env.actor["user"] = ADMIN
    seen = env.client.get("/supplies").json()
    rows = {o["id"]: o for o in seen["orders"]}
    assert rows[placed["id"]]["statedVessel"] == "MV Test" and "voyage" not in rows[placed["id"]]
    assert rows[accepted["id"]]["instructions"] == "Ring the gate"
    request = next(r for r in seen["requests"] if r["id"] == later["id"])
    assert request["statedVessel"] == "MV Test" and request["instructions"] == "Leave at gate"
