"""Hourly Frankfurter reference rates for ports that opt in to automatic pricing."""
import json
import logging
import math
from datetime import date, datetime, timedelta, timezone

import httpx
from sqlalchemy import text

LOG = logging.getLogger(__name__)
ENDPOINT = "https://api.frankfurter.dev/v2/rates"


def fetch_rate(today):
    response = httpx.get(ENDPOINT, params={"base": "USD", "quotes": "INR"}, timeout=6)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, list) or len(payload) != 1 or not isinstance(payload[0], dict):
        raise ValueError("Expected one reference rate")
    row = payload[0]
    if (row.get("base"), row.get("quote")) != ("USD", "INR"):
        raise ValueError("Wrong reference pair")
    rate = row.get("rate")
    if type(rate) not in (int, float) or not 0.01 <= rate <= 100000 or not math.isfinite(rate):
        raise ValueError("Invalid rate")
    day = date.fromisoformat(str(row.get("date")))
    # Allow weekends and bank holidays, but never accept a stale or future quote.
    if not today - timedelta(days=5) <= day <= today:
        raise ValueError("Invalid publication date")
    return rate, day.isoformat()


def due(config, now):
    if config.get("autoRate") is not True:
        return False
    checked = config.get("_fx", {}).get("checkedAt")
    return not checked or now - datetime.fromisoformat(checked) >= timedelta(hours=1)


def refresh_rates(engine):
    """Find newly enabled ports promptly. One request covers all ports due this hour."""
    now = datetime.now(timezone.utc)
    with engine.connect() as conn:
        ports = [pid for pid, config in conn.execute(text("""
            SELECT port_id, config FROM supplies_settings
            WHERE config->'autoRate' = 'true'::jsonb
        """)) if due(config, now)]
    if not ports:
        return
    # Never call the provider while holding a checkout or settings lock.
    try:
        quote = fetch_rate(now.date())
    except (httpx.HTTPError, ValueError):
        LOG.warning("Frankfurter USD/INR unavailable. Keeping existing Supplies rates.")
        quote = None

    for pid in ports:
        with engine.begin() as conn:
            # Same transaction lock as admin edits and checkout. Recheck manual overrides.
            conn.execute(text("SELECT pg_advisory_xact_lock(71236, :pid)"), {"pid": pid})
            config = conn.scalar(text("SELECT config FROM supplies_settings WHERE port_id=:pid"),
                                 {"pid": pid})
            if not config or not due(config, now):
                continue
            status = config.setdefault("_fx", {})
            status.update(checkedAt=now.isoformat(), failed=True)
            if quote and quote[1] >= status.get("asOf", ""):
                previous = config["rate"]
                config["rate"] = quote[0]
                status.update(asOf=quote[1], updatedAt=now.isoformat(), failed=False)
                LOG.info("Supplies port %s Frankfurter USD/INR %s -> %s for %s",
                         pid, previous, quote[0], quote[1])
            conn.execute(text("""
                UPDATE supplies_settings SET config=CAST(:config AS jsonb) WHERE port_id=:pid
            """), {"pid": pid, "config": json.dumps(config)})
