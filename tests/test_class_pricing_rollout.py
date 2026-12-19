"""Founder decision 3 (17 Dec 2026): class tariffs start as copies of today's prices and go live port by port.

Until Super Admin activates a port, every call there (classified or not) keeps the legacy tariff,
so no booking becomes unavailable. Activation needs both classes to cover every live tariff.
"""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.v1 import routes_pricing_controls as controls
from app.db.models.pricing_controls import PortClassPricing, PricingAuditLog, PricingRule
from test_call_cab_quotes import env, options  # noqa: F401  (real call, port and rules)


def admin(e):
    return SimpleNamespace(role="superadmin", email="sa@example.test", id=e.user.id)


def legacy_only(e):
    """Drop the fixture's class rules and switch so the port starts as production does today."""
    for (code, cls), rule in e.rules.items():
        if cls:
            e.db.delete(rule)
    e.db.query(PortClassPricing).filter_by(port_id=e.port.id).delete()
    e.db.flush()


@pytest.mark.parametrize("cls", [None, "COASTAL", "FOREIGN_GOING"])
def test_inactive_port_prices_every_call_at_legacy_tariff(env, cls):
    env.db.query(PortClassPricing).filter_by(port_id=env.port.id).delete()
    env.call.vessel_classification = cls
    env.db.flush()
    assert [row.estimated_price for row in options(env)] == [900]


def test_activation_refused_until_both_classes_cover_every_tariff(env):
    legacy_only(env)
    state = controls.class_rollout_status(env.port.id, db=env.db, current_user=admin(env))
    assert state["active"] is False and state["legacy"] == 2 and not state["complete"]
    assert len(state["missing"]["COASTAL"]) == 2 and len(state["missing"]["FOREIGN_GOING"]) == 2
    with pytest.raises(HTTPException) as refused:
        controls.set_class_rollout(env.port.id, controls.ClassRolloutIn(active=True), db=env.db,
                                   current_user=admin(env))
    assert refused.value.status_code == 409
    assert env.db.get(PortClassPricing, env.port.id) is None


def test_seed_copies_every_parameter_once_then_activation_and_rollback(env):
    legacy_only(env)
    source = env.rules[("coordinated_transfer", None)]
    source.minimum_fare, source.price_per_km, source.cancellation_fee = 150, 12.5, 75
    source.platform_commission_pct, source.adjustments = 18, [{"code": "night_multiplier", "value": 1.2}]
    env.db.flush()
    legacy = options(env)[0].estimated_price

    seeded = controls.seed_class_tariffs(env.port.id, db=env.db, current_user=admin(env))
    assert seeded["created"] == {"COASTAL": 2, "FOREIGN_GOING": 2} and seeded["complete"]
    again = controls.seed_class_tariffs(env.port.id, db=env.db, current_user=admin(env))
    assert again["created"] == {"COASTAL": 0, "FOREIGN_GOING": 0}

    for cls in ("COASTAL", "FOREIGN_GOING"):
        copy = env.db.query(PricingRule).filter_by(port_id=env.port.id, vessel_classification=cls,
                                                     ride_type_id=source.ride_type_id).one()
        for field in controls.RULE_PRICES + ("provider_type", "vehicle_category_id", "duration_id"):
            assert getattr(copy, field) == getattr(source, field), field
    # The legacy rule itself is untouched.
    assert source.vessel_classification is None and source.base_fare == 900 and source.is_active
    assert env.db.query(PricingAuditLog).filter_by(port_id=env.port.id, action="class_seed").count() == 4

    # Super Admin then sets a different Foreign-going price; it applies only after activation.
    foreign = env.db.query(PricingRule).filter_by(port_id=env.port.id, vessel_classification="FOREIGN_GOING",
                                                    ride_type_id=source.ride_type_id).one()
    foreign.base_fare = 4500
    env.call.vessel_classification = "FOREIGN_GOING"
    env.db.flush()
    assert [r.estimated_price for r in options(env)] == [legacy]

    live = controls.set_class_rollout(env.port.id, controls.ClassRolloutIn(active=True), db=env.db,
                                      current_user=admin(env))
    assert live["active"] is True
    foreign_price = options(env)[0].estimated_price
    assert foreign_price > legacy
    env.call.vessel_classification = "COASTAL"
    env.db.flush()
    assert [r.estimated_price for r in options(env)] == [legacy]  # the copy of today's price
    env.call.vessel_classification = None
    env.db.flush()
    assert [r.estimated_price for r in options(env)] == [legacy]  # unclassified keeps legacy

    controls.set_class_rollout(env.port.id, controls.ClassRolloutIn(active=False), db=env.db,
                               current_user=admin(env))
    env.call.vessel_classification = "FOREIGN_GOING"
    env.db.flush()
    assert [r.estimated_price for r in options(env)] == [legacy]
    actions = [a.action for a in env.db.query(PricingAuditLog).filter_by(entity_type="class_rollout")]
    assert actions == ["activate", "deactivate"]


def test_only_super_admin_controls_rollout(env):
    agent = SimpleNamespace(role="agent", email="a@example.test", id=env.user.id)
    for call in (lambda: controls.class_rollout_status(env.port.id, db=env.db, current_user=agent),
                 lambda: controls.seed_class_tariffs(env.port.id, db=env.db, current_user=agent),
                 lambda: controls.set_class_rollout(env.port.id, controls.ClassRolloutIn(active=True),
                                                    db=env.db, current_user=agent)):
        with pytest.raises(HTTPException) as denied:
            call()
        assert denied.value.status_code == 403


def test_active_port_refuses_archiving_a_class_tariff(env):
    legacy_only(env)
    controls.seed_class_tariffs(env.port.id, db=env.db, current_user=admin(env))
    controls.set_class_rollout(env.port.id, controls.ClassRolloutIn(active=True), db=env.db, current_user=admin(env))
    coastal = env.db.query(PricingRule).filter_by(port_id=env.port.id, vessel_classification="COASTAL").first()
    with pytest.raises(HTTPException) as refused:
        controls.archive_pricing_rule(coastal.id, db=env.db, current_user=admin(env))
    assert refused.value.status_code == 409  # raised before commit; the request session is discarded
