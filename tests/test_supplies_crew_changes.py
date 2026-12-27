"""Rules from the owner's Supplies testing document (22 Dec 2026), against real PostgreSQL."""
import asyncio
import base64
from datetime import datetime, timezone
from decimal import Decimal
from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from PIL import Image

from app.api.v1 import routes_supplies as routes
from app.db.supplies_enhancements import ensure_supplies_enhancements
from app.services import supplies_images as images, supplies_notices as notices, supplies_orders as orders
from test_supplies_s01_s14_crew import ADMIN, CREW, OTHER, checkout, env, place, sql  # noqa: F401

MORNING = datetime(2026, 12, 22, 4, 0, tzinfo=timezone.utc)  # 09:30 in Vizag
AT_CUTOFF = datetime(2026, 12, 22, 10, 30, tzinfo=timezone.utc)  # 16:00
AFTER = datetime(2026, 12, 22, 10, 31, tzinfo=timezone.utc)


def act(env, action, user=CREW, status=200, **body):
    env.actor["user"] = user
    response = env.client.post(f"/supplies/101/actions/{action}", json=body)
    env.actor["user"] = CREW
    assert response.status_code == status, response.text
    return response.json()


def code(env, key, status=200):
    response = env.client.get(f"/supplies/101/orders/{key}/code")
    assert response.status_code == status, response.text
    return response.json().get("otp")


def quote(env, key, status=200, **more):
    env.actor["user"] = ADMIN
    port = next(p for p in env.client.get("/supplies", params={"port": 101}).json()["ports"] if p["id"] == 101)
    return act(env, "quote", ADMIN, status, id=key, quote=4, currency=port["currency"],
               settingsRevision=port["settingsRevision"], **more)


def mine(env, key):
    return next(o for o in env.client.get("/supplies").json()["orders"] if o["id"] == key)


@pytest.fixture
def clock(monkeypatch):
    now = {"at": MORNING}
    monkeypatch.setattr(orders, "_now", lambda: now["at"])
    return now


def ordered(env, **changes):
    key = place(env, checkout(env, **changes))["id"]
    sql(env, "UPDATE supplies_orders SET created_at=:at WHERE id=:id", at=orders._now(), id=key)
    return key


def urgent(env):
    port = env.client.get("/supplies").json()["ports"][0]
    body = checkout(env)
    return dict(body, urgent=True, delivery=port["urgentDelivery"],
                total=float(Decimal(str(body["total"])) - Decimal(str(port["fee"])) + Decimal(str(port["emergency"]))))


def test_minimum_order_value_excludes_delivery(env, monkeypatch):
    monkeypatch.setattr(orders, "MIN_ORDER_INR", Decimal(500))
    port = env.client.get("/supplies").json()["ports"][0]
    assert (port["minOrder"], port["minOrderInr"]) == (5.88, 500)  # 500 / 85
    refused = env.client.post("/supplies/101/actions/order", json=checkout(env, {"SN-01": 5}))
    assert refused.status_code == 422 and "minimum order value" in refused.json()["detail"]
    assert sql(env, "SELECT count(*) FROM supplies_orders")[0][0] == 0
    place(env, checkout(env, {"SN-01": 6}))


def test_emergency_fee_replaces_delivery_and_promises_hours(env):
    assert env.client.get("/supplies").json()["ports"][0]["urgentDelivery"] == "Within the next 3 hours"
    sql(env, """UPDATE supplies_settings SET config=config || '{"emergencyHours": 5}'""")
    order = mine(env, place(env, urgent(env))["id"])
    assert (order["fee"], order["surcharge"], order["total"]) == (0, 2, 3)
    assert order["delivery"] == "Within the next 5 hours" and not order["canChange"]


def test_cancel_until_1600_on_the_delivery_day(env, clock):
    first, second = ordered(env), ordered(env)
    clock["at"] = AT_CUTOFF
    act(env, "cancel", OTHER, 404, id=first)
    act(env, "cancel", id=first)
    order = mine(env, first)
    assert order["resolution"] == {"outcome": "cancelled", "by": "crew"} and not order["canChange"]
    code(env, first, 404)
    act(env, "cancel", status=409, id=first)
    clock["at"] = AFTER
    assert not mine(env, second)["canChange"]
    assert "16:00" in act(env, "cancel", status=409, id=second)["detail"]
    # Placed after 16:00, so it is for tomorrow and can change until 16:00 tomorrow.
    assert mine(env, ordered(env))["canChange"]


