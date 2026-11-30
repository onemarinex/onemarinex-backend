"""Production-schema drift the code must tolerate without rewriting data.

PostgreSQL only; runs inside a rolled-back transaction.
"""
import os
import unittest
from datetime import datetime, timedelta, timezone

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.db.fleet_schema import _shape

URL = os.getenv("DATABASE_URL", "")
POSTGRES = URL.startswith("postgresql")

FRESH = ("EXCLUDE USING gist (vessel_id WITH =, role WITH =, tstzrange(effective_start, effective_end, '[)'::text) WITH &&) "
         "WHERE ((((status)::text = ANY ((ARRAY['APPROVED'::character varying, 'AUTO_ACCEPTED'::character varying])::text[])) "
         "AND (revoked_at IS NULL)))")
RESTORED = ("EXCLUDE USING gist (vessel_id WITH =, role WITH =, tstzrange(effective_start, effective_end, '[)'::text) WITH &&) "
            "WHERE ((((status)::text = ANY (ARRAY[('APPROVED'::character varying)::text, ('AUTO_ACCEPTED'::character varying)::text])) "
            "AND (revoked_at IS NULL)))")


class FleetGuardShapeTests(unittest.TestCase):
    def test_dump_restored_spelling_matches(self):
        self.assertEqual(_shape(FRESH), _shape(RESTORED))

    def test_real_differences_still_fail(self):
        self.assertNotEqual(_shape(FRESH), _shape(FRESH.replace("'AUTO_ACCEPTED'", "'PENDING'")))
        self.assertNotEqual(_shape(FRESH), _shape(FRESH.replace("vessel_id", "fleet_identity_key")))
        self.assertNotEqual(_shape(FRESH), _shape(FRESH.replace(" AND (revoked_at IS NULL)", "")))
        self.assertNotEqual(_shape(FRESH), _shape(None))


@unittest.skipUnless(POSTGRES, "PostgreSQL only")
class NaiveShorePassColumnTests(unittest.TestCase):
    """Production stores vessel_crew.shore_pass_valid_upto without a time zone."""

    def test_value_round_trips_as_the_same_utc_instant(self):
        from app.db.models.vessel_crew import VesselCrew

        engine = create_engine(URL)
        with engine.connect() as conn:
            outer = conn.begin()
            conn.execute(text("CREATE TEMP TABLE vc_naive (id serial primary key, shore_pass_valid_upto timestamp)"))
            column = VesselCrew.__table__.c.shore_pass_valid_upto
            from sqlalchemy import Column, Integer, MetaData, Table
            table = Table("vc_naive", MetaData(), Column("id", Integer, primary_key=True),
                          Column("shore_pass_valid_upto", column.type))
            ist = timezone(timedelta(hours=5, minutes=30))
            sent = datetime(2026, 12, 1, 17, 0, tzinfo=ist)
            conn.execute(table.insert().values(shore_pass_valid_upto=sent))
            got = conn.execute(table.select()).one().shore_pass_valid_upto
            stored = conn.execute(text("SELECT shore_pass_valid_upto FROM vc_naive")).scalar()
            outer.rollback()
        self.assertEqual(got, sent)
        self.assertEqual(got.tzinfo, timezone.utc)
        self.assertEqual(stored, datetime(2026, 12, 1, 11, 30))  # stored as UTC wall time


if __name__ == "__main__":
    unittest.main()
