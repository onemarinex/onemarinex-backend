"""S02 founder decision (17 Dec 2026): Super Admin resolves an order the delivery code cannot.

Delivery without the code needs a verified flag, a reason and evidence. Cancellation needs a
reason. Both are audited with actor, time and the previous status, never refund, and leave
the order in Super Admin history. Crew see only the outcome and lose the code.
"""
import json

from sqlalchemy import text

from app.services import supplies_orders as orders
from test_supplies_admin_s03_s13 import env  # noqa: F401  (shared PostgreSQL fixture)


def place(env, paid=False):
    key = "HPS02" + str(abs(hash((env.pid, paid))) % 10**8)
    with env.engine.begin() as conn:
        conn.execute(text("""INSERT INTO supplies_orders(id,port_id,user_id,snapshot,pricing,paid,otp_nonce,otp_verifier)
            VALUES (:id,:pid,:uid,CAST(:snap AS jsonb),'{}'::jsonb,:paid,'n',:v)"""),
                     dict(id=key, pid=env.pid, uid=env.crew, paid=paid, v="v" + key,
                          snap=json.dumps(dict(id=key, currency="USD", total=5, items=[]))))
    return key


def resolve(env, key, **body):
    return env.a.post(f"/s/{env.pid}/actions/resolve", json=dict(id=key, **body))


def row(env, key):
    with env.engine.connect() as conn:
        return conn.execute(text("SELECT delivered, paid, resolution FROM supplies_orders WHERE id=:k"),
                            {"k": key}).mappings().one()


def cleanup(env, *keys):
    with env.engine.begin() as conn:
        conn.execute(text("DELETE FROM supplies_order_events WHERE order_id = ANY(:k)"), {"k": list(keys)})
        conn.execute(text("DELETE FROM supplies_orders WHERE id = ANY(:k)"), {"k": list(keys)})


def test_deliver_without_code_requires_verification_reason_and_evidence(env):
    key = place(env)
    try:
        reason = "Agent confirmed handover at gangway"
        assert resolve(env, key, outcome="delivered", reason=reason, evidence="Photo ref 42").status_code == 422
        assert resolve(env, key, outcome="delivered", verified=True, reason=reason).status_code == 422
        assert resolve(env, key, outcome="delivered", verified=True, reason="short", evidence="x").status_code == 422
        assert row(env, key)["resolution"] is None and not row(env, key)["delivered"]

        done = resolve(env, key, outcome="delivered", verified=True, reason=reason, evidence="Photo ref 42")
        assert done.status_code == 200, done.text
        stored = row(env, key)
        assert stored["delivered"] is True
        res = stored["resolution"]
        assert res["outcome"] == "delivered" and res["evidence"] == "Photo ref 42" and res["reason"] == reason
        assert res["actor"] == env.admins[0] and res["at"] and res["previous"] == "Unpaid, awaiting delivery"
        assert res["refund"] == "none"
        with env.engine.connect() as conn:
            audit = conn.execute(text("""SELECT actor_id, outcome, summary FROM supplies_admin_events
                                         WHERE port_id=:p AND action='resolve'"""), {"p": env.pid}).all()
            event = conn.scalar(text("SELECT event FROM supplies_order_events WHERE order_id=:k"), {"k": key})
        assert [(a.actor_id, a.outcome) for a in audit if a.outcome == "applied"] == [(env.admins[0], "applied")]
        assert {"order", "outcome", "previous", "reason", "evidence"} <= set(audit[-1].summary)
        assert event == "Delivered without code"
        # Resolved once; the code path and a second resolution are closed.
        assert resolve(env, key, outcome="cancelled", reason="Second attempt here").status_code == 409
        assert env.a.post(f"/s/{env.pid}/actions/deliver", json=dict(id=key, otp="123456")).status_code == 409
    finally:
        cleanup(env, key)


def test_cancel_keeps_payment_issues_no_refund_and_stays_in_history(env):
    key = place(env, paid=True)
    try:
        assert resolve(env, key, outcome="refunded", reason="Crew signed off early").status_code == 422
        assert resolve(env, key, outcome="cancelled").status_code == 422
        done = resolve(env, key, outcome="cancelled", reason="Crew signed off before delivery")
        assert done.status_code == 200, done.text
        stored = row(env, key)
        assert stored["delivered"] is False and stored["paid"] is True
        assert stored["resolution"]["previous"] == "Paid, awaiting delivery"
        assert stored["resolution"]["refund"] == "none"
        assert env.a.post(f"/s/{env.pid}/actions/pay", json=dict(id=key)).status_code == 409

        with env.Session() as db:
            admin = orders.history(db, env.pid, None)
            crew = orders.history(db, env.pid, env.crew)
            # The owner's handover code is withdrawn once the order is closed.
            try:
                orders.delivery_code(db, env.pid, env.crew, key)
                raise AssertionError("code still issued")
            except Exception as exc:
                assert getattr(exc, "status_code", None) == 404
        mine = next(o for o in admin["orders"] if o["id"] == key)
        assert mine["resolution"]["reason"] == "Crew signed off before delivery"
        theirs = next(o for o in crew["orders"] if o["id"] == key)
        assert theirs["resolution"] == {"outcome": "cancelled"} and theirs["otp"] == ""
    finally:
        cleanup(env, key)


def test_crew_cannot_resolve(env):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from types import SimpleNamespace
    from app.api.v1 import routes_supplies as routes
    api = FastAPI()
    api.include_router(routes.router, prefix="/s")
    api.dependency_overrides[routes.get_current_user] = lambda: SimpleNamespace(
        role="crew", id=env.crew, name="Crew", crew_profile=None)
    key = place(env)
    try:
        response = TestClient(api).post(f"/s/{env.pid}/actions/resolve",
                                        json=dict(id=key, outcome="cancelled", reason="Not my call to make"))
        assert response.status_code == 403
        assert row(env, key)["resolution"] is None
    finally:
        cleanup(env, key)