def test_no_cancel_for_emergency_paid_leaving_or_special_request(env, clock):
    act(env, "cancel", status=409, id=place(env, urgent(env))["id"])
    paid, leaving, packed = ordered(env), ordered(env), ordered(env)
    act(env, "pay", ADMIN, id=paid)
    act(env, "stage", ADMIN, id=packed, stage="Packed")
    act(env, "stage", ADMIN, id=leaving, stage="Out for delivery")
    act(env, "cancel", status=409, id=paid)
    act(env, "cancel", status=409, id=leaving)
    act(env, "cancel", id=packed)
    act(env, "stage", ADMIN, 409, id=leaving, stage="Packed")
    act(env, "stage", ADMIN, 409, id=packed, stage="Out for delivery")
    act(env, "stage", status=403, id=paid, stage="Packed")

    act(env, "request", name="Cable", qty=1, details="", instructions="", operation=str(uuid4()))
    key = env.client.get("/supplies").json()["requests"][0]["id"]
    quote(env, key)
    port = env.client.get("/supplies").json()["ports"][0]
    accepted = place(env, dict(checkout(env), requestId=key, items=[], total=4 + port["fee"]))["id"]
    act(env, "cancel", status=409, id=accepted)


def test_edit_replaces_items_and_keeps_the_order(env, clock):
    key = ordered(env)
    before = code(env, key)
    act(env, "stage", ADMIN, id=key, stage="Packed")
    body = checkout(env, {"SN-01": 2, "NO-01": 1})
    act(env, "edit", OTHER, 404, **dict(body, id=key))
    assert act(env, "edit", **dict(body, id=key)) == act(env, "edit", **dict(body, id=key)) == {"id": key}
    order = mine(env, key)
    assert [(i["sku"], i["qty"]) for i in order["items"]] == [("SN-01", 2), ("NO-01", 1)]
    assert order["total"] == 5 and code(env, key) == before and order["edited"] and "stage" not in order
    assert sql(env, "SELECT count(*) FROM supplies_orders")[0][0] == 1
    assert sql(env, "SELECT count(*) FROM supplies_order_events WHERE event='Edited'")[0][0] == 1
    stale = dict(body, id=key, operation=str(uuid4()), revision="old")
    act(env, "edit", status=409, **stale)
    clock["at"] = AFTER
    late = checkout(env)
    assert "16:00" in act(env, "edit", status=409, **dict(late, id=key))["detail"]


def test_order_report_reaches_admin_and_reply_reaches_crew(env):
    key = place(env, checkout(env))["id"]
    act(env, "report", OTHER, 404, id=key, reason="Missing item", details="No crisps")
    act(env, "report", status=422, id=key, reason="Bad driver", details="x")
    act(env, "report", id=key, reason="Missing item", details="No crisps")
    act(env, "report", status=409, id=key, reason="Other", details="Again")
    sql(env, "UPDATE supplies_settings SET config=config || '{\"enabled\": false}'")
    act(env, "reply", ADMIN, id=key, reply="Bringing it at 18:00")
    act(env, "reply", ADMIN, 409, id=key, reply="Twice")
    act(env, "report", id=key, reason="Not delivered", details="Still waiting")  # store closed, order still mine
    reports = sql(env, "SELECT snapshot->'reports' FROM supplies_orders")[0][0]
    assert [(r["reason"], r.get("reply")) for r in reports] == [
        ("Missing item", "Bringing it at 18:00"), ("Not delivered", None)]


def test_request_takes_five_images_and_an_admin_note(env):
    with env.engine.begin() as conn:
        ensure_supplies_enhancements(conn)
    raw = BytesIO()
    Image.new("RGB", (8, 8), "navy").save(raw, "PNG")
    photo = base64.b64encode(raw.getvalue()).decode()

    def ask(status=200, **more):
        return act(env, "request", status=status, name="Cable", qty=1, details="", instructions="",
                   operation=str(uuid4()), **more)

    ask(422, referenceImages=[photo] * 6)
    ask(referenceImages=[photo] * 5)
    request = env.client.get("/supplies").json()["requests"][0]
    assert len(request["referenceImages"]) == 5
    act(env, "unavailable", ADMIN, id=request["id"], note="Try the braided 2 m cable")
    request = env.client.get("/supplies").json()["requests"][0]
    assert (request["status"], request["note"]) == ("Unavailable", "Try the braided 2 m cable")


