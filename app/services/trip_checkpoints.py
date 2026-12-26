"""Foreign-Going immigration checkpoints, shared by crew bookings and agency transfers.

Each checkpoint is a fixed operational code. A stop a driver types by hand can
never become one, whatever it is called.
"""
from fastapi import HTTPException

OUT_REACHED, OUT_DONE = "immigration_out_reached", "immigration_out_completed"
IN_REACHED, IN_DONE = "immigration_in_reached", "immigration_in_completed"
NAMES = {
    OUT_REACHED: "Reached outbound immigration",
    OUT_DONE: "Completed outbound immigration",
    IN_REACHED: "Reached inbound immigration",
    IN_DONE: "Completed inbound immigration",
}
TYPE = "immigration"
FOREIGN_GOING = "FOREIGN_GOING"


def is_checkpoint(stop) -> bool:
    return str(stop.get("type") or "").strip().lower() == TYPE or stop.get("id") in NAMES


def codes(classification, *, outbound: bool, inbound: bool) -> list:
    """The checkpoints of one trip. Coastal and unclassified vessels have none."""
    if classification != FOREIGN_GOING:
        return []
    return [OUT_REACHED, OUT_DONE] * outbound + [IN_REACHED, IN_DONE] * inbound


def stop(code: str) -> dict:
    return {"id": code, "name": NAMES[code], "address": None, "lat": None, "lng": None, "type": TYPE}


def require_order(stops, stop_id, reached) -> None:
    """Refuse a step taken before an earlier checkpoint, or a stop after inbound immigration."""
    ids = [str(s.get("id")) for s in stops]
    if stop_id not in ids:
        return
    at = ids.index(stop_id)
    for earlier in ids[:at]:
        if earlier in NAMES and earlier not in reached:
            raise HTTPException(409, f"Record '{NAMES[earlier]}' first.")
    if stop_id not in NAMES and any(later in NAMES and later in reached for later in ids[at + 1:]):
        raise HTTPException(409, "Inbound immigration is already recorded, so earlier stops are closed.")


def require_open_for_stops(reached) -> None:
    if IN_REACHED in reached:
        raise HTTPException(409, "Inbound immigration is already recorded, so no more stops can be added.")


def known_facility_id(db, port_id, name):
    """The published welfare facility this stop names exactly, at this port. Never a near match."""
    from sqlalchemy import func
    from app.db.models.welfare_facility import WelfareFacility, WelfareFacilityPortLink

    if not port_id:
        return None
    rows = db.query(WelfareFacility.id).join(
        WelfareFacilityPortLink, WelfareFacilityPortLink.facility_id == WelfareFacility.id
    ).filter(
        WelfareFacilityPortLink.port_id == port_id, WelfareFacility.publication_state == "PUBLISHED",
        WelfareFacility.archived_at.is_(None),
        func.lower(func.trim(WelfareFacility.canonical_name)) == name.strip().lower(),
    ).distinct().limit(2).all()
    return rows[0].id if len(rows) == 1 else None
