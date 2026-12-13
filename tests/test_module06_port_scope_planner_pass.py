"""Module 06: F06-05 port scope, F06-06 venue detail/time, F06-08 planner bound,
F06-09 app pass card vs movement.

Runs against the configured database inside a transaction that is always
rolled back, so it leaves no rows behind.
"""
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import app.db.base  # noqa: F401
from fastapi import HTTPException
from sqlalchemy.orm import Session

import app.api.v1.routes_itinerary as itinerary
from app.api.v1.routes_crew import ShorePassOut, verify_shorepass
from app.api.v1.routes_facilities import get_facility_by_id, get_massage_wellness
from app.api.v1.routes_sightseeing import get_single_sightseeing
from app.db.models.port import Port
from app.db.models.port_rule import PortRule
from app.db.models.shore_pass import ShorePass
from app.db.models.vendors import Vendors
from app.db.session import engine
from app.services.crew_ashore import crew_ashore_breakdown

import test_shore_pass_scoping as scoped

CREW = SimpleNamespace(role="crew", id=0)
ADMIN = SimpleNamespace(role="superadmin", id=0)
TAGS = ["food", "pubs", "sightseeing", "shopping", "relax", "massage"]


def _stop(i, tags, rating, dwell=1.0):
    return itinerary.ItineraryStop(vendor_id=i, name=f"S{i}", category="restaurant", tags=tags,
                                   avg_time_hours=dwell, distance_from_port=1.0, rating=rating)


class CandidatePoolBound(unittest.TestCase):
    def test_pool_is_constant_in_catalogue_size_and_keeps_rank_and_tags(self):
        requested = ["food", "pubs", "explore_places"]
        for n in (20, 200, 1000):
            stops = [_stop(i, [TAGS[i % 3] if i % 7 else "explore_places"], rating=5 - i / n) for i in range(n)]
            pool = itinerary.bound_candidate_pool(stops, requested, hours=5)
            self.assertLessEqual(len(pool), 2 * itinerary.POOL_PER_TAG + itinerary.POOL_PER_MULTI_VISIT_TAG)
            # Ranking order preserved, and the best-ranked venue of every tag kept.
            self.assertEqual(pool, [s for s in stops if s in pool])
            for tag in requested:
                self.assertIn(next(s for s in stops if tag in s.tags), pool)

    def test_stop_longer_than_the_whole_leave_never_takes_a_slot(self):
        pool = itinerary.bound_candidate_pool(
            [_stop(1, ["food"], 5, dwell=9), _stop(2, ["food"], 4)], ["food"], hours=2)
        self.assertEqual([s.vendor_id for s in pool], [2])