def test_sort_orders_the_catalogue(env):
    sql(env, """INSERT INTO supplies_products
        (port_id,sku,category,name,pack_size,base_price_inr,image_url,in_stock,visibility) VALUES
        (101,'A','Snacks','Rice','1 kg',300,'',false,'Active'),
        (101,'B','Snacks','Oil','2 x 175 ml',30,'https://x.example/b.png',true,'Active'),
        (101,'C','Snacks','Hidden','1 kg',1,'',false,'Hidden')""")

    def skus(**params):
        response = env.client.get("/supplies", params=dict(port_id=101, catalog_page=0, **params))
        assert response.status_code == 200, response.text
        return [p["sku"] for p in response.json()["ports"][0]["products"]]

    assert skus(sort="price_asc") == ["B", "SN-01", "NO-01", "A"]
    assert skus(sort="price_desc") == ["A", "NO-01", "SN-01", "B"]
    assert skus(sort="nonsense; DROP") == skus()


def test_notices_are_private_and_whatsapp_needs_a_template(env, clock, monkeypatch):
    sent = []
    monkeypatch.setattr(notices.whatsapp, "send_whatsapp_template", lambda *a: sent.append(a))
    sql(env, "UPDATE users SET mobile_number='+15550001111' WHERE id=1")
    first = ordered(env)
    assert sent == []  # no approved template configured
    monkeypatch.setattr(notices.settings, "WHATSAPP_SUPPLIES_TEMPLATE", "heyports_supplies_update")
    key = ordered(env)
    act(env, "stage", ADMIN, id=key, stage="Packed")
    act(env, "stage", ADMIN, id=key, stage="Out for delivery")
    act(env, "stage", ADMIN, 409, id=key, stage="Out for delivery")  # a second press sends nothing
    otp = code(env, key)
    act(env, "deliver", ADMIN, id=key, otp=otp)
    act(env, "deliver", ADMIN, 409, id=key, otp=otp)
    window = "22 Dec · 18:00–20:00 IST"
    assert sent == [("+15550001111", "heyports_supplies_update", [key, status, window])
                    for status in ("Out for delivery", "Delivered")]
    rows = sql(env, "SELECT title, port_name, audience_type FROM notifications ORDER BY id")
    assert [r[0] for r in rows] == ["Order confirmed", "Order confirmed", "Packed", "Out for delivery", "Order delivered"]
    assert {r[1:] for r in rows} == {("supplies:user:1", "crew_member")}
    body = checkout(env)
    place(env, body), place(env, body)  # a retry does not notify twice
    assert len(sent) == 2 and first

    # Special requests: a quote and "unavailable" are sent; asking, accepting, declining and cancelling are not.
    sent.clear()
    offered, refused, turned_down = (ask(env, name) for name in ("Cable", "Radio", "Lamp"))
    assert sent == []
    quote(env, offered), quote(env, offered, 409), quote(env, turned_down)
    act(env, "unavailable", ADMIN, id=refused, note="Discontinued")
    act(env, "unavailable", ADMIN, 409, id=refused, note="Discontinued")
    act(env, "decline", id=turned_down)
    port = env.client.get("/supplies").json()["ports"][0]
    accepted = place(env, dict(checkout(env), requestId=offered, items=[], total=4 + port["fee"]))["id"]
    act(env, "stage", ADMIN, id=accepted, stage="Packed")
    act(env, "stage", ADMIN, id=accepted, stage="Out for delivery")
    act(env, "deliver", ADMIN, id=accepted, otp=code(env, accepted))
    act(env, "cancel", id=ordered(env))
    assert [m[2] for m in sent] == [
        [offered, "Quote ready", "Cable"], [turned_down, "Quote ready", "Lamp"], [refused, "Unavailable", "Radio"],
        [accepted, "Out for delivery", window], [accepted, "Delivered", window]]


def ask(env, name, **more):
    return act(env, "request", name=name, qty=1, details="", instructions="", operation=str(uuid4()), **more)["id"]


