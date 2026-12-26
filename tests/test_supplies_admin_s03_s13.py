"""S03, S06, S07, S12, S13: stale admin edits are refused and every change is audited.

Runs the real routes against the throwaway PostgreSQL database that hp_pytest
creates (DATABASE_URL). Two Super Admins act through independent sessions.
"""
import json
import os
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import openpyxl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import make_url

from app.api.v1 import routes_supplies as routes
from test_empty_database_build import databases  # noqa: F401  (guarded empty-DB fixture)
from test_supplies_migration_postgres import database  # noqa: F401
from scripts import import_supplies as catalog

ROOT = Path(__file__).resolve().parents[2]
TEMPLATES = (ROOT / "fx-frontend/public/HeyPorts-Products.xlsx",
             ROOT / "output/Supplies/Share/HeyPorts-Product-Catalog.xlsx")
IMAGE = "https://example.com/crisps.jpg"


@pytest.fixture
def env(monkeypatch):
    url = os.environ.get("DATABASE_URL", "")
    if not url.startswith("postgresql") or make_url(url).host != "127.0.0.1":
        pytest.skip("Requires the local PostgreSQL fixture")
    from app.db.session import SessionLocal, engine
    with engine.begin() as conn:
        routes.install(conn)
        tag = uuid4().hex[:8]
        pid = conn.scalar(text("""INSERT INTO ports(name,code,canonical_key,is_active)
            VALUES (:n,:n,:n,true) RETURNING id"""), {"n": "s03port" + tag})
        admins = [conn.scalar(text("""INSERT INTO users(email,hashed_password,role,name)
            VALUES (:e,'x','superadmin',:e) RETURNING id"""), {"e": f"a{i}{tag}@example.test"}) for i in (1, 2)]
        crew = conn.scalar(text("""INSERT INTO users(email,hashed_password,role) VALUES (:e,'x','crew')
            RETURNING id"""), {"e": f"c{tag}@example.test"})
    monkeypatch.setattr(routes, "strict_port_timezone", lambda *_a, **_k: "Asia/Kolkata")
    clients = []
    for uid in admins:
        api = FastAPI()
        api.include_router(routes.router, prefix="/s")
        api.dependency_overrides[routes.get_current_user] = (
            lambda uid=uid: SimpleNamespace(role="superadmin", id=uid, name="Admin", crew_profile=None))
        clients.append(TestClient(api))
    yield SimpleNamespace(pid=pid, a=clients[0], b=clients[1], admins=admins, crew=crew, engine=engine,
                          Session=SessionLocal)
    with engine.begin() as conn:
        for table in ("supplies_admin_events", "supplies_order_events", "supplies_requests",
                      "supplies_products", "supplies_settings"):
            conn.execute(text(f"DELETE FROM {table} WHERE port_id=:pid" if table != "supplies_order_events"
                              else "DELETE FROM supplies_order_events WHERE actor_id = ANY(:ids)"),
                         {"pid": pid, "ids": admins + [crew]})
        conn.execute(text("DELETE FROM users WHERE id = ANY(:ids)"), {"ids": admins + [crew]})
        conn.execute(text("DELETE FROM ports WHERE id=:pid"), {"pid": pid})


def port_state(client, pid):
    response = client.get("/s", params={"port": pid})
    assert response.status_code == 200, response.text
    return next(p for p in response.json()["ports"] if p["id"] == pid)


def settings_body(port, **changes):
    keys = ("enabled", "welfare", "currency", "rate", "roundUp", "multiplier", "fee", "percent",
            "emergency", "whatsapp")
    return dict({k: port[k] for k in keys}, revision=port["settingsRevision"], **changes)


def product(port_id, sku="SN-01", **changes):
    return dict(dict(sku=sku, category="Snacks", name="Sea salt crisps", pack="80 g", base=85, image=IMAGE,
                     stock=True, visibility="Active", isNew=True), **changes)


def events(env):
    with env.engine.connect() as conn:
        return [dict(r) for r in conn.execute(text("""SELECT actor_id, port_id, action, outcome, summary, created_at
            FROM supplies_admin_events WHERE port_id=:pid ORDER BY id"""), {"pid": env.pid}).mappings()]


