"""Supplies checkout and fulfillment for the local PostgreSQL app.

The route authenticates the actor and locks the port settings and catalog before
calling act. Never trust browser prices, account IDs or claimed payment states.
"""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_HALF_UP
import hashlib
import hmac
import json
import secrets
from types import SimpleNamespace
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException
from sqlalchemy import text

from app.core.config import settings
from app.services import attempt_limits

CENT = Decimal("0.01")
QUARTER = Decimal("0.25")
EMERGENCY_HOURS = 3  # Owner decision (22 Dec 2026)
# Owner rule (22 Dec 2026): items below this value cost more to deliver than they are worth.
MIN_ORDER_INR = Decimal(500)
CUTOFF = time(16)
STAGES = ("Packed", "Out for delivery")
REPORT_REASONS = ("Missing item", "Wrong item", "Damaged or expired", "Not delivered", "Wrong amount", "Other")


def install(conn):
    for ddl in (
        """CREATE TABLE IF NOT EXISTS supplies_requests (
            id text PRIMARY KEY, port_id integer NOT NULL REFERENCES ports(id),
            user_id integer NOT NULL REFERENCES users(id),
            details jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now()
        )""",
        """CREATE TABLE IF NOT EXISTS supplies_orders (
            id text PRIMARY KEY, port_id integer NOT NULL REFERENCES ports(id),
            user_id integer NOT NULL REFERENCES users(id),
            request_id text UNIQUE REFERENCES supplies_requests(id),
            snapshot jsonb NOT NULL, pricing jsonb NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            paid boolean NOT NULL DEFAULT false, delivered boolean NOT NULL DEFAULT false,
            otp_nonce text NOT NULL, otp_verifier text NOT NULL,
            otp_failed_attempts integer NOT NULL DEFAULT 0,
            otp_last_attempt_at timestamptz, otp_locked_until timestamptz
        )""",
        """CREATE UNIQUE INDEX IF NOT EXISTS supplies_open_delivery_code
           ON supplies_orders(otp_verifier) WHERE NOT delivered""",
        """CREATE INDEX IF NOT EXISTS supplies_orders_by_port
           ON supplies_orders(port_id, user_id, created_at)""",
        """CREATE INDEX IF NOT EXISTS supplies_requests_by_port
           ON supplies_requests(port_id, user_id, created_at)""",
        """CREATE TABLE IF NOT EXISTS supplies_order_events (
            id bigserial PRIMARY KEY, actor_id integer NOT NULL REFERENCES users(id),
            order_id text REFERENCES supplies_orders(id), request_id text REFERENCES supplies_requests(id),
            event text NOT NULL, created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            CHECK (order_id IS NOT NULL OR request_id IS NOT NULL)
        )""",
        # Mirrors ensure_supplies_audit for the local runner's direct install path.
        "ALTER TABLE supplies_orders ADD COLUMN IF NOT EXISTS resolution jsonb",
    ):
        conn.execute(text(ddl))


def _decimal(value):
    return Decimal(str(value))


def _cents(amount):
    return amount.quantize(CENT, rounding=ROUND_HALF_UP)


def unit_price(base, port):
    """INR price is base times margin. USD rounding precedes the same margin."""
    amount = _decimal(base)
    if port["currency"] == "USD":
        raw = amount / _decimal(port["rate"])
        amount = (raw * 4).to_integral_value(rounding=ROUND_CEILING) / 4 if port["roundUp"] else _cents(raw)
    # Owner policy (16 Dec 2026): a positive crew price is never below 0.25, at every port.
    return max(QUARTER, _cents(amount * _decimal(port["multiplier"])))


def _now():
    return datetime.now(timezone.utc)


def _cutoff(timezone, at):
    """16:00 port time on the delivery day of an order placed at `at`."""
    try:
        local = at.astimezone(ZoneInfo(timezone))
    except (ValueError, TypeError, ZoneInfoNotFoundError) as exc:
        raise HTTPException(409, "Configure the port time zone first.") from exc
    if local.time() > CUTOFF:
        local += timedelta(days=1)
    return local.replace(hour=CUTOFF.hour, minute=0, second=0, microsecond=0)


