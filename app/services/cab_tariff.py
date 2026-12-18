"""One calculation for booking quotes and Super Admin rate checks."""


def quote_components(rule, pricing_mode, distance_km, minutes, duration_minutes):
    package = (pricing_mode or "").lower() == "package"
    has_extra_km = rule.included_km is not None and rule.price_per_extra_km
    has_extra_time = duration_minutes is not None and rule.price_per_extra_minute
    distance = 0.0 if package and has_extra_km else distance_km * float(rule.price_per_km or 0)
    time = 0.0 if package and has_extra_time else minutes * float(rule.price_per_minute or 0)
    extra_km = max(0.0, distance_km - float(rule.included_km)) * float(rule.price_per_extra_km) if has_extra_km else 0.0
    extra_time = max(0.0, minutes - float(duration_minutes)) * float(rule.price_per_extra_minute) if has_extra_time else 0.0
    base = float(rule.base_fare or 0)
    subtotal = max(base + distance + time + extra_km + extra_time, rule.minimum_fare or 0)
    multiplier = 1.0
    applied = []
    for adj in rule.adjustments or []:
        if adj.get("is_active", True) and "multiplier" in adj.get("code", ""):
            value = float(adj.get("value", 1.0))
            multiplier *= value
            applied.append({"code": adj["code"], "value": value})
    provider = subtotal * multiplier
    try:
        commission = max(0.0, float(rule.platform_commission_pct or 0))
    except (ValueError, TypeError):
        commission = 0.0
    final = round(provider * (1.0 + commission / 100.0), 2)
    return {
        "base_fare": round(base, 2),
        "minimum_fare": rule.minimum_fare or 0,
        "included_km": rule.included_km,
        "distance_charge": round(distance, 2),
        "time_charge": round(time, 2),
        "extra_km_charge": round(extra_km, 2),
        "extra_minute_charge": round(extra_time, 2),
        "adjustment_multiplier": multiplier,
        "applied_adjustments": applied,
        "provider_tariff": round(provider, 2),
        "commission_amount": round(final - round(provider, 2), 2),
        "final_customer_price": final,
    }


def tariff_class(db, port_id, classification):
    """The tariff class to price with: the call's class only where the port has activated class pricing.

    Elsewhere every call, classified or not, keeps the legacy (unclassified) tariff, so new
    classified vessels never lose a fare during the port-by-port rollout. Never crosses classes.
    """
    if classification is None:
        return None
    from app.db.models.pricing_controls import PortClassPricing
    active = db.query(PortClassPricing.active).filter(PortClassPricing.port_id == port_id).scalar()
    return classification if active else None