def workbook(rows):
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Products"
    sheet.append(catalog.HEADERS)
    for row in rows:
        sheet.append(row)
    out = BytesIO()
    book.save(out)
    return out.getvalue()


def upload(client, pid, raw, apply):
    return client.post(f"/s/{pid}/import", params={"apply": str(apply).lower()},
                       files={"file": ("p.xlsx", raw, "application/octet-stream")})


def test_s03_stale_quote_rejected_and_crew_never_sees_wrong_amount(env):
    a_view = port_state(env.a, env.pid)
    with env.engine.begin() as conn:
        conn.execute(text("""INSERT INTO supplies_requests(id,port_id,user_id,details)
            VALUES ('RS03',:pid,:crew,CAST(:d AS jsonb))"""), dict(pid=env.pid, crew=env.crew, d=json.dumps(
            dict(id="RS03", portId=env.pid, customer="Crew", name="Charger", qty=1, details="", status="Pending"))))
    # Admin B changes pricing while Admin A is typing a quote.
    b_view = port_state(env.b, env.pid)
    assert env.b.post(f"/s/{env.pid}/actions/settings", json=settings_body(b_view, rate=90)).status_code == 200
    quote = dict(id="RS03", quote=300, currency=a_view["currency"])
    for body in (quote, dict(quote, settingsRevision=a_view["settingsRevision"])):
        refused = env.a.post(f"/s/{env.pid}/actions/quote", json=body)
        assert refused.status_code == 409 and "changed elsewhere" in refused.json()["detail"]
    with env.engine.connect() as conn:
        stored = conn.scalar(text("SELECT details FROM supplies_requests WHERE id='RS03'"))
    assert stored["status"] == "Pending" and "quote" not in stored
    fresh = port_state(env.a, env.pid)
    accepted = env.a.post(f"/s/{env.pid}/actions/quote",
                          json=dict(quote, currency=fresh["currency"], settingsRevision=fresh["settingsRevision"]))
    assert accepted.status_code == 200, accepted.text
    with env.engine.connect() as conn:
        stored = conn.scalar(text("SELECT details FROM supplies_requests WHERE id='RS03'"))
    assert (stored["status"], stored["quote"], stored["currency"]) == ("Quoted", 300, fresh["currency"])


def test_s07_two_tabs_cannot_reverse_switch_or_price(env):
    tab1, tab2 = port_state(env.a, env.pid), port_state(env.b, env.pid)
    assert env.a.post(f"/s/{env.pid}/actions/settings", json=settings_body(tab1, welfare=True)).status_code == 200
    for body in (settings_body(tab2, multiplier=2), {k: v for k, v in settings_body(tab2).items() if k != "revision"}):
        stale = env.b.post(f"/s/{env.pid}/actions/settings", json=body)
        assert stale.status_code == 409 and "changed elsewhere" in stale.json()["detail"]
    current = port_state(env.b, env.pid)
    assert current["welfare"] is True and current["multiplier"] == 1

    assert env.a.post(f"/s/{env.pid}/actions/product", json=product(env.pid)).status_code == 200
    seen1 = port_state(env.a, env.pid)["products"][0]
    seen2 = port_state(env.b, env.pid)["products"][0]
    edit = dict(seen1, base=120, isNew=False)
    assert env.a.post(f"/s/{env.pid}/actions/product", json=edit).status_code == 200
    toggle = dict(seen2, stock=False, isNew=False)  # tab 2 still shows the old price
    stale = env.b.post(f"/s/{env.pid}/actions/product", json=toggle)
    assert stale.status_code == 409 and "changed elsewhere" in stale.json()["detail"]
    assert env.b.post(f"/s/{env.pid}/actions/product",
                      json={k: v for k, v in toggle.items() if k != "revision"}).status_code == 409
    row = port_state(env.b, env.pid)["products"][0]
    assert float(row["base"]) == 120 and row["stock"] is True
    fresh = env.b.post(f"/s/{env.pid}/actions/product", json=dict(row, stock=False, isNew=False))
    assert fresh.status_code == 200
    row = port_state(env.a, env.pid)["products"][0]
    assert float(row["base"]) == 120 and row["stock"] is False