def delivery_window(timezone: str) -> str:
    day = _cutoff(timezone, _now())
    return f"{day.day} {day:%b} · 18:00–20:00 {day:%Z}"


def urgent_delivery(port) -> str:
    hours = port.get("emergencyHours", EMERGENCY_HOURS)
    return f"Within the next {hours} hour{'s' if hours > 1 else ''}"


def minimum_order(rate) -> Decimal:
    return _cents(MIN_ORDER_INR / _decimal(rate))


def _locked_reason(row):
    """Why the crew member can no longer cancel or edit an order, or None while they can."""
    snapshot = row["snapshot"]
    if row["resolution"] or row["delivered"]:
        return "This order is already closed."
    if snapshot["urgent"]:
        return "Emergency orders cannot be changed or cancelled."
    if row["request_id"]:
        return "Accepted special requests cannot be changed or cancelled."
    if row["paid"] or snapshot.get("stage") == STAGES[1]:
        return "This order can no longer be changed. Contact the port team."
    zone = row["pricing"].get("timezone")
    if not zone or _now() > _cutoff(zone, row["created_at"]):
        return "Orders can be changed or cancelled until 16:00 on the delivery day."
    return None


def _digest(value):
    return hmac.new(settings.SECRET_KEY.encode(), value.encode(), hashlib.sha256).hexdigest()


def _code(order_id, nonce):
    # A private per-order nonce lets the owner retrieve a code after refresh
    # without persisting plaintext or relying on the crew's cab credentials.
    value = int(_digest(f"supplies:code:{order_id}:{nonce}"), 16)
    return str(100000 + value % 900000)


def _new_verifier(db, order_id):
    for _ in range(10):
        nonce = secrets.token_hex(24)
        digest = _digest("supplies:verify:" + _code(order_id, nonce))
        # Concurrent checkouts at different ports must not share an open code.
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:digest))"), {"digest": digest})
        if not db.scalar(text("SELECT 1 FROM supplies_orders WHERE otp_verifier=:digest AND NOT delivered"),
                         {"digest": digest}):
            return nonce, digest
    raise HTTPException(503, "Unable to issue a delivery code. Please retry.")


def _event(db, actor, action, order_id=None, request_id=None):
    db.execute(text("""INSERT INTO supplies_order_events(actor_id,event,order_id,request_id)
                       VALUES (:actor,:action,:order_id,:request_id)"""),
               dict(actor=actor, action=action, order_id=order_id, request_id=request_id))


def history(db, port_id: int, user_id: int | None, limit: int | None = None):
    """A None user filter is reserved for the authorized port administrator.

    With a limit, only the newest orders are returned and "more" reports truncation.
    Crew see open handovers first so a store closure never pages them out of view.
    """
    where = " WHERE port_id=:port"
    params = {"port": port_id, "limit": None if limit is None else limit + 1}
    if user_id is not None:
        where += " AND user_id=:owner"
        params["owner"] = user_id
    newest = " ORDER BY created_at DESC, id"
    requests = [row[0] for row in db.execute(text("SELECT details FROM supplies_requests" + where + newest), params)]
    orders = []
    rows = db.execute(text("""SELECT id, user_id, request_id, created_at, pricing, snapshot, paid, delivered, otp_nonce,
                                     otp_failed_attempts, otp_locked_until, resolution FROM supplies_orders""" + where
                           + (" ORDER BY delivered OR resolution IS NOT NULL, created_at DESC, id" if user_id is not None else newest)
                           + " LIMIT :limit"), params).mappings().all()
    more = limit is not None and len(rows) > limit
    for row in rows[:limit]:
        resolution = row["resolution"]
        show_code = user_id is not None and not row["delivered"] and resolution is None
        reset = row["otp_locked_until"] and row["otp_locked_until"] <= _now()
        snapshot = dict(row["snapshot"])
        # Orders placed before 22 Dec 2026 stored the 12-hour wording.
        snapshot["delivery"] = snapshot.get("delivery", "").replace("6–8 pm", "18:00–20:00")
        rate = _decimal(row["pricing"].get("rate") or 0)
        if user_id is not None and snapshot["currency"] == "INR" and rate > 0:
            # Preserve stored legacy amounts. Use only the original rate for USD display.
            snapshot["currency"] = "USD"
            for key in ("total", "subtotal", "fee", "surcharge"):
                snapshot[key] = _cents(_decimal(snapshot[key]) / rate)
            for line in snapshot["items"]:
                for key in ("price", "unitPrice"):
                    if key in line:
                        line[key] = _cents(_decimal(line[key]) / rate)
        if user_id is not None:
            snapshot["canChange"] = _locked_reason(row) is None
        if user_id is None:
            snapshot.update(customerId=row["user_id"], createdAt=row["created_at"].isoformat(),
                            exchangeRate=rate or None)
        orders.append({
            **snapshot, "paid": row["paid"], "delivered": row["delivered"],
            "otp": _code(row["id"], row["otp_nonce"]) if show_code else "",
            "attempts": 0 if reset else row["otp_failed_attempts"],
            # Crew see only the outcome; the reason and evidence stay with Super Admin.
            **({"resolution": resolution if user_id is None else
                {k: resolution[k] for k in ("outcome", "by") if k in resolution}}
               if resolution else {}),
        })
    return {"orders": orders, "requests": requests, "more": more}