class Module06Db(unittest.TestCase):
    def setUp(self):
        self.connection = engine.connect()
        self.trans = self.connection.begin()
        self.db = Session(bind=self.connection)

    def tearDown(self):
        self.db.close()
        self.trans.rollback()
        self.connection.close()

    def port(self, visible=True, active=True, zone="Asia/Kolkata"):
        sfx = uuid.uuid4().hex[:8]
        port = Port(name=f"Mod Six {sfx}", code=f"mod_six_{sfx}", is_active=active, crew_visible=visible)
        self.db.add(port); self.db.flush()
        if zone:
            self.db.add(PortRule(port_name=port.code, rules=[], timezone=zone)); self.db.flush()
        return port

    def vendor(self, port, i=0, category="massage", status="Active", tags=None, hours=("09:00", "22:00")):
        v = Vendors(port_id=port.id, name=f"V{i}", location_name="x", distance_from_port=1 + (i % 10),
                    rating=round(2 + (i * 37 % 30) / 10, 1), lat=17.7 + i * 1e-4, lng=83.3, phone="1",
                    email="v@x", category=category, status=status,
                    other_information={"tags": tags or [], "open_time": hours[0], "close_time": hours[1]})
        self.db.add(v); self.db.flush()
        return v

    # ── F06-05 ──
    def test_crew_facility_list_needs_a_crew_available_port(self):
        good, hidden, other = self.port(), self.port(visible=False), self.port()
        mine, theirs = self.vendor(good), self.vendor(other)
        hidden_vendor = self.vendor(hidden)
        listed = get_massage_wellness(port_id=good.id, db=self.db, current_user=CREW)
        self.assertEqual([f.id for f in listed], [mine.id])
        self.assertEqual(listed[0].port_timezone, "Asia/Kolkata")
        for port_id, code in ((None, 422), (hidden.id, 409), (10**9, 404)):
            with self.assertRaises(HTTPException) as denied:
                get_massage_wellness(port_id=port_id, db=self.db, current_user=CREW)
            self.assertEqual(denied.exception.status_code, code)
        # Staff keep the unscoped admin view.
        ids = {f.id for f in get_massage_wellness(port_id=None, db=self.db, current_user=ADMIN)}
        self.assertTrue({mine.id, theirs.id, hidden_vendor.id} <= ids)
        with self.assertRaises(HTTPException) as denied:
            get_facility_by_id(hidden_vendor.id, db=self.db, current_user=CREW)
        self.assertEqual(denied.exception.status_code, 404)
        self.assertEqual(get_facility_by_id(hidden_vendor.id, db=self.db, current_user=ADMIN).id, hidden_vendor.id)

    def test_planner_rejects_missing_unknown_hidden_and_zone_less_ports(self):
        good, hidden, zoneless = self.port(), self.port(visible=False), self.port(zone=None)
        own = self.vendor(good, category="restaurant", tags=["food"])
        self.vendor(self.port(), category="restaurant", tags=["food"])
        catalog = itinerary.itinerary_catalog(port_id=None, port=good.name, tags=None, db=self.db)
        self.assertEqual([s.vendor_id for s in catalog.vendors], [own.id])
        for kwargs, code in (({}, 422), ({"port": "nowhere-port-xyz"}, 404),
                             ({"port_id": hidden.id}, 409), ({"port_id": zoneless.id}, 409)):
            with self.assertRaises(HTTPException) as denied:
                itinerary.itinerary_catalog(port_id=kwargs.get("port_id"), port=kwargs.get("port"), tags=None, db=self.db)
            self.assertEqual(denied.exception.status_code, code)
            with self.assertRaises(HTTPException) as denied:
                itinerary.suggest_itinerary(itinerary.ItinerarySuggestIn(hours=4, tags=["food"], **kwargs), db=self.db)
            self.assertEqual(denied.exception.status_code, code)

    # ── F06-06 ──
    def test_inactive_sightseeing_detail_is_gone_and_hours_carry_the_port_zone(self):
        port = self.port(zone="Europe/London")
        live = self.vendor(port, category="sightseeing")
        dead = self.vendor(port, 1, category="sightseeing", status="Inactive")
        detail = get_single_sightseeing(live.id, db=self.db)
        self.assertEqual((detail["open_time"], detail["port_timezone"]), ("09:00", "Europe/London"))
        self.assertIsNone(detail["timings"])
        with self.assertRaises(HTTPException) as gone:
            get_single_sightseeing(dead.id, db=self.db)
        self.assertEqual(gone.exception.status_code, 404)

    # ── F06-08 ──
    def test_planner_work_is_bounded_and_results_stay_open_and_tagged(self):
        stats = {}
        for n in (200, 1000):
            port = self.port()
            for i in range(n):
                closed = i % 5 == 0  # evening-only: shut for a 14:00-19:00 leave
                self.vendor(port, i, category="restaurant", tags=[TAGS[i % 6], TAGS[i * 7 % 6]],
                            hours=("21:00", "23:00") if closed else ("09:00", "22:00"))
            closed_ids = {v.id for v in self.db.query(Vendors).filter(Vendors.port_id == port.id)
                          if v.other_information["open_time"] == "21:00"}
            sizes = []
            real = itinerary.pack_itinerary

            def spy(candidates, **kw):
                sizes.append(len(candidates))
                return real(candidates=candidates, **kw)

            body = itinerary.ItinerarySuggestIn(port_id=port.id, hours=5, start_time="14:00", tags=["food", "sightseeing"])
            with patch.object(itinerary, "pack_itinerary", side_effect=spy):
                started = time.perf_counter()
                first = itinerary.suggest_itinerary(body, db=self.db)
                elapsed = time.perf_counter() - started
                again = itinerary.suggest_itinerary(body, db=self.db)
            stats[n] = (max(sizes), elapsed)
            self.assertTrue(first.itineraries)
            self.assertEqual([[s.vendor_id for s in o.stops] for o in first.itineraries],
                             [[s.vendor_id for s in o.stops] for o in again.itineraries])
            for option in first.itineraries:
                self.assertLessEqual(option.total_hours, 5)
                tags_seen = [t for s in option.stops for t in itinerary.get_matching_tags_for_stop(s, ["food", "sightseeing"])]
                self.assertEqual(len(tags_seen), len(set(tags_seen)))  # diversity rule
                for stop in option.stops:
                    self.assertNotIn(stop.vendor_id, closed_ids)
                    self.assertTrue("14:00" <= stop.scheduled_arrival[11:16] and stop.scheduled_departure[11:16] <= "22:00")
        bound = 2 * itinerary.POOL_PER_TAG
        self.assertLessEqual(stats[200][0], bound)
        self.assertLessEqual(stats[1000][0], bound)  # 5x catalogue, same candidate bound
        print(f"\nF06-08 benchmark: {stats}")

    # ── F06-09 ──
    def test_verifying_the_app_card_records_no_movement(self):
        scoped.ShorePassScopingTests.PORT  # noqa: B018 — reuse its fixture builder
        helper = scoped.ShorePassScopingTests.__new__(scoped.ShorePassScopingTests)
        helper.db = self.db
        _, shore_pass = helper.make_agency_with_request()
        profile_id = shore_pass.crew_profile_id
        from app.db.models.crew_profile import CrewProfile
        crew_user_id = self.db.get(CrewProfile, profile_id).user_id
        crew = SimpleNamespace(id=crew_user_id, role="crew")
        result = verify_shorepass(shore_pass.id, db=self.db, current_user=crew)
        self.assertEqual((result.status, result.is_verified), ("approved", True))
        self.assertIsNone(result.out_time)
        self.assertIsNone(result.in_time)
        self.assertIsNotNone(result.expires_at)
        card = ShorePassOut.model_validate(result)
        self.assertEqual((card.card_type, card.movement_evidence), ("app_eligibility", False))
        self.assertNotIn(profile_id, crew_ashore_breakdown(self.db, [profile_id]).named)


if __name__ == "__main__":
    unittest.main()