def test_s06_preview_bound_to_file_port_and_catalog(env):
    pid = env.pid
    assert env.a.post(f"/s/{pid}/actions/product", json=product(pid)).status_code == 200
    raw = workbook([(pid, "SN-01", "Snacks", "Sea salt crisps", "80 g", 99, IMAGE, "In stock", "Active", 1),
                    (pid, "PC-01", "Care", "Toothpaste", "100 g", 110, IMAGE, "In stock", "Active", 1)])
    assert upload(env.a, pid, raw, True).status_code == 409  # never previewed
    assert upload(env.a, pid, raw, False).json() == {"new": 1, "updated": 1, "unchanged": 0}
    other = workbook([(pid, "SN-01", "Snacks", "Sea salt crisps", "80 g", 1, IMAGE, "In stock", "Active", 1)])
    assert upload(env.a, pid, other, True).status_code == 409  # a different file
    # Admin B edits the matching SKU between preview and apply.
    seen = port_state(env.b, pid)["products"][0]
    assert env.b.post(f"/s/{pid}/actions/product", json=dict(seen, base=150, isNew=False)).status_code == 200
    stale = upload(env.a, pid, raw, True)
    assert stale.status_code == 409 and "Preview the workbook again" in stale.json()["detail"]
    products = {p["sku"]: p for p in port_state(env.a, pid)["products"]}
    assert set(products) == {"SN-01"} and float(products["SN-01"]["base"]) == 150
    assert upload(env.a, pid, raw, False).json() == {"new": 1, "updated": 1, "unchanged": 0}
    assert upload(env.b, pid, raw, True).status_code == 409  # bound to the operator who previewed
    assert upload(env.a, pid, raw, True).json() == {"new": 1, "updated": 1, "unchanged": 0}
    products = {p["sku"]: p for p in port_state(env.a, pid)["products"]}
    assert float(products["SN-01"]["base"]) == 99 and "PC-01" in products


def test_s12_audit_is_durable_bounded_and_private(env):
    pid = env.pid
    view = port_state(env.a, pid)
    assert env.a.post(f"/s/{pid}/actions/settings",
                      json=settings_body(view, enabled=True, rate=90, whatsapp="+919876543210")).status_code == 200
    assert env.a.post(f"/s/{pid}/actions/settings", json=settings_body(view, rate=95)).status_code == 409
    assert env.a.post(f"/s/{pid}/actions/product", json=product(pid)).status_code == 200
    row = port_state(env.a, pid)["products"][0]
    assert env.a.post(f"/s/{pid}/actions/product", json=dict(row, stock=False, isNew=False)).status_code == 200
    raw = workbook([(pid, "PC-01", "Care", "Toothpaste", "100 g", 110, IMAGE, "In stock", "Active", 1)])
    upload(env.a, pid, raw, False)
    assert upload(env.a, pid, raw, True).status_code == 200
    assert env.a.post(f"/s/{pid}/actions/copy", json={"source": pid}).status_code == 422
    # A fresh engine stands in for a restart: everything is in PostgreSQL.
    env.engine.dispose()
    log = events(env)
    assert [(e["action"], e["outcome"]) for e in log] == [
        ("settings", "applied"), ("settings", "rejected 409"), ("product", "applied"), ("product", "applied"),
        ("import", "previewed"), ("import", "applied"), ("copy", "rejected 422")]
    assert {e["actor_id"] for e in log} == {env.admins[0]} and {e["port_id"] for e in log} == {pid}
    assert all(e["created_at"] for e in log)
    assert log[0]["summary"]["changed"] == {"enabled": [False, True], "rate": [85, 90], "whatsapp": "changed"}
    assert log[3]["summary"] == {"sku": "SN-01", "new": False, "changed": {"stock": [True, False]}}
    assert log[5]["summary"]["new"] == 1 and len(log[5]["summary"]["file"]) == 64
    dump = json.dumps([e["summary"] for e in log])
    assert "9876543210" not in dump and "Toothpaste" not in dump and len(dump) < 7 * 2000