def delivery_code(db, port_id: int, user_id: int, order_id) -> str:
    """One owner's open handover code; list responses never carry codes."""
    row = db.execute(text("""SELECT id, otp_nonce FROM supplies_orders
                             WHERE id=:key AND port_id=:port AND user_id=:owner
                               AND NOT delivered AND resolution IS NULL"""),
                     {"key": _string(order_id, 32), "port": port_id, "owner": user_id}).first()
    if not row:
        raise HTTPException(404, "Order not found.")
    return _code(row.id, row.otp_nonce)


def _string(value, limit=200, required=True):
    if not isinstance(value, str) or len(value) > limit or "\x00" in value or (required and not value.strip()):
        raise HTTPException(422, "Enter a valid text value.")
    return value.strip()


def _quantity(value):
    if type(value) is not int or not 0 < value <= 2147483647:
        raise HTTPException(422, "Enter a positive whole quantity.")
    return value


def _amount(value):
    try:
        amount = _decimal(value)
        if amount.is_finite() and amount >= 0 and amount == _cents(amount):
            return amount
    except InvalidOperation:
        pass
    raise HTTPException(422, "Enter a valid amount with at most two decimal places.")


def _get_request(db, port_id, owner, key):
    row = db.execute(text("""SELECT user_id, details FROM supplies_requests
                             WHERE id=:key AND port_id=:port FOR UPDATE"""),
                     {"key": _string(key), "port": port_id}).mappings().first()
    if not row or (owner is not None and row["user_id"] != owner):
        raise HTTPException(404, "Request not found.")
    return row["details"]


def _photos(db, photos, what):
    from app.services.supplies_images import store
    if not isinstance(photos, list) or len(photos) > 5:
        raise HTTPException(422, f"Add up to 5 {what} images.")
    return [store(db, photo, True) for photo in photos]


def _link(value, what):
    from app.services.supplies_images import public_image_url
    try:
        return public_image_url(value)
    except ValueError:
        raise HTTPException(422, f"Provide a valid public HTTPS {what}.")


def _alternative(db, value):
    """The different product the port team offers: shown to this crew member before they accept."""
    if not isinstance(value, dict):
        raise HTTPException(422, "Enter a valid alternative product.")
    found = {"name": _string(value.get("name")), "details": _string(value.get("details", ""), 2000, False)}
    if value.get("url"):
        found["url"] = _link(value["url"], "alternative product link")
    if value.get("images"):
        found["images"] = _photos(db, value["images"], "alternative product")
    return found


