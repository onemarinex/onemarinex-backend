"""page_all must not order by JSON columns (production 500 on /superadmin/tracking/magic-links)."""
import unittest

from app.db.models.cab_booking import CabBooking
from app.db.models.driver_magic_link import DriverMagicLink
from app.db.session import SessionLocal, engine
from app.services.collection_pages import page_all


@unittest.skipUnless(engine.dialect.name == "postgresql", "PostgreSQL has no JSON ordering operator")
class JsonColumnPaging(unittest.TestCase):
    def test_a_selected_json_column_is_not_used_for_ordering(self):
        with SessionLocal() as db:
            query = (db.query(DriverMagicLink.id, DriverMagicLink.itinerary_stops, CabBooking.booking_id)
                     .join(CabBooking, DriverMagicLink.booking_id == CabBooking.id)
                     .order_by(DriverMagicLink.id.desc()))
            sql = str(query.statement.compile(dialect=engine.dialect))
            rows = page_all(query, collection="tests.json_paging", label="Links")  # raised before the fix
            self.assertIsInstance(rows, list)
            self.assertIn("itinerary_stops", sql)


if __name__ == "__main__":
    unittest.main()