def test_minimum_quantity_import_edit_and_old_workbooks(env):
    def send(rows, headers=catalog.HEADERS):
        book = openpyxl.load_workbook(BytesIO(workbook(rows)))
        if headers != catalog.HEADERS:
            book["Products"].delete_cols(10)
        raw = BytesIO()
        book.save(raw)
        preview = upload(env.a, env.pid, raw.getvalue(), False)
        return preview if preview.status_code != 200 else upload(env.a, env.pid, raw.getvalue(), True)

    def minimums():
        return {p["sku"]: p["minQty"] for p in port_state(env.a, env.pid)["products"]}

    def line(sku, *minimum):
        return [env.pid, sku, "Snacks", "Crisps", "80 g", 85, IMAGE, "In stock", "Active", *minimum]

    assert send([line("SN-01", 5), line("SN-02", 1)]).json() == {"new": 2, "updated": 0, "unchanged": 0}
    assert minimums() == {"SN-01": 5, "SN-02": 1}
    for bad in (0, -1, 2.5, "five", 10000, None):
        refused = send([line("SN-01", bad)])
        assert refused.status_code == 422 and "Row 2" in refused.json()["detail"], bad
    # The earlier nine-column workbook keeps existing minimums; new products get 1.
    assert send([line("SN-01"), line("SN-03")], catalog.HEADERS[:-1]).json() == {
        "new": 1, "updated": 0, "unchanged": 1}
    assert minimums() == {"SN-01": 5, "SN-02": 1, "SN-03": 1}

    def save(**changes):
        shown = next(p for p in port_state(env.a, env.pid)["products"] if p["sku"] == "SN-01")
        return env.a.post(f"/s/{env.pid}/actions/product", json=dict(shown, isNew=False, **changes))

    assert save(minQty=0).status_code == 422
    assert save(minQty=8).status_code == 200
    assert minimums()["SN-01"] == 8
    assert events(env)[-1]["summary"]["changed"] == {"minQty": ["5", "8"]} or \
        events(env)[-1]["summary"]["changed"] == {"minQty": [5, 8]}


@pytest.mark.parametrize("path", TEMPLATES)
def test_s13_single_canonical_template_previews(path):
    if not all(p.exists() for p in TEMPLATES):
        pytest.skip("Workbooks live beside the frontend checkout")
    assert TEMPLATES[0].read_bytes() == TEMPLATES[1].read_bytes()
    book = openpyxl.load_workbook(path)
    products, examples = book["Products"], book["Examples"]
    assert tuple(c.value for c in products[1]) == catalog.HEADERS == tuple(c.value for c in examples[1])
    assert not any(any(v is not None for v in row) for row in products.iter_rows(min_row=2, values_only=True))
    rows = [r for r in examples.iter_rows(min_row=2, values_only=True) if any(v is not None for v in r)]
    assert rows and len({r[0] for r in rows}) == 1
    for row in rows:
        products.append(row)
    filled = BytesIO()
    book.save(filled)
    filled.seek(0)
    assert len(catalog.read(filled)) == len(rows)


def test_s12_audit_migration_refuses_to_drop_records(request):
    if not os.environ.get("EMPTY_DB_BUILD_ADMIN_URL"):
        pytest.skip("Requires the guarded empty-database fixture")
    from test_empty_database_build import alembic, current, python
    url, engine = request.getfixturevalue("database")
    python(url, "-m", "app.db.migrate")
    assert current(url) == {"e3a5c7d9f1b2"}
    with engine.begin() as conn:
        pid = conn.scalar(text("INSERT INTO ports (name,code,canonical_key) VALUES ('P','P','p') RETURNING id"))
        uid = conn.scalar(text("INSERT INTO users (email,hashed_password) VALUES ('a@example.invalid','x') RETURNING id"))
        conn.execute(text("INSERT INTO port_class_pricing(port_id,active,changed_by) VALUES (:pid,false,:uid)"),
                     dict(uid=uid, pid=pid))
    refused = alembic(url, "downgrade", "f7b9d1e3a5c7")
    assert refused.returncode != 0 and "class pricing decision" in refused.stderr
    with engine.begin() as conn:
        assert conn.scalar(text("SELECT count(*) FROM port_class_pricing")) == 1
        conn.execute(text("DELETE FROM port_class_pricing"))
    assert alembic(url, "downgrade", "f7b9d1e3a5c7").returncode == 0
    assert current(url) == {"f7b9d1e3a5c7"}
    with engine.begin() as conn:
        conn.execute(text("""INSERT INTO supplies_admin_events(actor_id,port_id,action,outcome)
                             VALUES (:uid,:pid,'settings','applied')"""), dict(uid=uid, pid=pid))
    refused = alembic(url, "downgrade", "e5a7c9d1f3b5")
    assert refused.returncode != 0 and "Retain the schema while Supplies audit" in refused.stderr
    assert current(url) == {"f7b9d1e3a5c7"}
    with engine.begin() as conn:
        assert conn.scalar(text("SELECT count(*) FROM supplies_admin_events")) == 1
        conn.execute(text("DELETE FROM supplies_admin_events"))
    assert alembic(url, "downgrade", "e5a7c9d1f3b5").returncode == 0
    assert alembic(url, "upgrade", "head").returncode == 0
    with engine.connect() as conn:
        assert conn.scalar(text("SELECT to_regclass('supplies_admin_events') IS NOT NULL"))