def _change_request(db, actor, request, status, **fields):
    expected = "Pending" if status in ("Quoted", "Unavailable") else "Quoted"
    if request["status"] != expected:
        raise HTTPException(409, "This request has changed. Refresh to continue.")
    updated = dict(request, status=status, **fields)
    db.execute(text("UPDATE supplies_requests SET details=CAST(:data AS jsonb) WHERE id=:id"),
               {"data": json.dumps(updated), "id": request["id"]})
    _event(db, actor, status, request_id=request["id"])


def _cart(port, items):
    if not isinstance(items, list) or not items:
        raise HTTPException(422, "A cart must contain items.")
    catalog = {p["sku"]: p for p in port["products"]}
    lines, seen = [], set()
    for item in items:
        if not isinstance(item, dict):
            raise HTTPException(422, "Invalid cart line.")
        sku = _string(item.get("sku"), 64)
        if not sku.isascii():
            raise HTTPException(422, "Invalid product code.")
        sku = sku.upper()
        qty = _quantity(item.get("qty"))
        product = catalog.get(sku)
        if not product or not product["stock"] or product["visibility"] != "Active":
            raise HTTPException(409, "An item is unavailable. Refresh the catalog.")
        if qty < product["minQty"]:
            raise HTTPException(422, f"{product['name']}: the minimum order is {product['minQty']}.")
        if sku in seen:
            raise HTTPException(422, "Duplicate cart item.")
        seen.add(sku)
        unit = unit_price(product["base"], port)
        lines.append({"name": product["name"], "sku": sku, "pack": product["pack"],
                      "qty": qty, "unitPrice": unit, "price": unit * qty})
    return lines


def _order_row(db, port_id, key, owner=None):
    row = db.execute(text("""SELECT * FROM supplies_orders WHERE id=:key AND port_id=:port FOR UPDATE"""),
                     {"key": _string(key), "port": port_id}).mappings().first()
    if not row or (owner is not None and row["user_id"] != owner):
        raise HTTPException(404, "Order not found.")
    return row


def _save_snapshot(db, row, **fields):
    db.execute(text("UPDATE supplies_orders SET snapshot=CAST(:data AS jsonb) WHERE id=:key"),
               dict(data=json.dumps({**row["snapshot"], **fields}), key=row["id"]))


