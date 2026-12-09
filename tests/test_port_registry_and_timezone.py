"""Module 14: port registry lifecycle (GAP-PM-01/02/04, F14-01, M14-01) and
per-record timezone handling (TZ-02/03/07/12, F14-02)."""

import unittest
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

import app.db.base  # noqa: F401
from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.api.v1.routes_ports import (
    PortRulesIn, RegistryPortIn, RegistryPortPatch, RuleItem, create_registry_port,
    get_ports, list_port_registry, update_port_rules, update_registry_port,
)
from app.api.v1.routes_vessels import vessel_out
from app.db.models.agent_profile import AgentProfile
from app.db.models.port import Port
from app.db.models.port_rule import PortRule
from app.db.models.shipping_company import CompanyAuditEvent
from app.db.models.user import User
from app.db.models.vessel import Vessel
from app.db.models.vessel_call import VesselCall
from app.db.session import engine
from app.services.port_time import as_port_local, resolve_port_timezone


class WallClockTests(unittest.TestCase):
    zone = ZoneInfo("America/New_York")

    def test_nonexistent_wall_time_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "does not exist"):
            as_port_local(datetime(2026, 3, 8, 2, 30), self.zone)

    def test_ambiguous_wall_time_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "occurs twice"):
            as_port_local(datetime(2026, 11, 1, 1, 30), self.zone)

    def test_explicit_offset_keeps_its_instant_in_the_fold(self):
        early = as_port_local(datetime.fromisoformat("2026-11-01T01:30:00-04:00"), self.zone)
        late = as_port_local(datetime.fromisoformat("2026-11-01T01:30:00-05:00"), self.zone)
        self.assertEqual(late.timestamp() - early.timestamp(), 3600)

    def test_ordinary_wall_time_round_trips(self):
        value = as_port_local(datetime(2026, 8, 1, 9, 0), ZoneInfo("Asia/Kolkata"))
        self.assertEqual(value.utcoffset().total_seconds(), 5.5 * 3600)

    def test_missing_zone_is_not_inferred_from_the_name(self):
        with self.assertRaises(ValueError):
            resolve_port_timezone("Dubai Port", None)


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.connection = engine.connect()
        self.trans = self.connection.begin()
        self.db = Session(bind=self.connection)
        self.suffix = uuid.uuid4().hex[:8]
        self.admin = User(email=f"sa-{self.suffix}@example.com", hashed_password="x", role="superadmin")
        self.agent = User(email=f"ag-{self.suffix}@example.com", hashed_password="x", role="agent")
        self.aggregator = User(email=f"agg-{self.suffix}@example.com", hashed_password="x", role="aggregator")
        self.db.add_all([self.admin, self.agent, self.aggregator])
        self.db.flush()

    def tearDown(self):
        self.db.close()
        self.trans.rollback()
        self.connection.close()

    def _create(self, name=None, **extra):
        body = dict(name=name or f"Harbour {self.suffix}", timezone="Europe/London",
                    country_code="GB", evidence_reference="Registry ticket 42", **extra)
        return create_registry_port(RegistryPortIn(**body), self.db, self.admin)

    def _patch(self, port_id, **fields):
        return update_registry_port(port_id, RegistryPortPatch(evidence_reference="Ops review 7", **fields),
                                    self.db, self.admin)

    def test_new_port_is_hidden_inactive_and_audited(self):
        row = self._create()
        self.assertEqual((row["is_active"], row["crew_visible"], row["crew_available"]), (False, False, False))
        self.assertEqual((row["timezone"], row["country_code"]), ("Europe/London", "GB"))
        audit = self.db.query(CompanyAuditEvent).filter_by(target_type="port", target_id=row["id"]).one()
        self.assertEqual(audit.action, "port_created")
        self.assertIn(row["id"], [item["id"] for item in list_port_registry(self.db, self.admin)])

    def test_only_superadmin_manages_the_registry(self):
        for user in (self.agent, self.aggregator):
            with self.assertRaises(HTTPException) as error:
                list_port_registry(self.db, user)
            self.assertEqual(error.exception.status_code, 403)

    def test_duplicate_identity_and_invalid_zone_are_rejected(self):
        self._create()
        with self.assertRaises(HTTPException) as error:
            self._create(name=f"Port of Harbour {self.suffix}")
        self.assertEqual(error.exception.status_code, 409)
        with self.assertRaises(HTTPException) as error:
            create_registry_port(RegistryPortIn(name=f"Other {self.suffix}", timezone="Mars/Base",
                                                country_code="GB", evidence_reference="Ticket 9"),
                                 self.db, self.admin)
        self.assertEqual(error.exception.status_code, 422)

    def test_publication_requires_activation_and_lifecycle_keeps_the_id(self):
        port_id = self._create()["id"]
        with self.assertRaises(HTTPException) as error:
            self._patch(port_id, crew_visible=True)
        self.assertEqual(error.exception.status_code, 409)
        row = self._patch(port_id, is_active=True, crew_visible=True)
        self.assertTrue(row["crew_available"])
        listed = {item["id"]: item for item in get_ports(self.db)}
        self.assertTrue(listed[port_id]["crew_available"])
        row = self._patch(port_id, is_active=False)
        self.assertEqual((row["id"], row["crew_available"]), (port_id, False))
        self.assertNotIn(port_id, {item["id"] for item in get_ports(self.db)})
        self.assertIsNotNone(self.db.get(Port, port_id))

    def test_display_rename_keeps_identity_and_clock(self):
        port_id = self._create()["id"]
        port = self.db.get(Port, port_id)
        code, key = port.code, port.canonical_key
        row = self._patch(port_id, name=f"Harbour Revised {self.suffix}")
        self.assertEqual((row["code"], port.canonical_key), (code, key))
        self.assertEqual(row["timezone"], "Europe/London")
        audit = self.db.query(CompanyAuditEvent).filter_by(target_id=port_id, action="port_updated").one()
        self.assertNotEqual(audit.before_state["name"], audit.after_state["name"])
        self.assertEqual(audit.after_state["code"], code)

    def test_display_names_cannot_alias_another_port_identity(self):
        port_id = self._create()["id"]
        other_id = self._create(name=f"Other {self.suffix}")["id"]
        with self.assertRaises(HTTPException) as renamed:
            self._patch(port_id, name=f"Port of Other {self.suffix}")
        self.assertEqual(renamed.exception.status_code, 409)
        new_name = f"Renamed Harbour {self.suffix}"
        self._patch(port_id, name=new_name)
        with self.assertRaises(HTTPException) as duplicate:
            self._create(name=f"Port of Renamed Harbour {self.suffix}")
        self.assertEqual(duplicate.exception.status_code, 409)
        self.assertNotEqual(port_id, other_id)

    def test_ambiguous_legacy_display_alias_cannot_expose_private_rules(self):
        from app.api.v1.routes_ports import get_port_rules, _agency_rules_for

        port_id = self._create()["id"]
        other_id = self._create(name=f"Other {self.suffix}")["id"]
        port = self.db.get(Port, port_id)
        self.db.get(Port, other_id).name = f"Port of {port.name}"
        self.db.add(AgentProfile(user_id=self.agent.id, agency_name="Agency", location="Port",
                                assigned_port=port.code, agency_rules=[{"title": "Private"}]))
        self.db.flush()
        self.db.refresh(self.agent)
        self.assertEqual(_agency_rules_for(self.db, self.agent, port_name=port.code), [])
        with self.assertRaises(HTTPException) as unavailable:
            get_port_rules(port.code, db=self.db, viewer=self.agent)
        self.assertEqual(unavailable.exception.status_code, 409)

    def test_zone_updates_every_alias_and_audits_shared_config(self):
        port_id = self._create()["id"]
        port = self.db.get(Port, port_id)
        self.db.add(PortRule(port_name=port.name, timezone="Europe/London", rules=[]))
        self.db.flush()
        aliases = self.db.query(PortRule).filter(PortRule.port_name.in_([port.code, port.name]))
        self.assertEqual(aliases.count(), 2)
        self._patch(port_id, timezone="UTC")
        self.assertEqual({r.timezone for r in aliases}, {"UTC"})
        update_port_rules(port.code, PortRulesIn(timezone="Asia/Kolkata", opening_time="06:00"), self.db, self.admin)
        self.assertEqual({r.timezone for r in aliases}, {"Asia/Kolkata"})
        audit = self.db.query(CompanyAuditEvent).filter_by(target_id=port_id, action="port_rules_updated").one()
        self.assertEqual(audit.actor_user_id, self.admin.id)
        self.assertEqual(audit.before_state["timezone"], "UTC")
        self.assertEqual(audit.after_state["opening_time"], "06:00")

    def test_zone_correction_is_validated_and_never_cleared(self):
        port_id = self._create()["id"]
        self.assertEqual(self._patch(port_id, timezone="Europe/Dublin")["timezone"], "Europe/Dublin")
        port = self.db.get(Port, port_id)
        with self.assertRaises(HTTPException) as error:
            update_port_rules(port.code, PortRulesIn(timezone=""), self.db, self.admin)
        self.assertEqual(error.exception.status_code, 400)

    def test_superadmin_cannot_create_a_shared_row_without_a_zone(self):
        port = Port(name=f"Bare {self.suffix}", code=f"bare_{self.suffix}", is_active=True)
        self.db.add(port)
        self.db.flush()
        with self.assertRaises(HTTPException) as error:
            update_port_rules(port.code, PortRulesIn(opening_time="08:00"), self.db, self.admin)
        self.assertEqual(error.exception.status_code, 400)

    def test_aggregator_cannot_write_shared_rules(self):
        port_id = self._create()["id"]
        with self.assertRaises(HTTPException) as error:
            update_port_rules(self.db.get(Port, port_id).code, PortRulesIn(opening_time="08:00"),
                              self.db, self.aggregator)
        self.assertEqual(error.exception.status_code, 403)

    def test_agent_profile_write_never_creates_a_shared_row(self):
        port = Port(name=f"Rule-less {self.suffix}", code=f"ruleless_{self.suffix}", is_active=True)
        self.db.add(port)
        self.db.flush()
        self.db.add(AgentProfile(user_id=self.agent.id, agency_name="A", location="P",
                                 assigned_port=port.code))
        self.db.flush()
        self.db.refresh(self.agent)
        with self.assertRaises(HTTPException):  # no zone yet: the clock is refused, the profile is saved
            update_port_rules(port.code, PortRulesIn(rules=[RuleItem(title="T", description="D", icon_type="policy")]),
                              self.db, self.agent)
        self.assertEqual(self.db.query(PortRule).filter(PortRule.port_name.in_([port.code, port.name])).count(), 0)
        self.assertEqual(self.agent.agent_profile.agency_rules[0]["title"], "T")

    def test_legacy_rows_keep_visakhapatnam_only_crew_exposure(self):
        if self.db.query(Port).filter(Port.canonical_key == "visakhapatnam").first():
            self.skipTest("database already holds a Visakhapatnam port")
        vizag = Port(name="Visakhapatnam", code="port_visakhapatnam", is_active=True, crew_visible=None)
        other = Port(name=f"Kakinada {self.suffix}", code=f"kk_{self.suffix}", is_active=True, crew_visible=None)
        self.db.add_all([vizag, other])
        self.db.flush()
        # The ORM default fills an explicit None on insert; legacy rows are NULL via DDL.
        vizag.crew_visible = other.crew_visible = None
        self.db.flush()
        self.db.add(PortRule(port_name=other.code, timezone="Asia/Kolkata"))
        self.db.flush()
        listed = {item["id"]: item["crew_available"] for item in get_ports(self.db)}
        self.assertEqual((listed[vizag.id], listed[other.id]), (True, False))


