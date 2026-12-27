"""Tell one crew member about their Supplies order or request: the in-app bell, then WhatsApp.

`port_name` holds a private key instead of a port. A release without this audience
matches notifications on port, so it can never show one crew member's order to another.
"""
from sqlalchemy import text

from app.core.config import settings
from app.services import whatsapp

AUDIENCE = "crew_member"


def recipient_key(user_id):
    return f"supplies:user:{user_id}"


def _message(action, body, order):
    """Title, sentence and the WhatsApp status word (owner, 27 Dec 2026: only out for delivery and delivered)."""
    code = order["id"]
    if action == "order":
        return "Order confirmed", f"{code} is booked. Delivery: {order['delivery']}.", None
    if action == "edit":
        return "Order updated", f"Your changes to {code} are saved.", None
    if action == "cancel" or (action == "resolve" and body.get("outcome") == "cancelled"):
        return "Order cancelled", f"{code} was cancelled.", None
    if action == "stage":
        return body["stage"], f"{code} is {body['stage'].lower()}.", body["stage"] if body["stage"] == "Out for delivery" else None
    if action in ("deliver", "resolve"):
        return "Order delivered", f"{code} was delivered.", "Delivered"
    if action == "reply":
        return "Reply to your report", f"The port team replied about {code}. Open the order to read it.", None
    return None


def record(db, pid, action, body, result):
    """Add the bell notification in the caller's transaction. Returns what to send on WhatsApp, if anything."""
    if action in ("quote", "unavailable"):
        user_id, details = db.execute(text("SELECT user_id, details FROM supplies_requests WHERE id=:id"),
                                      {"id": body["id"]}).one()
        title, sentence, status = (
            ("Your quote is ready", f"Review the price for {details['name']} in Special requests.", "Quote ready")
            if action == "quote" else
            ("Request unavailable", f"The port team cannot supply {details['name']}.", "Unavailable"))
        reference, about = body["id"], details["name"]
    else:
        reference = (result or {}).get("id") or body.get("id")
        row = db.execute(text("SELECT user_id, snapshot FROM supplies_orders WHERE id=:id"), {"id": reference}).first()
        message = row and _message(action, body, row.snapshot)
        if not message:
            return None
        user_id, (title, sentence, status) = row.user_id, message
        about = row.snapshot.get("delivery") or "See the app"
    db.execute(text("""INSERT INTO notifications(title, message, port_name, audience_type, created_at)
                       VALUES (:title, :message, :recipient, :audience, now())"""),
               dict(title=title, message=sentence, recipient=recipient_key(user_id), audience=AUDIENCE))
    if not status or not settings.WHATSAPP_SUPPLIES_TEMPLATE:
        return None
    phone = db.scalar(text("SELECT mobile_number FROM users WHERE id=:id"), {"id": user_id})
    return phone, status, reference, about


def send_whatsapp(phone, status, reference, about):
    """`about` is the delivery window of an order, or the item a request is for."""
    whatsapp.send_whatsapp_template(phone, settings.WHATSAPP_SUPPLIES_TEMPLATE, [status, reference, about])