def test_crew_review_the_exact_alternative_before_it_is_ordered(env, clock):
    with env.engine.begin() as conn:
        ensure_supplies_enhancements(conn)
    raw = BytesIO()
    Image.new("RGB", (40, 40), "grey").save(raw, "PNG")
    photo = base64.b64encode(raw.getvalue()).decode()
    taken, declined = ask(env, "Orange phone", referenceImages=[photo]), ask(env, "Orange phone")
    offer = {"name": "Grey phone", "details": "256 GB, grey", "url": "https://example.com/grey", "images": [photo]}
    for bad in ({"name": ""}, "text", dict(offer, url="http://example.com"), dict(offer, url="javascript:alert(1)"),
                dict(offer, images=[photo] * 6), dict(offer, images=["nonsense"])):
        quote(env, taken, 422, alternative=bad)
    quote(env, taken, alternative=offer), quote(env, declined, alternative=offer)
    seen = next(r for r in env.client.get("/supplies").json()["requests"] if r["id"] == taken)
    assert {k: seen["alternative"][k] for k in ("name", "details", "url")} == {k: offer[k] for k in ("name", "details", "url")}
    assert seen["name"] == "Orange phone"
    path = "/supplies/references/"
    for key in (seen["alternative"]["images"][0], seen["referenceImages"][0]):
        for user, status in ((CREW, 200), (ADMIN, 200), (OTHER, 404)):
            env.actor["user"] = user
            assert env.client.get(path + key).status_code == status
        env.actor["user"] = CREW
    act(env, "decline", id=declined)
    assert sql(env, "SELECT count(*) FROM supplies_orders")[0][0] == 0
    port = env.client.get("/supplies").json()["ports"][0]
    body = dict(checkout(env), items=[], total=4 + port["fee"])
    act(env, "order", status=409, **dict(body, requestId=declined, operation=str(uuid4())))
    assert mine(env, place(env, dict(body, requestId=taken))["id"])["items"][0]["name"] == "Grey phone"


def test_thumbnail_reads_only_the_owners_photo_store(monkeypatch):
    raw, asked = BytesIO(), []
    Image.new("RGB", (900, 900), "white").save(raw, "JPEG")

    def answer(request):
        asked.append(str(request.url))
        return httpx.Response(200, content=raw.getvalue())

    real = httpx.AsyncClient
    monkeypatch.setattr(images.httpx, "AsyncClient",
                        lambda **k: real(transport=httpx.MockTransport(answer), **k))
    monkeypatch.setattr(images, "_thumbnails", {})
    name = "ab" + "0" * 62 + ".jpg"
    small = asyncio.run(images.catalog_thumbnail("supply-images-1", name))
    assert Image.open(BytesIO(small)).size == (320, 320)
    asyncio.run(images.catalog_thumbnail("supply-images-1", name))  # served from memory
    assert asked == [f"{images.CATALOG_HOST}/supply-images-1/originals/ab/{name}"]
    for folder, bad in (("..", name), ("supply-images-1", "../../etc.jpg"), ("supply-images-1", name + "?x"),
                        ("other", name)):
        assert asyncio.run(images.catalog_thumbnail(folder, bad)) is None
    assert len(asked) == 1


def test_bell_shows_personal_notices_to_their_owner_only(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from sqlalchemy.pool import StaticPool
    from app.api.v1 import routes_notifications as bell
    from app.db.models.notification import Notification
    monkeypatch.setattr(bell, "_recipient_context", lambda db, user: ("Vizag", None, [], [], None))
    engine = create_engine("sqlite://", poolclass=StaticPool)
    Notification.__table__.create(engine)
    with engine.begin() as conn:  # only named by the hidden-SOS condition
        conn.exec_driver_sql("CREATE TABLE crew_sos_requests(id integer, user_id integer, vessel_call_id integer)")
    with Session(engine) as db:
        db.add_all([Notification(title="Mine", message="x", audience_type=notices.AUDIENCE,
                                 port_name=notices.recipient_key(1)),
                    Notification(title="Eleven", message="x", audience_type=notices.AUDIENCE,
                                 port_name=notices.recipient_key(11))])
        db.commit()
        seen = [[n.title for n in bell._visible_notifications_query(db, SimpleNamespace(
            id=i, role="crew", crew_profile=None, agent_profile=None)).all()] for i in (1, 2, 11)]
    assert seen == [["Mine"], [], ["Eleven"]]