def _order(db, port, actor, customer, body, editing=False):
    """Place an order, or replace the items of one the crew member may still change."""
    urgent = body.get("urgent")
    if type(urgent) is not bool:
        raise HTTPException(422, "Select a delivery option.")
    currency = port["currency"]
    request_id = body.get("requestId")
    row = None
    if editing:
        row = _order_row(db, port["id"], body.get("id"), actor)
        locked = _locked_reason(row)
        if locked:
            raise HTTPException(409, locked)
        if urgent or request_id is not None:
            raise HTTPException(422, "Only the items of this order can be changed.")
    if request_id is not None:
        request_id = _string(request_id)
        request = _get_request(db, port["id"], actor, request_id)
        if body.get("items") or request["status"] != "Quoted" or request["currency"] != currency:
            raise HTTPException(409, "This quote is not available for checkout.")
        # Crew whose call has ended may still accept a quote made during it.
        if request.get("voyage") and port.get("voyage") and request["voyage"]["call"] != port["voyage"]["call"]:
            raise HTTPException(409, "This request belongs to a different vessel call.")
        # A quote covers the requested quantity as a whole. Never add markup again.
        name = request.get("alternative", {}).get("name") or request["name"]
        lines = [{"name": name, "qty": request["qty"], "price": _amount(request["quote"])}]
    else:
        lines = _cart(port, body.get("items"))
    if any(item["price"] <= 0 for item in lines):
        raise HTTPException(409, "An item has no price. Refresh the catalog.")
    subtotal = sum(item["price"] for item in lines)
    minimum = _decimal(port.get("minOrder") or 0)
    # The port team prices a special request itself, delivery cost included.
    if request_id is None and subtotal < minimum:
        raise HTTPException(422, f"The minimum order value is ${minimum} (₹{MIN_ORDER_INR}), excluding delivery.")
    fee = _decimal(port["fee"])
    if port["percent"]:
        fee = _cents(subtotal * fee / 100)
    # Owner rule (22 Dec 2026): the emergency fee replaces the delivery fee.
    fee, surcharge = (Decimal(0), _decimal(port["emergency"])) if urgent else (fee, Decimal(0))
    total = subtotal + fee + surcharge
    delivery = urgent_delivery(port) if urgent else delivery_window(port["timezone"])
    if (body.get("currency") != currency or _amount(body.get("total")) != total
            or body.get("delivery") != delivery):
        raise HTTPException(409, "Prices or delivery changed. Review your cart again.")
    order_id = row["id"] if editing else "HP" + secrets.token_hex(8).upper()
    snapshot = dict(id=order_id, portId=port["id"], customer=customer, urgent=urgent, delivery=delivery,
                    items=lines, currency=currency, subtotal=subtotal, fee=fee, surcharge=surcharge, total=total)
    if port.get("charges"):
        # The INR amounts these USD charges came from, for the receipt.
        entered = port["charges"]
        snapshot["charges"] = dict(entered, emergency=entered["emergency"] if urgent else 0,
                                   fee=0 if urgent else entered["fee"])
    if port.get("voyage"):
        snapshot["voyage"] = port["voyage"]
    elif "statedVessel" in port:
        snapshot["statedVessel"] = port["statedVessel"]
    if request_id:
        snapshot["requestId"] = request_id
        snapshot["requirements"] = request.get("details", "")
        snapshot["instructions"] = request.get("instructions", "")
    pricing = {k: port[k] for k in ("rate", "roundUp", "multiplier", "fee", "percent", "emergency", "timezone")}
    if editing:
        # Who and where stay as first placed. A packed order must be packed again, so the stage goes.
        kept = {k: v for k, v in row["snapshot"].items() if k in ("customer", "voyage", "statedVessel", "reports")}
        for key in ("voyage", "statedVessel"):
            snapshot.pop(key, None)
        db.execute(text("""UPDATE supplies_orders SET snapshot=CAST(:snapshot AS jsonb),
                           pricing=CAST(:pricing AS jsonb) WHERE id=:id"""),
                   dict(id=order_id, snapshot=json.dumps({**snapshot, **kept, "edited": _now().isoformat()}, default=float),
                        pricing=json.dumps(pricing, default=str)))
        _event(db, actor, "Edited", order_id)
        return {"id": order_id}
    nonce, verifier = _new_verifier(db, order_id)
    db.execute(text("""INSERT INTO supplies_orders
                      (id,port_id,user_id,request_id,snapshot,pricing,otp_nonce,otp_verifier)
                      VALUES (:id,:port,:owner,:request,CAST(:snapshot AS jsonb),CAST(:pricing AS jsonb),:nonce,:digest)"""),
               dict(id=order_id, port=port["id"], owner=actor, request=request_id,
                    snapshot=json.dumps(snapshot, default=float), pricing=json.dumps(pricing, default=str),
                    nonce=nonce, digest=verifier))
    if request_id is not None:
        _change_request(db, actor, request, "Accepted", orderId=order_id)
    _event(db, actor, "Placed", order_id, request_id)
    return {"id": order_id}


