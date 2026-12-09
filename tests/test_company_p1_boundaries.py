"""P1 current entitlement and retained history at exact interval boundaries."""
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import test_company_operations_http as fixture
from app.api.v1 import routes_company_intelligence as intelligence
from app.api.v1 import routes_company_fleet as fleet
from app.db.models.shipping_company import VesselRoleClaim
from app.db.models.vessel import Vessel
from app.services.company_fleet_declarations import boundary, DeclarationIn


class CurrentCallBoundaries(unittest.TestCase):
    tearDown = fixture.OperationsHTTP.tearDown
    headers = fixture.OperationsHTTP.headers
    request = fixture.OperationsHTTP.request

    def setUp(self):
        fixture.OperationsHTTP.setUp(self)
        self.client.app.include_router(intelligence.router, prefix="/api/v1/shipping-company/intelligence")
        self.client.app.include_router(fleet.router, prefix="/api/v1/shipping-company/fleet")
        self.call.status = "ARRIVED"
        self.db.commit()

    def test_half_open_current_scope_agrees_between_list_and_detail(self):
        point = fixture.NOW
        claim = self.db.query(VesselRoleClaim).one()
        claim.effective_start = point
        claim.effective_end = point + timedelta(hours=1)
        self.db.commit()

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return point

        base = "/api/v1/shipping-company/intelligence"
        with patch.object(intelligence, "datetime", Clock):
            current = self.request("GET", base + "/calls", self.admin).json()
            self.assertEqual([row["id"] for row in current["items"]], [self.call.id])
            detail = self.request("GET", base + f"/calls/{self.call.id}", self.admin).json()
            self.assertTrue(detail["current_port_call"])
            point += timedelta(hours=1)
            current = self.request("GET", base + "/calls", self.admin).json()
            self.assertEqual(current["items"], [])
            detail = self.request("GET", base + f"/calls/{self.call.id}", self.admin).json()
            self.assertFalse(detail["current_port_call"])

    def test_ambiguous_valid_imo_has_no_current_call_or_port_card_but_retains_history(self):
        self.vessel.imo_number = "9876505"
        self.db.add(Vessel(name="Duplicate valid IMO variant", imo_number="IMO 9876505", vessel_type="Cargo"))
        self.db.commit()
        base = "/api/v1/shipping-company/intelligence"
        self.assertEqual(self.request("GET", base + "/calls", self.admin).json()["items"], [])
        self.assertEqual(self.request("GET", base + "/ports/page", self.admin).json()["items"], [])
        self.request("GET", base + f"/ports/{self.port.id}/overview", self.admin, status=404)
        detail = self.request("GET", base + f"/calls/{self.call.id}", self.admin).json()
        self.assertFalse(detail["current_port_call"])
        historical = self.request("GET", base + "/calls?active=false", self.admin).json()
        self.assertEqual([row["id"] for row in historical["items"]], [self.call.id])


    def test_legacy_import_preview_uses_inclusive_calendar_end_and_keeps_explicit_instants(self):
        for end, expected in [
            ("2026-06-30", "2026-06-30T18:30:00Z"),
            ("2026-06-30T10:15:00+00:00", "2026-06-30T10:15:00Z"),
        ]:
            response = self.client.post("/api/v1/shipping-company/fleet/import-preview",
                headers=self.headers(self.admin),
                files={"file": ("fleet.csv", f"IMO,role,start,end\nIMO-FIXTURE,ISM_MANAGER,2026-06-01,{end}\n", "text/csv")})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["rows"][0]["effective_end"], expected)

def test_date_only_end_is_inclusive_but_explicit_timestamp_remains_exact():
    expected = datetime(2026, 6, 30, 18, 30, tzinfo=timezone.utc)
    assert boundary("2026-06-30", inclusive_end=True) == expected
    assert boundary("2026-06-30T00:00:00+05:30", inclusive_end=True) == expected - timedelta(days=1)
    assert boundary("2026-06-30") == expected - timedelta(days=1)


def test_declared_single_day_tenure_includes_the_whole_day():
    row = DeclarationIn(imo_number="9876505", vessel_name="Fixture",
        owner=True, commercial_manager=False, ism_manager=False,
        start_date="2026-06-30", end_date="2026-06-30")
    start, end = row.period("owner")
    assert end - start == timedelta(days=1)
    try:
        boundary("9999-12-31", inclusive_end=True)
    except ValueError:
        pass
    else:
        raise AssertionError("An unrepresentable inclusive boundary must be rejected")