class VesselCallZoneTests(unittest.TestCase):
    def setUp(self):
        self.connection = engine.connect()
        self.trans = self.connection.begin()
        self.db = Session(bind=self.connection)

    def tearDown(self):
        self.db.close()
        self.trans.rollback()
        self.connection.close()

    def test_vessel_out_carries_port_name_and_the_call_snapshot(self):
        suffix = uuid.uuid4().hex[:8]
        port = Port(name=f"Snap {suffix}", code=f"snap_{suffix}", is_active=True)
        self.db.add(port)
        self.db.flush()
        self.db.add(PortRule(port_name=port.code, timezone="Asia/Dubai"))
        vessel = Vessel(name="MV Zone", imo_number=f"9{suffix[:6]}", vessel_type="Tanker", status="Active")
        self.db.add(vessel)
        self.db.flush()
        self.db.add(VesselCall(vessel_id=vessel.id, port_id=port.id, port_name=port.code,
                               vessel_name=vessel.name, port_timezone="Asia/Kolkata"))
        self.db.flush()
        self.db.refresh(vessel)
        out = vessel_out(vessel)
        # A later registry correction (Dubai) does not move the call's own zone.
        self.assertEqual((out.port_name, out.call_port_timezone), (port.code, "Asia/Kolkata"))


if __name__ == "__main__":
    unittest.main()
