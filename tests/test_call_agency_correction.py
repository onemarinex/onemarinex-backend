"""G04/D05: Super Admin agency/port correction of a call is atomic and audited.

PostgreSQL only; every test runs inside a rolled-back transaction.
"""
import unittest
import uuid

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.db.models.agent_profile import AgentProfile
from app.db.models.cab_booking import CabBooking
from app.db.models.call_agency_correction import CallAgencyCorrection
from app.db.models.crew_sos import CrewSos, CrewSosTimelineEvent
from app.db.models.incident import Incident, IncidentType
from app.db.models.port import Port
from app.db.models.vessel_call import VesselCall
from app.services.call_agency_correction import correct_call_agency
from app.services.event_origin import agency_scope
from test_module_01_03_16_gates import NOW, POSTGRES, _Rolled, _uniq

REASON = "Call was opened under the wrong agency by mistake"


@unittest.skipUnless(POSTGRES, "PostgreSQL only")
class CallAgencyCorrectionTests(_Rolled):
    def setUp(self):
        super().setUp()
        self.port_a = self.port()
        self.port_b = self.port()
        self.profile.assigned_port = self.port_a.code
        self.other_profile.assigned_port = self.port_b.code
        self.profile.status = self.other_profile.status = "Active"
        self.vessel, self.call = self.vessel_with_call()
        self.call.port_id, self.call.port_name = self.port_a.id, self.port_a.name
        self.booking = self.add(CabBooking(
            booking_id=_uniq("G04"), vessel_id=self.vessel.id, vessel_call_id=self.call.id,
            agency_id=self.profile.id, port_id=self.port_a.id, port=self.port_a.name,
            pickup_address="Gate", pickup_lat=0, pickup_lng=0, drop_address="City", drop_lat=0, drop_lng=0,
            vehicle_type="ac", vehicle_name="Sedan", estimated_price=0, distance_km=1,
            status="completed", num_passengers=1))
        self.sos = self.add(CrewSos(vessel_call_id=self.call.id, vessel_id=self.vessel.id,
                                    agency_id=self.profile.id, port_id=self.port_a.id,
                                    port_name=self.port_a.name, status="CLOSED"))
        self.add(CrewSosTimelineEvent(sos_id=self.sos.id, source="system", event_type="triggered",
                                      label="SOS triggered", event_time=NOW))
        self.incident = self.add(Incident(type=list(IncidentType)[0], title="t", description="d",
                                          vessel_call_id=self.call.id, agency_id=self.profile.id,
                                          port_id=self.port_a.id))
        # An earlier, ended call of the same vessel belongs to nobody's correction.
        self.earlier = self.add(VesselCall(vessel_id=self.vessel.id, agency_id=self.profile.id,
                                           vessel_name=self.vessel.name, agency_name=self.profile.agency_name,
                                           port_id=self.port_a.id, status="COMPLETED",
                                           started_at=NOW, ended_at=NOW))

    def add(self, row):
        self.db.add(row)
        self.db.flush()
        return row

    def port(self):
        key = _uniq("port").lower()
        return self.add(Port(name=key.title(), code=key, canonical_key=key, is_active=True))

    def correct(self, **overrides):
        args = dict(call_id=self.call.id, to_agency_id=self.other_profile.id, to_port_id=self.port_b.id,
                    reason=REASON, actor=self.admin)
        args.update(overrides)
        args.setdefault("expected_revision", self.db.query(CallAgencyCorrection).filter_by(vessel_call_id=args["call_id"]).count())
        args.setdefault("evidence_reference", "PORT-REGISTER")
        return correct_call_agency(self.db, **args)

    def visible_bookings(self, agency_id):
        return {b.id for b in self.db.query(CabBooking).filter(
            CabBooking.vessel_call_id == self.call.id, agency_scope(CabBooking, agency_id))}

    def test_correction_moves_access_and_keeps_prior_values_in_the_audit(self):
        self.call.vessel_classification = "COASTAL"
        self.db.flush()
        booking_ref, timeline_before = self.booking.booking_id, len(self.sos.timeline)
        self.assertEqual(self.visible_bookings(self.profile.id), {self.booking.id})

        audit = self.correct()

        for row in (self.call, self.booking, self.sos, self.incident, self.vessel, self.earlier):
            self.db.refresh(row)
        self.assertEqual((self.call.agency_id, self.call.port_id), (self.other_profile.id, self.port_b.id))
        self.assertEqual(self.call.agency_name, self.other_profile.agency_name)
        self.assertEqual(self.call.vessel_classification, "COASTAL")
        for row in (self.booking, self.sos, self.incident):
            self.assertEqual((row.agency_id, row.port_id), (self.other_profile.id, self.port_b.id))
        self.assertEqual(self.vessel.agent_id, self.other.id)
        # Wrong agency loses access at once; the corrected one gains it.
        self.assertEqual(self.visible_bookings(self.profile.id), set())
        self.assertEqual(self.visible_bookings(self.other_profile.id), {self.booking.id})
        # Identifiers, text stamps, event history and unrelated calls are untouched.
        self.assertEqual(self.booking.booking_id, booking_ref)
        self.assertEqual(self.booking.port, self.port_a.name)
        self.assertEqual(self.sos.port_name, self.port_a.name)
        self.assertEqual(len(self.sos.timeline), timeline_before)
        self.assertEqual((self.earlier.agency_id, self.earlier.port_id), (self.profile.id, self.port_a.id))
        # The audit proves the original stamps.
        self.assertEqual((audit.from_agency_id, audit.to_agency_id), (self.profile.id, self.other_profile.id))
        self.assertEqual(audit.previous["call"]["agency_id"], self.profile.id)
        self.assertEqual(audit.previous["cab_bookings"],
                         [{"id": self.booking.id, "agency_id": self.profile.id, "port_id": self.port_a.id}])
        self.assertEqual(audit.previous["crew_sos_requests"][0]["id"], self.sos.id)
        self.assertEqual(audit.previous["vessel"]["agent_id"], self.agent.id)

    def test_without_a_port_the_agency_assigned_port_is_used(self):
        audit = self.correct(to_port_id=None)
        self.assertEqual(audit.to_port_id, self.port_b.id)

    def test_rows_stamped_to_another_agency_are_not_moved(self):
        stranger = self.add(AgentProfile(user_id=self.user("agent").id, agency_name=_uniq("Agency"),
                                         location="Port", assigned_port=self.port_a.code, status="Active"))
        self.booking.agency_id = stranger.id
        self.db.flush()
        audit = self.correct()
        self.db.refresh(self.booking)
        self.assertEqual(self.booking.agency_id, stranger.id)
        self.assertEqual(audit.previous["cab_bookings"], [])

    def assert_refused(self, status, **overrides):
        with self.assertRaises(HTTPException) as refused:
            self.correct(**overrides)
        self.assertEqual(refused.exception.status_code, status)
        self.db.refresh(self.call)
        self.db.refresh(self.booking)
        self.assertEqual((self.call.agency_id, self.booking.agency_id), (self.profile.id, self.profile.id))
        self.assertEqual(self.db.query(CallAgencyCorrection).filter_by(vessel_call_id=self.call.id).count(), 0)

    def test_agency_not_assigned_to_the_port_is_refused_and_writes_nothing(self):
        self.assert_refused(422, to_port_id=self.port_a.id)

    def test_inactive_agency_is_refused(self):
        self.other_profile.status = "Inactive"
        self.db.flush()
        self.assert_refused(409)

    def test_reason_is_required(self):
        self.assert_refused(422, reason="oops")

    def test_no_change_is_refused(self):
        self.assert_refused(409, to_agency_id=self.profile.id, to_port_id=self.port_a.id)

    def test_route_is_super_admin_only_and_lists_the_audit(self):
        from app.api.v1 import routes_superadmin
        from app.api.v1.routes_auth import get_current_user
        from app.db.session import get_db

        api = FastAPI()
        api.include_router(routes_superadmin.router, prefix="/sa")
        api.dependency_overrides[get_db] = lambda: self.db
        body = {"agency_id": self.other_profile.id, "port_id": self.port_b.id, "reason": REASON, "expected_revision": 0, "evidence_reference": "PORT-REGISTER"}
        with TestClient(api) as client:
            api.dependency_overrides[get_current_user] = lambda: self.agent
            denied = client.post(f"/sa/vessel-calls/{self.call.id}/agency-correction", json=body)
            api.dependency_overrides[get_current_user] = lambda: self.admin
            done = client.post(f"/sa/vessel-calls/{self.call.id}/agency-correction", json=body)
            listed = client.get(f"/sa/vessel-calls/{self.call.id}/agency-corrections")
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(done.status_code, 201, done.text)
        self.assertEqual([r["id"] for r in listed.json()], [done.json()["id"]])
        self.assertEqual(listed.json()[0]["reason"], REASON)

    def test_agents_list_gives_the_agency_id_the_correction_needs(self):
        from app.api.v1 import routes_superadmin
        from app.api.v1.routes_auth import get_current_user
        from app.db.session import get_db

        api = FastAPI()
        api.include_router(routes_superadmin.router, prefix="/sa")
        api.dependency_overrides[get_db] = lambda: self.db
        api.dependency_overrides[get_current_user] = lambda: self.admin
        with TestClient(api) as client:
            rows = client.get("/sa/agents").json()
        row = next(r for r in rows if r["id"] == self.other.id)
        self.assertEqual(row["agency_id"], self.other_profile.id)


if __name__ == "__main__":
    unittest.main()
