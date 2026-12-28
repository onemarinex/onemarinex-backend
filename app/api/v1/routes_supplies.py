"""Authenticated Supplies endpoints behind the opt-in release flag."""
import json
import hashlib
import re
from decimal import Decimal
from io import BytesIO
from typing import Literal, Optional
from zipfile import BadZipFile, ZipFile

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, UploadFile, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.api.v1.routes_auth import get_current_user
from app.api.v1.routes_crew import booking_port_for
from app.api.v1.routes_ports import require_crew_port
from app.db.models.port import Port
from app.db.session import get_db
from app.services import historical_context
from app.services.historical_context import selected_assignment_for_profile
from app.services.port_time import strict_port_timezone
from app.services import supplies_audit as audit, supplies_notices as notices, supplies_orders as orders, supplies_images
from scripts import import_supplies as catalog

router = APIRouter()


def require_admin(user=Depends(get_current_user)):
    if user.role != "superadmin":
        raise HTTPException(403, "Supplies is restricted to Super Admin.")


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    enabled: bool = False
    # Both welfare switches are set in Port Management > Welfare Settings.
    welfare: bool = False
    # Owner, 26 Dec 2026: on at every port unless Super Admin turns that port off.
    welfareQr: bool = True
    # Fixed delivery charges are entered in this currency. Crew always pay in USD.
    chargeCurrency: Literal["INR", "USD"] = "INR"
    autoRate: bool = False
    rate: float = Field(default=85, ge=0.01, le=100000)
    roundUp: bool = False
    multiplier: float = Field(default=1, ge=0.01, le=100)
    # Owner decision (21 Dec 2026): starting charges for a port with no saved settings.
    fee: float = Field(default=200, ge=0, le=1000000)
    percent: bool = False
    emergency: float = Field(default=500, ge=0, le=1000000)
    # The latest an emergency order arrives. Owner decision (22 Dec 2026): 3 hours unless a port sets its own.
    emergencyHours: int = Field(default=orders.EMERGENCY_HOURS, ge=1, le=72)
    whatsapp: str = Field(default="", pattern=r"^(?:\+?[0-9]{8,15})?$")
    # Who fulfils orders at this port. Super Admin only; never sent to crew.
    contactName: str = Field(default="", max_length=120)
    contactPhone: str = Field(default="", pattern=r"^(?:\+?[0-9]{8,15})?$")


def install(conn):
    from app.db.supplies_schema import ensure_supplies_schema
    from app.db.supplies_enhancements import ensure_supplies_enhancements
    ensure_supplies_schema(conn)
    ensure_supplies_enhancements(conn)
    from app.services.supplies_audit import ensure_supplies_audit
    ensure_supplies_audit(conn)


def port_flags(db, pid):
    config = db.scalar(text("SELECT config FROM supplies_settings WHERE port_id=:pid"), {"pid": pid}) or {}
    return {"enabled": config.get("enabled") is True, "welfare": config.get("welfare") is True}


def welfare_enabled(db, pid):
    return port_flags(db, pid)["welfare"]


def welfare_qr_enabled(db, pid):
    config = db.scalar(text("SELECT config FROM supplies_settings WHERE port_id=:pid"), {"pid": pid}) or {}
    return config.get("welfareQr", True) is True


def crew_assignment(db, profile, crew_assignment_id=None):
    """The current vessel assignment, or None for crew who have none.

    A saved selection that has ended is ignored, unless another assignment is current.
    """
    try:
        return selected_assignment_for_profile(db, profile, crew_assignment_id)
    except ValueError as exc:
        if historical_context.eligible_assignments_for_profile(db, profile):
            raise HTTPException(409, str(exc))
        return None


def scope(db, user, crew_assignment_id=None):
    if user.role == "superadmin":
        return db.query(Port).filter(Port.is_active.is_(True)).order_by(Port.id).all()
    if user.role != "crew" or user.crew_profile is None:
        raise HTTPException(403, "Crew or Super Admin access required.")
    profile = user.crew_profile
    assignment = crew_assignment(db, profile, crew_assignment_id)
    if assignment is None:
        # Owner decision (21 Dec 2026): Supplies and Welfare need no vessel assignment. Use the port Home shows.
        last = historical_context.last_assignment_for_profile(db, profile)
        return [require_crew_port(db, port_value=historical_context.port_without_current_call(profile, last))]
    call = assignment.vessel_call
    if call.port_id:
        return [require_crew_port(db, port_id=call.port_id)]
    return [require_crew_port(db, port_value=booking_port_for(profile, call, assignment))]