def test_frankfurter_override_fallback_and_checkout_revisions(env, monkeypatch):
    from datetime import datetime, timezone
    import httpx
    from app.services import supplies_fx as fx

    path = f"/s/{env.pid}/actions/settings"
    def view():
        return port_state(env.a, env.pid)

    def save(**changes):
        return env.a.post(path, json=settings_body(view(), **changes))

    def expire():
        with env.engine.begin() as c:
            c.execute(text("""UPDATE supplies_settings SET config=config #- '{_fx,checkedAt}'
                              WHERE port_id=:id"""), {"id": env.pid})

    today = datetime.now(timezone.utc).date().isoformat()
    calls = []
    def quote(day):
        calls.append(day)
        return 92.2356, today

    monkeypatch.setattr(fx, "fetch_rate", quote)
    assert save(rate=85, multiplier=1.2, fee=2).status_code == 200
    fx.refresh_rates(env.engine)
    assert not calls
    assert save(autoRate=True, rate=91).status_code == 422
    assert save(autoRate=True).status_code == 200
    before = view()
    fx.refresh_rates(env.engine)
    fx.refresh_rates(env.engine)
    assert len(calls) == 1
    updated = view()
    assert updated["fxStatus"]["asOf"] == today
    assert updated["rate"] == 92.2356
    assert updated["multiplier"] == 1.2 and updated["fee"] == 2
    assert updated["settingsRevision"] != before["settingsRevision"]
    assert env.a.post(path, json=settings_body(before, rate=87)).status_code == 409
    assert save(rate=83).status_code == 422
    assert save(_fx={}).status_code == 422
    assert save(welfare=True).status_code == 200
    assert view()["fxStatus"] == updated["fxStatus"]

    def timeout(day):
        raise httpx.ReadTimeout("offline")

    monkeypatch.setattr(fx, "fetch_rate", timeout)
    expire()
    prior = view()
    fx.refresh_rates(env.engine)
    failed = view()
    assert failed["fxStatus"]["failed"] and failed["rate"] == 92.2356
    assert failed["fxStatus"]["updatedAt"] == updated["fxStatus"]["updatedAt"]
    assert routes.revision(prior) == routes.revision(failed)

    def override_during_request(day):
        assert save(autoRate=False, rate=88).status_code == 200
        return quote(day)

    expire()
    monkeypatch.setattr(fx, "fetch_rate", override_during_request)
    fx.refresh_rates(env.engine)
    assert view()["rate"] == 88 and view()["fxStatus"] is None


