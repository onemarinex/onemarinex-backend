"""Preview/apply only an evidence-reviewed subset of existing port registry rows.

PM-T12: no port creation, deletion, rename, canonical-key rewrite or link movement.
Dry-run is default; apply and attributed audit commit atomically. The JSON manifest
contains `ports`, each with `port_id`, `expected`, `updates`, `evidence_reference`.
Expected must include name/code/canonical_key/is_active/crew_visible/timezone/
country_code. Timezone here means the explicitly configured registry value, not
a fallback inferred from an Indian port name. Only the four availability/metadata
fields may be updated. Unlisted ports remain untouched. An identical rerun is a
no-op; an unexpected changed row is refused. Inspect preview before apply.

Usage (from backend root):
    PYTHONPATH=. python scripts/rollout_port_registry.py reviewed-ports.json --actor-user-id 1
    # After review of that exact manifest, add --apply. No automatic rollout.
"""
import argparse
import json
from pathlib import Path

import app.db.base  # noqa: F401
from app.db.models.port import Port
from app.db.models.user import User
from app.db.session import SessionLocal
from app.api.v1.routes_ports import _apply_zone_and_country, _record_port_change, _registry_row
from app.services.port_identity import canonical_port_key
from app.services.port_time import strict_port_timezone, validate_timezone_name

FIELDS = {"name", "code", "canonical_key", "is_active", "crew_visible", "timezone", "country_code"}
UPDATES = {"is_active", "crew_visible", "timezone", "country_code"}


def snapshot(db, port):
    row = _registry_row(db, port)
    return {"name": row["name"], "code": row["code"], "canonical_key": port.canonical_key,
            "is_active": row["is_active"], "crew_visible": row["crew_visible"],
            "timezone": row["configured_timezone"], "country_code": row["country_code"]}


def verified_rollout(db, manifest, *, actor_user_id, apply=False):
    """Return a reviewable plan; the caller owns commit/rollback."""
    if not isinstance(manifest, dict) or set(manifest) != {"ports"}:
        raise ValueError("Manifest must contain only an explicit ports list")
    entries = manifest["ports"]
    if not isinstance(entries, list) or not entries:
        raise ValueError("At least one explicitly reviewed port is required")
    ids = []
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"port_id", "expected", "updates", "evidence_reference"}:
            raise ValueError("Each port needs port_id, expected, updates and evidence_reference")
        identifier = entry["port_id"]
        if type(identifier) is not int or identifier < 1 or identifier in ids:
            raise ValueError("Port IDs must be positive and distinct")
        ids.append(identifier)
        if not isinstance(entry["expected"], dict) or set(entry["expected"]) != FIELDS:
            raise ValueError("Expected state must include every registry identity/availability/metadata field")
        updates = entry["updates"]
        if not isinstance(updates, dict) or not updates or not set(updates) <= UPDATES:
            raise ValueError("Only explicit availability, timezone and country updates are permitted")
        evidence = entry["evidence_reference"]
        if not isinstance(evidence, str) or not 5 <= len(evidence.strip()) <= 255:
            raise ValueError("Each port requires an evidence reference of 5-255 characters")
        for key in ("is_active", "crew_visible"):
            if key in updates and type(updates[key]) is not bool:
                raise ValueError("Availability updates must be explicit booleans")
        if "timezone" in updates:
            updates["timezone"] = validate_timezone_name(updates["timezone"])
        if "country_code" in updates:
            value = updates["country_code"]
            if not isinstance(value, str) or len(value) != 2 or not value.isascii() or not value.isupper() or not value.isalpha():
                raise ValueError("Country code must contain two uppercase ASCII letters")
    actor_query = db.query(User).filter_by(id=actor_user_id)
    actor = actor_query.with_for_update().one_or_none() if apply else actor_query.one_or_none()
    if actor is None or actor.role != "superadmin":
        raise ValueError("A current Super Admin actor is required")
    query = db.query(Port).filter(Port.id.in_(ids)).order_by(Port.id)
    ports = query.with_for_update().all() if apply else query.all()
    if len(ports) != len(ids):
        raise ValueError("Every reviewed port ID must exist; no ports were changed")
    rows = {port.id: port for port in ports}
    plan = []
    for entry in entries:
        port = rows[entry["port_id"]]
        before = snapshot(db, port)
        desired = {**entry["expected"], **entry["updates"]}
        if before != entry["expected"] and before != desired:
            raise ValueError(f"Port {port.id} changed after review; refresh the manifest")
        if entry["updates"].get("crew_visible") is True and not desired["is_active"]:
            raise ValueError("A published port must remain active")
        zone = entry["updates"].get("timezone") or strict_port_timezone(db, port_id=port.id)
        if entry["updates"].get("crew_visible") is True and not zone:
            raise ValueError("Publishing requires a verified port timezone")
        if "timezone" in entry["updates"]:
            keys = {port.canonical_key, canonical_port_key(port.code), canonical_port_key(port.name)}
            for other in db.query(Port).filter(Port.id != port.id):
                if keys & {other.canonical_key, canonical_port_key(other.code), canonical_port_key(other.name)}:
                    raise ValueError("Ambiguous legacy port aliases require separate identity review")
        plan.append({"port_id": port.id, "before": before, "after": desired,
                     "changed": before != desired, "evidence_reference": entry["evidence_reference"].strip()})
    # Validate the complete subset before making any mutation.
    if apply:
        for item in plan:
            if not item["changed"]:
                continue
            port = rows[item["port_id"]]
            changes = next(entry["updates"] for entry in entries if entry["port_id"] == port.id)
            if "is_active" in changes:
                port.is_active = changes["is_active"]
            if "crew_visible" in changes:
                port.crew_visible = changes["crew_visible"]
            _apply_zone_and_country(db, port, actor, changes.get("timezone"), changes.get("country_code"), item["evidence_reference"])
            _record_port_change(db, port, actor, "port_registry_rollout", item["before"], item["after"], item["evidence_reference"])
        db.flush()
    return plan


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--actor-user-id", type=int, required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    manifest = json.loads(args.manifest.read_text())
    db = SessionLocal()
    try:
        plan = verified_rollout(db, manifest, actor_user_id=args.actor_user_id, apply=args.apply)
        if args.apply:
            db.commit()
        print(json.dumps({"mode": "applied" if args.apply else "preview", "ports": plan}, indent=2))
        return 0
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
