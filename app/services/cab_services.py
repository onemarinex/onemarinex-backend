"""The crew ride services a port offers, and Book a Cab's fixed terms."""
from app.db.models.book_a_cab import PortCabService

BOOK_A_CAB = "book_a_cab"
BOOK_A_CAB_MINUTES = 5 * 60
# Existing services stay on; the new one is opened port by port.
DEFAULTS = {BOOK_A_CAB: False, "coordinated_transfer": True, "package_trip": True}


def port_services(db, port_id: int) -> dict:
    rows = db.query(PortCabService).filter(PortCabService.port_id == port_id)
    return {**DEFAULTS, **{row.code: row.enabled for row in rows if row.code in DEFAULTS}}