def _fulfill(db, port_id, actor, action, body):
    key = _string(body.get("id"))
    row = db.execute(text("""SELECT paid, delivered, otp_verifier, otp_failed_attempts,
                                    otp_last_attempt_at, otp_locked_until, resolution
                             FROM supplies_orders WHERE id=:key AND port_id=:port FOR UPDATE"""),
                     {"key": key, "port": port_id}).mappings().first()
    if not row:
        raise HTTPException(404, "Order not found.")
    if row["resolution"]:
        raise HTTPException(409, "This order was resolved by Super Admin.")
    if action == "resolve":
        return _resolve(db, key, row, actor, body)
    if action == "pay":
        if not row["paid"]:
            db.execute(text("UPDATE supplies_orders SET paid=true WHERE id=:key"), {"key": key})
            _event(db, actor, "Paid", key)
        return
    if row["delivered"]:
        raise HTTPException(409, "Order already delivered.")
    clock = _now()
    state = SimpleNamespace(**row)
    attempt_limits.assert_attempt_allowed(state, now=clock)
    supplied = _string(body.get("otp"), 32)
    if not hmac.compare_digest(_digest("supplies:verify:" + supplied), row["otp_verifier"]):
        locked = attempt_limits.record_failure(state, now=clock)
        db.execute(text("""UPDATE supplies_orders SET otp_failed_attempts=:count, otp_last_attempt_at=:last,
                                 otp_locked_until=:until WHERE id=:key"""),
                   dict(key=key, count=state.otp_failed_attempts, last=clock, until=state.otp_locked_until))
        _event(db, actor, "Code rejected", key)
        # Persist the shared attempt budget even though this action returns an error.
        db.commit()
        if locked:
            raise attempt_limits.locked_out_error()
        raise HTTPException(400, "Incorrect delivery code.")
    db.execute(text("""UPDATE supplies_orders SET delivered=true, otp_failed_attempts=0,
                       otp_locked_until=NULL, otp_last_attempt_at=:last WHERE id=:key"""),
               {"last": clock, "key": key})
    _event(db, actor, "Delivered", key)


def _cancel(db, port_id, owner, body):
    row = _order_row(db, port_id, body.get("id"), owner)
    locked = _locked_reason(row)
    if locked:
        raise HTTPException(409, locked)
    resolution = dict(outcome="cancelled", by="crew", reason="Cancelled by the crew member", evidence="",
                      previous="Unpaid, awaiting delivery", actor=owner, at=_now().isoformat(), refund="none")
    db.execute(text("UPDATE supplies_orders SET resolution=CAST(:data AS jsonb) WHERE id=:key"),
               dict(data=json.dumps(resolution), key=row["id"]))
    _event(db, owner, "Cancelled by crew", row["id"])
    return {"id": row["id"]}


def _report(db, port_id, actor, body, reply):
    """A problem with one order, kept apart from trip reports. One open report at a time."""
    row = _order_row(db, port_id, body.get("id"), None if reply else actor)
    reports = list(row["snapshot"].get("reports", []))
    waiting = bool(reports) and "reply" not in reports[-1]
    if waiting != reply:
        raise HTTPException(409, "There is no open report on this order." if reply
                            else "Your last report is still open. The port team will reply here.")
    if reply:
        reports[-1] = dict(reports[-1], reply=_string(body.get("reply"), 1000), repliedAt=_now().isoformat())
    else:
        if body.get("reason") not in REPORT_REASONS:
            raise HTTPException(422, "Choose what went wrong.")
        reports.append(dict(reason=body["reason"], details=_string(body.get("details"), 1000),
                            at=_now().isoformat()))
    _save_snapshot(db, row, reports=reports)
    _event(db, actor, "Report answered" if reply else "Problem reported", row["id"])
    return {"id": row["id"]}


def _stage(db, port_id, actor, body):
    row = _order_row(db, port_id, body.get("id"))
    stage, current = body.get("stage"), row["snapshot"].get("stage")
    if stage not in STAGES:
        raise HTTPException(422, "Choose Packed or Out for delivery.")
    if row["resolution"] or row["delivered"] or (current and STAGES.index(stage) <= STAGES.index(current)):
        raise HTTPException(409, "This order has already moved on. Refresh to continue.")
    _save_snapshot(db, row, stage=stage)
    _event(db, actor, stage, row["id"])
    return {"id": row["id"]}