def selected(db, user, pid, crew_assignment_id=None):
    port = next((p for p in scope(db, user, crew_assignment_id) if p.id == pid), None)
    if port is None:
        raise HTTPException(403, "This port is outside your current access.")
    db.execute(text("SELECT pg_advisory_xact_lock(71236, :pid)"), {"pid": pid})
    return port


def port_settings(config):
    """Settings as Super Admin entered them. Stored `currency` is the charge currency."""
    config = dict(config or {})
    config.pop("_fx", None)
    if "currency" in config:
        config["chargeCurrency"] = config.pop("currency")
    return Settings(**config).model_dump()


def usd_settings(config):
    """Checkout view: every amount in USD, without the internal contact."""
    values = port_settings(config)
    del values["contactName"], values["contactPhone"], values["welfareQr"]
    if values.pop("chargeCurrency") == "INR":
        for key in ("emergency", "fee"):
            if key == "fee" and values["percent"]:
                continue
            values[key] = float(orders._cents(Decimal(str(values[key])) / Decimal(str(values["rate"]))))
    values["currency"] = "USD"
    return values


def _public_image(value):
    try:
        supplies_images.catalog_image(value, True)
        return True
    except ValueError:
        return False


CATALOG_PAGE = 50
SORTS = {
    "price_asc": "base_price_inr, name, sku",
    "price_desc": "base_price_inr DESC, name, sku",
    "name": "name, sku",
}
SEPARATORS = "[ \t\u00a0_\u2010-\u2015-]"  # spaces, underscores and every dash


def search_pattern(search):
    """Matches the letters whatever spaces or dashes sit between them, from the start of a word:
    "Powerbank" finds "Power Bank", but "pen" does not find "soap enriched".
    The website's fallback in src/supplies/search.ts follows the same rule."""
    letters = re.sub(SEPARATORS, "", search.lower())
    return "(^|[^[:alnum:]])" + f"{SEPARATORS}*".join(map(re.escape, letters)) if letters else ""