def test_charge_currency_contact_and_starting_values(env):
    path = f"/s/{env.pid}/actions/settings"

    def save(**changes):
        return env.a.post(path, json=settings_body(port_state(env.a, env.pid), **changes))

    def stored():
        with env.engine.connect() as c:
            return c.scalar(text("SELECT config FROM supplies_settings WHERE port_id=:id"), {"id": env.pid})

    with env.engine.begin() as c:
        c.execute(text("DELETE FROM supplies_settings WHERE port_id=:id"), {"id": env.pid})
    new = port_state(env.a, env.pid)
    assert (new["chargeCurrency"], new["fee"], new["emergency"], new["multiplier"]) == ("INR", 200, 500, 1)
    assert save().status_code == 200
    # Same keys as the previous release, so an API rollback can still read them.
    assert stored()["currency"] == "INR" and not {"chargeCurrency", "contactName", "contactPhone"} & stored().keys()

    body = settings_body(port_state(env.a, env.pid), chargeCurrency="USD")
    del body["fee"]
    assert env.a.post(path, json=body).status_code == 422
    assert save(chargeCurrency="USD", fee=2.35, emergency=5.88).status_code == 200
    # A page from the previous release does not know the charge currency and must not reset it.
    assert save(chargeCurrency="INR", fee=200, emergency=500).status_code == 200
    assert save(multiplier=1.5).status_code == 200
    view = port_state(env.a, env.pid)
    assert (view["chargeCurrency"], view["fee"], view["emergency"], view["currency"]) == ("INR", 200, 500, "USD")

    assert save(contactPhone="call me").status_code == 422
    assert save(contactName="Port Desk", contactPhone="+911234567890").status_code == 200
    view = port_state(env.a, env.pid)
    assert (view["contactName"], view["contactPhone"]) == ("Port Desk", "+911234567890")
    with env.engine.connect() as c:
        log = c.scalar(text("SELECT string_agg(summary::text, '') FROM supplies_admin_events WHERE port_id=:id"),
                       {"id": env.pid})
    assert '"contactPhone": "changed"' in log and "1234567890" not in log and "Port Desk" not in log


def test_out_of_stock_product_may_have_no_image(env):
    from scripts import import_supplies as catalog
    row = [env.pid, "NO-IMG", "Snacks", "Plain crisps", "80 g", 85, None, "Out of stock", "Active", 1]
    record = catalog.parse_values(row, uploads=False)
    assert record[6] == "" and record[7] is False
    for changes in ({7: "In stock"}, {5: None}, {6: "http://127.0.0.1/x.png"}):
        with pytest.raises(ValueError):
            catalog.parse_values([changes.get(i, v) for i, v in enumerate(row)], uploads=False)
    with env.engine.begin() as c:
        c.execute(catalog.UPSERT, dict(zip(catalog.FIELDS, record)))

    def save(**changes):
        shown = next(p for p in port_state(env.a, env.pid)["products"] if p["sku"] == "NO-IMG")
        return env.a.post(f"/s/{env.pid}/actions/product", json=dict(shown, isNew=False, **changes))

    assert save(stock=True).status_code == 422
    assert save(visibility="Hidden").status_code == 200  # still editable without an image
    assert save(stock=True, gallery=[IMAGE]).status_code == 200


def test_welfare_settings_are_one_switch_shared_with_supplies(env, monkeypatch):
    from app.api.v1 import routes_welfare_visits as welfare
    from app.core.config import settings

    api = FastAPI()
    api.include_router(welfare.settings_router, prefix="/w")
    api.dependency_overrides[routes.get_current_user] = lambda: SimpleNamespace(role="superadmin", id=env.admins[0])
    client, path = TestClient(api), f"/w/port-settings/{env.pid}"
    monkeypatch.setattr(settings, "WELFARE_VISITS_ENABLED", False)
    assert client.get(path).json() == {"port_id": env.pid, "directory": False, "qr_attendance": True, "qr_supported": False}
    with env.Session() as db:
        assert routes.welfare_qr_enabled(db, env.pid)  # on until Super Admin turns the port off
    assert client.put(path, json={"directory": True, "qr_attendance": False}).json()["directory"] is True
    with env.Session() as db:
        assert not routes.welfare_qr_enabled(db, env.pid)
    assert client.put(path, json={"directory": True, "qr_attendance": True}).status_code == 409
    assert port_state(env.a, env.pid)["welfare"] is True
    monkeypatch.setattr(settings, "WELFARE_VISITS_ENABLED", True)
    assert client.put(path, json={"directory": False, "qr_attendance": True}).json()["qr_attendance"] is True
    with env.Session() as db:
        assert routes.welfare_qr_enabled(db, env.pid) and not routes.welfare_enabled(db, env.pid)
        assert "welfareQr" not in routes.usd_settings({"welfareQr": True})
    # A Supplies save must leave both welfare switches as they are.
    port = port_state(env.a, env.pid)
    body = {k: v for k, v in settings_body(port, rate=90).items() if k != "welfare"}
    assert env.a.post(f"/s/{env.pid}/actions/settings", json=body).status_code == 200
    assert client.get(path).json()["qr_attendance"] is True
    assert events(env)[-2]["summary"]["changed"] == {"welfare": [True, False], "welfareQr": [False, True]}