def _resolve(db, key, row, actor, body):
    """S02 (founder decision 17 Dec 2026): Super Admin closes an order the code cannot.

    Never automatic: only this explicit action changes the outcome. No refund is issued.
    """
    outcome = body.get("outcome")
    if outcome not in ("delivered", "cancelled"):
        raise HTTPException(422, "Choose delivered or cancelled.")
    if row["delivered"]:
        raise HTTPException(409, "Order already delivered.")
    reason = _string(body.get("reason"), 1000)
    if len(reason) < 10:
        raise HTTPException(422, "Give a reason of at least 10 characters.")
    evidence = _string(body.get("evidence", ""), 500, required=outcome == "delivered")
    if outcome == "delivered" and body.get("verified") is not True:
        raise HTTPException(422, "Confirm that delivery was independently verified.")
    previous = ("Paid" if row["paid"] else "Unpaid") + ", awaiting delivery"
    resolution = dict(outcome=outcome, reason=reason, evidence=evidence, previous=previous,
                      actor=actor, at=_now().isoformat(), refund="none")
    db.execute(text("""UPDATE supplies_orders SET resolution=CAST(:data AS jsonb),
                       delivered=(:outcome = 'delivered') WHERE id=:key"""),
               dict(data=json.dumps(resolution), outcome=outcome, key=key))
    _event(db, actor, "Delivered without code" if outcome == "delivered" else "Cancelled", key)
    return dict(order=key, outcome=outcome, previous=previous, reason=reason[:200],
                evidence=evidence[:200])


ADMIN_ACTIONS = ("quote", "unavailable", "pay", "deliver", "resolve", "stage", "reply")
CREW_ACTIONS = ("order", "request", "decline", "edit", "cancel", "report")
# Closing the store must not trap crew in an order they already placed.
AFTER_ORDER = ("cancel", "report")


def act(db, port: dict, user_id: int, customer: str, admin: bool, action: str, body: dict) -> dict:
    if not isinstance(body, dict):
        raise HTTPException(422, "Invalid payload.")
    if action not in (ADMIN_ACTIONS if admin else CREW_ACTIONS):
        raise HTTPException(403, "Action not permitted.")
    if not admin and not port["enabled"] and action not in AFTER_ORDER:
        raise HTTPException(403, "Supplies unavailable at this port.")
    port_id = port["id"]
    if action in ("order", "edit"):
        return _order(db, port, user_id, customer, body, action == "edit")
    if action == "cancel":
        return _cancel(db, port_id, user_id, body)
    if action in ("report", "reply"):
        return _report(db, port_id, user_id, body, action == "reply")
    if action == "stage":
        return _stage(db, port_id, user_id, body)
    if action == "request":
        key = "R" + secrets.token_hex(8).upper()
        details = dict(id=key, portId=port_id, customer=customer, name=_string(body.get("name")),
                       qty=_quantity(body.get("qty")), details=_string(body.get("details", ""), 2000, False),
                       status="Pending")
        if port.get("voyage"):
            details["voyage"] = port["voyage"]
        elif "statedVessel" in port:
            details["statedVessel"] = port["statedVessel"]
        details["instructions"] = _string(body.get("instructions", ""), 2000, False)
        if body.get("referenceUrl"):
            details["referenceUrl"] = _link(body["referenceUrl"], "product reference")
        # `referenceImage` is what a page opened before 22 Dec 2026 still sends.
        photos = body.get("referenceImages") or [body[k] for k in ("referenceImage",) if body.get(k)]
        if photos:
            details["referenceImages"] = _photos(db, photos, "reference")
        db.execute(text("""INSERT INTO supplies_requests(id,port_id,user_id,details)
                           VALUES (:key,:port,:owner,CAST(:data AS jsonb))"""),
                   {"key": key, "port": port_id, "owner": user_id, "data": json.dumps(details)})
        _event(db, user_id, "Requested", request_id=key)
        return {"id": key}
    if action in ("deliver", "pay", "resolve"):
        return _fulfill(db, port_id, user_id, action, body) or {}
    else:
        request = _get_request(db, port_id, None if admin else user_id, body.get("id"))
        # The port team's explanation: an alternative brand or model, or why it is unavailable.
        note = {"note": _string(body["note"], 1000, False)} if admin and body.get("note") else {}
        if action == "quote":
            amount = _amount(body.get("quote"))
            if not 0 < amount <= Decimal("99999999.99"):
                raise HTTPException(422, "Quote must be positive and within the supported range.")
            if body.get("alternative"):
                note["alternative"] = _alternative(db, body["alternative"])
            _change_request(db, user_id, request, "Quoted", quote=float(amount), currency=port["currency"], **note)
        else:
            _change_request(db, user_id, request, "Declined" if action == "decline" else "Unavailable", **note)
    return {}