def products_for(db, pid, *, skus=None, active=False, search="", category="", page=None, sort=""):
    # Bind search literally. In particular, % and _ are product text, not wildcards.
    where = "port_id=:pid"
    args = dict(pid=pid)
    if active:
        where += " AND visibility='Active'"
    if skus is not None:
        if not skus:
            return []
        where += " AND sku=ANY(:skus)"
        args["skus"] = skus
    if search:
        words = "lower(concat_ws(' ',sku,name,category,pack_size))"
        match = f"strpos({words},lower(:search)) > 0"
        args["search"] = search
        joined = search_pattern(search)
        if joined:
            match = f"({match} OR {words} ~ :joined)"
            args["joined"] = joined
        where += f" AND {match}"
    if category:
        where += " AND category=:category"
        args["category"] = category
    tail = ""
    if page is not None:
        count = db.scalar(text(f"SELECT count(*) FROM supplies_products WHERE {where}"), args)
        current = min(page, max(0, (count - 1) // CATALOG_PAGE))
        tail = " LIMIT :size OFFSET :offset"
        args.update(size=CATALOG_PAGE, offset=current * CATALOG_PAGE)
    products = [dict(row) for row in db.execute(text(f"""
        SELECT sku, category, name, pack_size AS pack, base_price_inr AS base,
               image_url AS image, secondary_images AS gallery, in_stock AS stock, visibility,
               min_qty AS "minQty"
        FROM supplies_products WHERE {where} ORDER BY {SORTS.get(sort, "category, name, sku")} {tail}
    """), args).mappings()]
    for product in products:
        # Legacy rows may hold private-network URLs or raw keys; only public references reach crew.
        product["gallery"] = [v for v in dict.fromkeys([product["image"], *product["gallery"]])
                              if _public_image(v)]
        product["image"] = product["gallery"][0] if product["gallery"] else ""
    if page is None:
        return products
    return products, dict(page=current, total=count, size=CATALOG_PAGE)


def load(db, port, *, skus=None, admin=False):
    config = db.scalar(text("SELECT config FROM supplies_settings WHERE port_id=:pid"), {"pid": port.id})
    tz = strict_port_timezone(db, port_id=port.id)
    entered = port_settings(config)
    values = dict(entered, currency="USD") if admin else usd_settings(config)
    if not admin and entered["chargeCurrency"] == "INR":
        # Show crew the amounts Super Admin entered beside the USD they pay.
        values["charges"] = dict(currency="INR", emergency=entered["emergency"],
                                 fee=None if entered["percent"] else entered["fee"])
    if not admin:
        values["minOrder"] = float(orders.minimum_order(entered["rate"]))
        values["minOrderInr"] = float(orders.MIN_ORDER_INR)
        values["urgentDelivery"] = orders.urgent_delivery(entered)
    products = products_for(db, port.id, skus=skus)
    return dict(values, fxStatus=(config or {}).get("_fx"), id=port.id, name=port.name, timezone=tz, products=products,
                delivery=orders.delivery_window(tz) if tz else "")


@router.get("/availability")
def availability(response: Response, crew_assignment_id: Optional[int] = None,
                 db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Resolve the Home entry without loading prices, products or order history."""
    response.headers["Cache-Control"] = "no-store"
    if user.role != "crew":
        raise HTTPException(403, "Crew access required.")
    try:
        port, = scope(db, user, crew_assignment_id)
    except HTTPException as exc:
        if exc.status_code not in (403, 404, 409, 422):
            raise
        return {"enabled": False, "welfare": False, "portId": 0}
    flags = port_flags(db, port.id)
    if not flags["enabled"] and db.scalar(text(
            "SELECT 1 FROM supplies_orders WHERE user_id=:user AND port_id=:pid AND NOT delivered LIMIT 1"),
            dict(user=user.id, pid=port.id)) == 1:
        flags["openOrders"] = True
    return {**flags, "portId": port.id}


ORDER_PAGE = 50


def revision(data):
    # A successful check at the same rate must not invalidate a reviewed cart.
    if isinstance(data, dict) and "fxStatus" in data:
        data = {k: v for k, v in data.items() if k != "fxStatus"}
    return hashlib.sha256(json.dumps(data, default=str, sort_keys=True).encode()).hexdigest()


def crew_product(product, data):
    public = {k: product[k] for k in ("sku", "name", "pack", "image", "gallery", "stock",
                                        "category", "visibility", "minQty")}
    public["sale"] = orders.unit_price(product["base"], data)
    return public


def catalog_page_data(db, port, admin, page, search, category, cart, sort=""):
    data = load(db, port, skus=[], admin=admin)
    if not admin:
        # Bind checkout to settings + delivery, then validate each ordered SKU independently.
        # A change on an unrelated page cannot invalidate a reviewed cart.
        data["revision"] = "page:" + revision(data)
    products, info = [], dict(page=0, total=0, size=CATALOG_PAGE)
    if admin or data["enabled"]:
        products, info = products_for(db, port.id, active=not admin, search=search,
                                      category=category, page=page, sort=sort)
        if not admin:
            info["categories"] = db.scalars(text("""SELECT DISTINCT category FROM supplies_products
                WHERE port_id=:pid AND visibility='Active' ORDER BY category"""), {"pid": port.id}).all()
            shown = {p["sku"] for p in products}
            # Include only active cart rows not already on the visible page.
            products.extend(products_for(db, port.id, active=True,
                                         skus=list(set(cart.split(",")) - shown - {""})))
            info["skus"] = [p["sku"] for p in products if p["sku"] in shown]
    data.update(products=products, catalog=info)
    return data


@router.get("")
def state(response: Response, crew_assignment_id: Optional[int] = None,
          selected_port: Optional[int] = Query(None, alias="port"),
          catalog_page: Optional[int] = Query(None, ge=0, le=2147483647),
          search: str = Query("", max_length=200),
          category: str = Query("", max_length=100),
          cart: str = Query("", max_length=8192, pattern=r"^[a-zA-Z0-9_,.-]*$"),
          sort: str = Query("", max_length=20),
          limit: int = Query(ORDER_PAGE, ge=1, le=10_000),
          db: Session = Depends(get_db), user=Depends(get_current_user)):
    """Newest `limit` orders per port; `moreOrders` tells the client to ask for a larger limit.

    An administrator passing ?port= gets that port in full and only an id/name/count
    summary of other ports (copy-source picker). Without ?port= the legacy all-ports shape stays.
    """
    response.headers["Cache-Control"] = "no-store"
    admin = user.role == "superadmin"
    out = dict(role=user.role, customer=user.name or "Crew", ports=[], orders=[], requests=[], moreOrders=False)
    ports = scope(db, user, crew_assignment_id)
    paged = catalog_page is not None
    counts = dict(db.execute(text("SELECT port_id, count(*) FROM supplies_products GROUP BY port_id")).all()) \
        if admin and (paged or selected_port is not None) else {}
    for port in ports:
        if admin and selected_port != port.id and (paged or selected_port is not None):
            out["ports"].append(dict(id=port.id, name=port.name, summary=True, products=[],
                                     productCount=counts.get(port.id, 0)))
            continue
        data = (catalog_page_data(db, port, admin, catalog_page, search, category, cart, sort)
                if paged else load(db, port, admin=admin))
        if not admin:
            if not paged:
                data["revision"] = revision(data)
            # Base cost, margin, conversion and unlisted products stay server-side.
            data["products"] = [
                crew_product(p, data)
                for p in data["products"] if data["enabled"] and p["visibility"] == "Active"
            ]
            if paged:
                for row in data["products"]:
                    row["revision"] = revision(row)
            for key in ("multiplier", "rate", "roundUp", "autoRate", "fxStatus", "emergencyHours"):
                del data[key]
        else:
            if counts:
                data["productCount"] = counts.get(port.id, 0)
            stamp(data)  # S03/S07 edit revisions; admin only, hashes of guessable values stay private
        out["ports"].append(data)
        # Crew keep their own history while the store is off (open handovers). An
        # administrator viewing one port receives no other port's history.
        hist = orders.history(db, port.id, None if admin else user.id, limit)
        for order in hist["orders"]:
            if not admin:
                order.pop("otp", None)  # fetched per order from /{pid}/orders/{id}/code
        for key in ("orders", "requests"):
            out[key].extend(hist[key])
        out["moreOrders"] |= hist["more"]
    return out


@router.get("/{pid}/orders/{order_id}/code")
def delivery_code(pid: int, order_id: str, response: Response, crew_assignment_id: Optional[int] = None,
                  db: Session = Depends(get_db), user=Depends(get_current_user)):
    """The owner's handover code for one open order, available even while shopping is off."""
    response.headers["Cache-Control"] = "no-store"
    if user.role != "crew":
        raise HTTPException(403, "Crew access required.")
    if pid not in {p.id for p in scope(db, user, crew_assignment_id)}:
        raise HTTPException(403, "This port is outside your current access.")
    return {"otp": orders.delivery_code(db, pid, user.id, order_id)}


CHANGED = "changed elsewhere. The latest values are loaded; review and save again."


def settings_revision(values):
    return revision({key: values[key] for key in Settings.model_fields})


def stamp(data):
    """Edit revisions the Super Admin echoes back with settings, quotes and product edits."""
    data["settingsRevision"] = settings_revision(data)
    for product in data["products"]:
        product["revision"] = revision(product)


def save_product(db, port, body):
    pid = port.id
    if not isinstance(body.get("stock"), bool) or not isinstance(body.get("isNew"), bool):
        raise HTTPException(422, "Specify stock and whether this is a new item.")
    chosen = body.get("gallery", [body.get("image")])
    # Only an out-of-stock product may be listed without an image.
    images = [""] if not body["stock"] and chosen in ([], [""]) else supplies_images.gallery(db, chosen)
    values = [pid, body.get("sku"), body.get("category"), body.get("name"), body.get("pack"),
              body.get("base"), images[0], "In stock" if body["stock"] else "Out of stock",
              body.get("visibility")]
    if "minQty" in body:
        values.append(body["minQty"])
    if any(not isinstance(v, (int, float, str)) for v in values):
        raise HTTPException(422, "Enter all product fields.")
    try:
        record = catalog.parse_values(values)
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    exists = db.scalar(text("SELECT 1 FROM supplies_products WHERE port_id=:pid AND sku=:sku"),
                       {"pid": pid, "sku": record[1]})
    if bool(exists) == body["isNew"]:
        raise HTTPException(409, "SKU already exists or the edited product is missing. Refresh the catalog.")
    before = next(iter(products_for(db, pid, skus=[record[1]])), {})
    if not body["isNew"] and body.get("revision") != revision(before):
        raise HTTPException(409, "This product " + CHANGED)
    if record[-1] is None:  # a page opened before minimum quantities existed
        record = record[:-1] + (before.get("minQty", 1),)
    db.execute(catalog.UPSERT, dict(zip(catalog.FIELDS, record)))
    if "gallery" in body:
        db.execute(text("""UPDATE supplies_products SET secondary_images=CAST(:extra AS jsonb)
                           WHERE port_id=:pid AND sku=:sku"""),
                   dict(extra=json.dumps(images[1:]), pid=pid, sku=record[1]))
    after = dict(zip(("category", "name", "pack", "base", "stock", "visibility", "minQty"),
                     (record[2], record[3], record[4], record[5], record[7], record[8], record[9])))
    changed = {k: [audit.clip(before.get(k)), audit.clip(v)] for k, v in after.items()
               if before.get(k) != v}
    if before.get("image") != images[0] or ("gallery" in body and before.get("gallery") != [v for v in images if v]):
        changed["images"] = "changed"
    return dict(sku=record[1], new=body["isNew"], changed=changed)


def configure(db, user, port, action, body):
    """Super Admin pricing, switches, products and catalog copy. Returns the audit summary."""
    pid = port.id
    if action == "settings":
        try:
            # Preserve independent switches when an older client updates only one.
            config = db.scalar(text("SELECT config FROM supplies_settings WHERE port_id=:pid"),
                               {"pid": pid}) or {}
            saved = port_settings(config)
            body = dict(body)
            if body.pop("revision", None) != settings_revision(saved):
                raise HTTPException(409, "Settings " + CHANGED)
            if body.pop("currency", "USD") != "USD":
                raise HTTPException(422, "Supplies checkout is in USD.")
            # Never let ₹200 silently become $200.
            if (body.get("chargeCurrency", saved["chargeCurrency"]) != saved["chargeCurrency"]
                    and not {"fee", "emergency"} <= body.keys()):
                raise HTTPException(422, "Enter both delivery charges in the new currency.")
            values = Settings.model_validate({**saved, **body}).model_dump()
        except ValidationError as exc:
            raise HTTPException(422, exc.errors()[0]["msg"])
        if values["autoRate"]:
            if values["rate"] != saved["rate"]:
                raise HTTPException(422, "Switch to manual pricing before editing the exchange rate.")
            if saved["autoRate"] and "_fx" in config:
                values["_fx"] = config["_fx"]
        if values["enabled"] and not strict_port_timezone(db, port_id=pid):
            raise HTTPException(409, "Configure the port time zone first.")
        if any(Decimal(str(values[k])).as_tuple().exponent < -2 for k in ("fee","emergency")):
            raise HTTPException(422, "Enter fees with at most two decimal places.")
        # Manual settings retain the pre-Frankfurter JSON shape for rollback.
        persisted = dict(values)
        persisted["currency"] = persisted.pop("chargeCurrency")
        for key in ("autoRate", "contactName", "contactPhone", "emergencyHours", "welfareQr"):
            if values[key] == Settings.model_fields[key].default:
                persisted.pop(key)
        db.execute(text("""INSERT INTO supplies_settings(port_id, config) VALUES (:pid,CAST(:data AS jsonb))
            ON CONFLICT(port_id) DO UPDATE SET config=EXCLUDED.config"""), {"pid": pid, "data": json.dumps(persisted)})
        # Contacts are recorded as changed, never by value.
        return {"changed": {k: "changed" if k in ("whatsapp", "contactName", "contactPhone") else [saved[k], values[k]]
                            for k in saved if saved[k] != values[k]}}
    if action == "product":
        return save_product(db, port, body)
    source = body.get("source")
    if type(source) is not int or source == pid or source not in {p.id for p in scope(db, user)}:
        raise HTTPException(422, "Choose a different active source port.")
    if db.scalar(text("SELECT 1 FROM supplies_products WHERE port_id=:pid"), {"pid": pid}):
        raise HTTPException(409, "Copy requires an empty destination catalog.")
    copied = db.execute(text("""INSERT INTO supplies_products
        (port_id,sku,category,name,pack_size,base_price_inr,image_url,in_stock,visibility,secondary_images,min_qty)
        SELECT :pid,sku,category,name,pack_size,base_price_inr,image_url,in_stock,visibility,secondary_images,min_qty
        FROM supplies_products WHERE port_id=:source"""), {"pid":pid, "source":source}).rowcount
    if not copied:
        raise HTTPException(409, "Source catalog is empty.")
    return {"source": source, "products": copied}


def audited(db, actor, pid, action, change):
    """Record the outcome durably; a rejected change is logged in its own transaction."""
    try:
        summary = change()
    except HTTPException as exc:
        db.rollback()
        audit.record(db, actor, pid, action, f"rejected {exc.status_code}",
                     {"reason": audit.clip(str(exc.detail), 200)})
        db.commit()
        raise
    audit.record(db, actor, pid, action, "applied", summary)
    return summary


@router.post("/{pid}/actions/{action}")
def mutate(pid: int, action: str, body: dict, tasks: BackgroundTasks, crew_assignment_id: Optional[int] = None,
           db: Session = Depends(get_db), user=Depends(get_current_user)):
    admin = user.role == "superadmin"
    allowed = {"settings", "product", "copy", *orders.ADMIN_ACTIONS} if admin else orders.CREW_ACTIONS
    if action not in allowed:
        raise HTTPException(403, "Action not available for this account.")
    port = selected(db, user, pid, crew_assignment_id)
    result = {}
    if action in ("settings", "product", "copy"):
        audited(db, user.id, pid, action, lambda: configure(db, user, port, action, body))
    else:
        paged = str(body.get("revision", "")).startswith("page:")
        buying = action in ("order", "edit")
        data = load(db, port, skus=[] if paged or not buying else None, admin=admin)
        if not admin and not data["enabled"] and action not in orders.AFTER_ORDER:
            raise HTTPException(403, "Supplies is disabled at this port.")
        receipt = buying or action == "request"
        if receipt:
            from uuid import UUID
            try:
                operation = str(UUID(str(body.get("operation"))))
            except ValueError:
                raise HTTPException(422, "Update your Supplies session and try again.")
            assignment = crew_assignment(db, user.crew_profile, crew_assignment_id)
            call = assignment and assignment.vessel_call
            if call and call.port_id and call.port_id != pid:
                raise HTTPException(409, "Port changed. Refresh and review your order.")
            fingerprint = revision([pid, call and call.id, action, body])
            prior = db.execute(text("""SELECT fingerprint, result FROM supplies_receipts
                                      WHERE user_id=:uid AND operation=:op"""),
                               dict(uid=user.id, op=operation)).first()
            if prior:
                if prior.fingerprint != fingerprint:
                    raise HTTPException(409, "Submission changed. Review before continuing.")
                return prior.result
            if buying and paged:
                items = body.get("items", [])
                if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
                    raise HTTPException(422, "Invalid cart.")
                if body["revision"] != "page:" + revision(data):
                    raise HTTPException(409, "Prices or delivery changed. Review your cart again.")
                keys = {str(item.get("sku", "")).upper(): item.get("revision") for item in items}
                data["products"] = products_for(db, pid, skus=list(keys), active=True)
                if any(keys[row["sku"]] != revision(crew_product(row, data)) for row in data["products"]):
                    raise HTTPException(409, "Products changed. Review your cart again.")
            elif buying and body.get("revision") != revision(data):
                raise HTTPException(409, "Prices or delivery changed. Review your cart again.")
            if call:
                data["voyage"] = dict(call=call.id, vessel=call.vessel_name, imo=call.imo_number,
                                       port=port.name, agency=call.agency_name or "Other")
            else:
                data["statedVessel"] = user.crew_profile.vessel or ""
        # The operator must have seen the currency and settings this quote is saved under.
        if action == "quote" and (body.get("currency") != data["currency"]
                                  or body.get("settingsRevision") != settings_revision(data)):
            raise HTTPException(409, "Currency or pricing " + CHANGED)
        if action == "resolve":
            # Audited with actor and time; works whatever the crew assignment state.
            result = audited(db, user.id, pid, action,
                             lambda: orders.act(db, data, user.id, "", admin, action, body))
        else:
            result = orders.act(db, data, user.id, user.name or "Crew", admin, action, body)
        if receipt:
            db.execute(text("""INSERT INTO supplies_receipts VALUES
                (:uid,:op,:fingerprint,CAST(:result AS jsonb))"""),
                dict(uid=user.id, op=operation, fingerprint=fingerprint, result=json.dumps(result)))
        message = notices.record(db, pid, action, body, result)
        if message:
            tasks.add_task(notices.send_whatsapp, *message)
    db.commit()
    return result


@router.post("/{pid}/import")
def spreadsheet(pid: int, file: UploadFile, apply: bool = False, db: Session = Depends(get_db),
                user=Depends(get_current_user)):
    if user.role != "superadmin":
        raise HTTPException(403, "Super Admin access required.")
    raw = file.file.read(5_000_001)
    if len(raw) > 5_000_000:
        raise HTTPException(413, "Upload an Excel file smaller than 5 MB.")
    try:
        with ZipFile(BytesIO(raw)) as archive:
            if sum(entry.file_size for entry in archive.infolist()) > 30_000_000:
                raise HTTPException(413, "Workbook expands beyond the supported size.")
        records = catalog.read(BytesIO(raw))
    except ValueError as exc:
        raise HTTPException(422, str(exc)[:1500])
    except (BadZipFile, KeyError, OSError, SyntaxError, RuntimeError):
        raise HTTPException(422, "Use an intact .xlsx workbook.")
    if any(k[0] != pid for k in records):
        raise HTTPException(422, "All rows must match the selected Port ID.")
    selected(db, user, pid)  # serializes with every admin catalog edit at this port
    file_hash = hashlib.sha256(raw).hexdigest()
    seen = catalog.digest(db.connection(), pid)

    def change():
        if apply:
            # Apply only what this operator previewed: same file, port and catalog revision.
            previewed = db.scalar(text("""SELECT summary->>'catalog' FROM supplies_admin_events
                WHERE actor_id=:actor AND port_id=:pid AND action='import' AND outcome='previewed'
                  AND summary->>'file'=:file ORDER BY id DESC LIMIT 1"""),
                dict(actor=user.id, pid=pid, file=file_hash))
            if previewed != seen:
                raise HTTPException(409, "The catalog changed elsewhere or this file was not previewed. "
                                         "Preview the workbook again before applying.")
        counts = catalog.sync(db.connection(), records, apply)[pid]
        return dict({key: counts[key] for key in ("new", "updated", "unchanged")}, file=file_hash)

    if apply:
        summary = audited(db, user.id, pid, "import", change)
    else:
        summary = change()
        audit.record(db, user.id, pid, "import", "previewed", dict(summary, catalog=seen))
    db.commit()
    return {key: summary[key] for key in ("new", "updated", "unchanged")}

@router.get("/media/{key}")
def media(key: str, thumb: bool = False, db: Session = Depends(get_db)):
    column = "thumbnail" if thumb else "content"
    value = db.scalar(text(f"SELECT {column} FROM supplies_media WHERE id=:key AND NOT private"), {"key": key})
    if not value:
        raise HTTPException(404, "Image unavailable.")
    return Response(bytes(value), media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


@router.get("/thumbs/{folder}/{name}")
async def thumbnail(folder: str, name: str):
    """A small copy of one HeyPorts catalogue photo. The originals are 60-110 KB each."""
    content = await supplies_images.catalog_thumbnail(folder, name)
    if content is None:
        raise HTTPException(404, "Image unavailable.")
    # The name is the photo's own hash, so a copy never goes stale.
    return Response(content, media_type="image/webp", headers={"Cache-Control": "public, max-age=31536000, immutable"})


@router.get("/references/{key}")
def reference(key: str, db: Session = Depends(get_db), user=Depends(get_current_user)):
    # A crew member sees only the photos on their own requests: theirs, and the alternative offered to them.
    mine = user.role == "superadmin" or db.scalar(text("""SELECT 1 FROM supplies_requests WHERE user_id=:user AND (
        details->'referenceImages' @> to_jsonb(CAST(:key AS text))
        OR details->'alternative'->'images' @> to_jsonb(CAST(:key AS text))) LIMIT 1"""), {"user": user.id, "key": key})
    value = mine and db.scalar(text("SELECT content FROM supplies_media WHERE id=:key AND private"), {"key": key})
    if not value:
        raise HTTPException(404, "Image unavailable.")
    return Response(bytes(value), media_type="image/png", headers={"Cache-Control": "private, no-store"})


class VesselOrderFilter(BaseModel):
    """The Vessel orders screen's filters. Applied here so the file covers orders the screen has not loaded."""
    vessel: str = Field("", max_length=200)
    imo: str = Field("", max_length=200)
    agency: str = Field("", max_length=200)
    call: str = Field("", max_length=20)
    since: str = Field("", alias="from", max_length=10)
    until: str = Field("", max_length=10)
    status: Literal["", "Paid", "Unpaid", "Delivered", "Awaiting delivery", "Cancelled"] = ""
    exclude: list[str] = Field(default_factory=list, max_length=10_000)

    def matches(self, row):
        voyage, day = row["voyage"], row["createdAt"][:10]
        progress = ("Cancelled" if (row.get("resolution") or {}).get("outcome") == "cancelled"
                    else "Delivered" if row["delivered"] else "Awaiting delivery")
        return (row["id"] not in self.exclude
                and all(getattr(self, key).lower() in str(voyage.get(key) or "").lower() for key in ("vessel", "imo", "agency"))
                and (not self.call or str(voyage["call"]) == self.call)
                and (not self.since or day >= self.since) and (not self.until or day <= self.until)
                and self.status in ("", "Paid" if row["paid"] else "Unpaid", progress))


@router.post("/{pid}/vessel-orders.xlsx")
def export_vessel_orders(pid: int, body: dict, db: Session = Depends(get_db), user=Depends(get_current_user)):
    from app.services.supplies_export import workbook
    if user.role != "superadmin":
        raise HTTPException(403, "Super Admin access required.")
    selected(db, user, pid)
    rows = [row for row in orders.history(db, pid, None)["orders"] if row.get("voyage")]
    if "ids" in body:  # a browser tab opened before the export moved to filters
        ids = body["ids"]
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            raise HTTPException(422, "Select orders to export.")
        rows = [row for row in rows if row["id"] in ids]
        if len(rows) != len(set(ids)):
            raise HTTPException(409, "Refresh your port selection before exporting.")
    else:
        try:
            chosen = VesselOrderFilter.model_validate(body)
        except ValidationError as exc:
            raise HTTPException(422, exc.errors()[0]["msg"])
        rows = [row for row in rows if chosen.matches(row)]
    if not rows:
        raise HTTPException(422, "Select orders to export.")
    if any(row["currency"] != "USD" or not row.get("exchangeRate") for row in rows):
        raise HTTPException(409, "Some of these orders have no saved exchange rate and cannot be exported. Leave them out and try again.")
    return Response(workbook(rows),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Cache-Control": "private, no-store",
                             "Content-Disposition": 'attachment; filename="HeyPorts-Vessel-Orders.xlsx"'})
