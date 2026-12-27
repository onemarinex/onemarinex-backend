import unittest
from datetime import timedelta
import test_company_operations_http as fixture
from app.api.v1 import (
    routes_company_disclosure as disclosure,
    routes_company_reports as reports,
)
from app.db.models.incident import Incident, IncidentNote, IncidentType
from app.db.models.company_disclosure import (
    CompanyDisclosureRequest,
)
from app.db.models.shipping_company import CompanyUserMembership, VesselRoleClaim
from app.db.models.cab_booking import CabBooking


class DisclosureHTTP(unittest.TestCase):
    tearDown = fixture.OperationsHTTP.tearDown
    headers = fixture.OperationsHTTP.headers
    request = fixture.OperationsHTTP.request
    booking = fixture.OperationsHTTP.booking

    def setUp(self):
        fixture.OperationsHTTP.setUp(self)
        self.client.app.include_router(
            disclosure.company_router, prefix="/api/v1/shipping-company"
        )
        self.client.app.include_router(
            disclosure.admin_router, prefix="/api/v1/superadmin"
        )
        self.client.app.include_router(
            reports.router, prefix="/api/v1/shipping-company/report-centre"
        )
        self.case = Incident(
            incident_id="FIXTURE-CASE",
            type=IncidentType.CREW,
            title="Sensitive case",
            description="PRIVATE DESCRIPTION",
            vessel_id=self.vessel.id,
            vessel_call_id=self.call.id,
            agency_id=self.agency.id,
            context_resolution="CONFIRMED_AGENCY",
            created_at=fixture.NOW,
        )
        self.db.add(self.case)
        self.db.flush()
        self.note = IncidentNote(
            incident_id=self.case.id, note="Alice private note", created_at=fixture.NOW
        )
        self.db.add(self.note)
        self.db.commit()

    def escalation(self):
        return self.request(
            "POST",
            "/api/v1/superadmin/safety-escalations",
            self.sa,
            {
                "source_kind": "INCIDENT",
                "source_id": self.case.id,
                "company_id": self.company.id,
                "summary": "Approved limited case summary",
                "urgency": "HIGH",
            },
            201,
        ).json()["id"]

    def ask(self, escalation_id):
        return self.request(
            "POST",
            "/api/v1/shipping-company/disclosure-requests",
            self.admin,
            {
                "source_kind": "CASE",
                "source_id": escalation_id,
                "fields": ["case.title", "case.description", "case.status", "notes"],
                "reason": "Company needs reviewed case information",
                "event_start": fixture.JAN.isoformat(),
                "event_end": (fixture.NOW + timedelta(hours=2)).isoformat(),
            },
            201,
        ).json()["id"]

    def review(self, request_id, **extra):
        body = {
            "action": "APPROVE",
            "fields": ["case.title", "case.status", "notes"],
            "reason": "Release only reviewed fields and redacted notes",
            "note_ids": [self.note.id],
            "redact_terms": ["Alice"],
            "expires_at": (fixture.NOW + timedelta(hours=1)).isoformat(),
        }
        body.update(extra)
        if body["action"] == "APPROVE":
            preview = self.request(
                "POST",
                f"/api/v1/superadmin/disclosure-requests/{request_id}/preview",
                self.sa,
                body,
            ).json()
            body["preview_sha256"] = preview["preview_sha256"]
            body["expires_at"] = preview["expires_at"]
        return self.request(
            "POST",
            f"/api/v1/superadmin/disclosure-requests/{request_id}/decision",
            self.sa,
            body,
        )

    def test_recipient_options_use_verified_tenured_companies(self):
        path = f"/api/v1/superadmin/safety-escalations/recipients?source_kind=INCIDENT&source_id={self.case.id}"
        result = self.request("GET", path, self.sa).json()
        self.assertEqual([row["id"] for row in result], [self.company.id])
        self.request("GET", path, self.admin, status=403)

    def test_monthly_call_request_can_enclose_a_shorter_port_call(self):
        self.call.started_at = fixture.JAN + timedelta(days=9)
        self.call.ended_at = fixture.JAN + timedelta(days=19)
        self.db.commit()
        result = self.request("POST", "/api/v1/shipping-company/disclosure-requests", self.admin, {
            "source_kind": "CALL", "source_id": self.call.id, "fields": ["rides.reference"],
            "reason": "Review monthly restricted records",
            "event_start": fixture.JAN.isoformat(),
            "event_end": (fixture.JAN + timedelta(days=31)).isoformat(),
        }, 201).json()
        self.assertEqual(result["status"], "REQUESTED")

    def test_only_superadmin_can_escalate_and_summary_has_no_raw_case(self):
        body = {
            "source_kind": "INCIDENT",
            "source_id": self.case.id,
            "company_id": self.company.id,
            "summary": "Approved limited case summary",
        }
        self.request(
            "POST", "/api/v1/superadmin/safety-escalations", self.agent, body, 403
        )
        e = self.escalation()
        data = self.request(
            "GET", f"/api/v1/shipping-company/safety-escalations/{e}", self.admin
        ).json()
        self.assertNotIn("PRIVATE DESCRIPTION", str(data))
        self.assertNotIn("Alice", str(data))

    def test_unescalated_case_cannot_be_requested(self):
        self.request(
            "POST",
            "/api/v1/shipping-company/disclosure-requests",
            self.admin,
            {
                "source_kind": "CASE",
                "source_id": 999,
                "fields": ["case.description"],
                "reason": "Need private information",
                "event_start": fixture.JAN.isoformat(),
                "event_end": fixture.NOW.isoformat(),
            },
            404,
        )

    def test_partial_approval_redaction_and_changed_note_fail_closed(self):
        rid = self.ask(self.escalation())
        self.review(rid)
        path = f"/api/v1/shipping-company/disclosure-requests/{rid}/data"
        data = self.request("GET", path, self.admin).json()["data"]
        self.assertNotIn("case.description", data)
        self.assertNotIn("Alice", str(data))
        self.assertIn("[redacted]", str(data))
        self.note.note = "New private content"
        self.case.description = "NEW SENSITIVE DESCRIPTION"
        self.db.commit()
        data = self.request("GET", path, self.admin).json()["data"]
        self.assertEqual(data["notes"], [])
        self.assertNotIn("NEW SENSITIVE", str(data))

    def test_expired_grant_denies_read_and_pdf(self):
        rid = self.ask(self.escalation())
        self.review(rid)
        row = self.db.get(CompanyDisclosureRequest, rid)
        row.access_expires_at = fixture.NOW - timedelta(seconds=1)
        self.db.commit()
        for suffix in ("", "?format=pdf"):
            self.request(
                "GET",
                f"/api/v1/shipping-company/disclosure-requests/{rid}/data" + suffix,
                self.admin,
                status=403,
            )

    def test_disclosure_pdf_failure_records_failure_not_download_and_retry_succeeds(self):
        """F13-04 / M13-11: no success audit without bytes; a retry records one."""
        from unittest.mock import patch
        from app.db.models.shipping_company import CompanyAuditEvent

        rid = self.ask(self.escalation())
        self.review(rid)
        path = f"/api/v1/shipping-company/disclosure-requests/{rid}/data?format=pdf"
        with patch.object(disclosure, "render", side_effect=RuntimeError("renderer down")):
            failed = self.request("GET", path, self.admin, status=500)
        self.assertNotIn("application/pdf", failed.headers.get("content-type", ""))
        retry = self.request("GET", path, self.admin)
        self.assertTrue(retry.content.startswith(b"%PDF"))
        self.assertIn("no-store", retry.headers["cache-control"])
        self.db.expire_all()
        actions = [
            (e.action, e.actor_user_id, e.target_id)
            for e in self.db.query(CompanyAuditEvent)
            .filter(CompanyAuditEvent.action.like("disclosure_download%"))
            .order_by(CompanyAuditEvent.id)
        ]
        self.assertEqual(actions, [
            ("disclosure_download_failed", self.admin.id, rid),
            ("disclosure_downloaded", self.admin.id, rid),
        ])

    def test_approval_cannot_add_unrequested_fields_or_unrelated_items(self):
        rid = self.ask(self.escalation())
        self.request(
            "POST",
            f"/api/v1/superadmin/disclosure-requests/{rid}/decision",
            self.sa,
            {
                "action": "APPROVE",
                "fields": ["crew.phone"],
                "reason": "Not requested fields must remain denied",
            },
            422,
        )
        self.request(
            "POST",
            f"/api/v1/superadmin/disclosure-requests/{rid}/decision",
            self.sa,
            {
                "action": "APPROVE",
                "fields": ["notes"],
                "note_ids": [999],
                "reason": "Unrelated case items must remain denied",
            },
            422,
        )

    def test_revoked_escalation_and_tenure_deny_existing_grant(self):
        e = self.escalation()
        rid = self.ask(e)
        self.review(rid)
        self.request(
            "DELETE", f"/api/v1/superadmin/safety-escalations/{e}", self.sa, status=204
        )
        self.request(
            "GET",
            f"/api/v1/shipping-company/disclosure-requests/{rid}/data",
            self.admin,
            status=404,
        )

    def report(self):
        self.booking()
        return self.request(
            "POST",
            "/api/v1/shipping-company/report-centre",
            self.admin,
            {
                "report_type": "FLEET",
                "start": fixture.JAN.isoformat(),
                "end": (fixture.NOW + timedelta(hours=2)).isoformat(),
            },
            201,
        ).json()

    def test_report_payload_is_frozen_and_export_is_pdf(self):
        result = self.report()
        rid = result["id"]
        original = result["payload"]
        self.db.query(CabBooking).update({"num_passengers": 77})
        self.db.commit()
        stored = self.request(
            "GET", f"/api/v1/shipping-company/report-centre/{rid}", self.admin
        ).json()
        self.assertEqual(stored["payload"], original)
        pdf = self.request(
            "GET",
            f"/api/v1/shipping-company/report-centre/{rid}/export?format=pdf",
            self.admin,
        )
        self.assertTrue(pdf.content.startswith(b"%PDF"))
        self.assertNotIn("PRIVATE DESCRIPTION", str(original))
        self.assertNotIn("sos", str(original).lower())

    def test_saved_report_retains_frozen_zone_after_registry_correction(self):
        from unittest.mock import patch
        report_id = self.report()["id"]
        before = reports.load(self.db, self.company.id, report_id).payload
        with patch.object(reports, "strict_port_timezone", return_value="UTC"):
            retained = reports.load(self.db, self.company.id, report_id)
        self.assertEqual(retained.payload, before)

    def test_report_other_company_and_removed_member_are_denied(self):
        result = self.report()
        rid = result["id"]
        self.request(
            "GET",
            f"/api/v1/shipping-company/report-centre/{rid}",
            self.other_agent,
            status=403,
        )
        self.db.query(CompanyUserMembership).filter_by(user_id=self.admin.id).update(
            {"enabled": False}
        )
        self.db.commit()
        self.request(
            "GET",
            f"/api/v1/shipping-company/report-centre/{rid}/export",
            self.admin,
            status=403,
        )

    def test_report_revoked_claim_does_not_bypass_current_access(self):
        rid = self.report()["id"]
        self.db.query(VesselRoleClaim).update({"revoked_at": fixture.NOW})
        self.db.commit()
        self.request(
            "GET",
            f"/api/v1/shipping-company/report-centre/{rid}/export",
            self.admin,
            status=404,
        )

    def test_new_lowercase_lifecycle_event_releases_only_its_generic_label(self):
        from app.db.models.incident import IncidentTimelineEvent

        eid = self.escalation()
        rid = self.request(
            "POST",
            "/api/v1/shipping-company/disclosure-requests",
            self.admin,
            {
                "source_kind": "CASE",
                "source_id": eid,
                "fields": ["timeline"],
                "reason": "Follow ordinary case progress without names",
                "event_start": fixture.JAN.isoformat(),
                "event_end": (fixture.NOW + timedelta(hours=2)).isoformat(),
            },
            201,
        ).json()["id"]
        self.review(rid, fields=["timeline"], note_ids=[])
        self.db.add(
            IncidentTimelineEvent(
                incident_id=self.case.id,
                source="system",
                event_type="resolved",
                label="Alice resolved the case",
                detail="PRIVATE agent detail",
                event_time=fixture.NOW,
            )
        )
        self.db.commit()
        data = self.request(
            "GET",
            f"/api/v1/shipping-company/disclosure-requests/{rid}/data",
            self.admin,
        ).json()["data"]
        self.assertEqual(data["timeline"][0]["text"], "Resolved")
        self.assertNotIn("Alice", str(data))
        self.assertNotIn("PRIVATE", str(data))

    def test_changed_source_requires_a_new_preview_before_approval(self):
        rid = self.ask(self.escalation())
        body = {
            "action": "APPROVE",
            "fields": ["notes"],
            "note_ids": [self.note.id],
            "reason": "Approve only the note shown in this preview",
            "expires_at": (fixture.NOW + timedelta(hours=1)).isoformat(),
        }
        path = f"/api/v1/superadmin/disclosure-requests/{rid}"
        preview = self.request("POST", path + "/preview", self.sa, body).json()
        self.note.note = "Changed source after preview"
        self.db.commit()
        self.request(
            "POST",
            path + "/decision",
            self.sa,
            dict(body, preview_sha256=preview["preview_sha256"]),
            409,
        )
        self.assertEqual(self.db.get(CompanyDisclosureRequest, rid).status, "REQUESTED")

    def test_tracking_status_filter_counts_expiry_before_pagination(self):
        rid = self.ask(self.escalation())
        self.review(rid)
        row = self.db.get(CompanyDisclosureRequest, rid)
        row.access_expires_at = fixture.NOW - timedelta(hours=1)
        self.db.commit()
        base = "/api/v1/shipping-company/disclosure-requests"
        self.assertEqual(
            self.request("GET", base + "?status=EXPIRED&limit=1", self.admin).json()[
                "total"
            ],
            1,
        )
        self.assertEqual(
            self.request("GET", base + "?status=APPROVED&limit=1", self.admin).json()[
                "total"
            ],
            0,
        )

    def call_approval(self, start, fields):
        rid = self.request(
            "POST",
            "/api/v1/shipping-company/disclosure-requests",
            self.admin,
            {
                "source_kind": "CALL",
                "source_id": self.call.id,
                "fields": fields,
                "reason": "Company needs reviewed ride information",
                "event_start": start.isoformat(),
                "event_end": (fixture.NOW + timedelta(hours=2)).isoformat(),
            },
            201,
        ).json()["id"]
        body = {
            "action": "APPROVE",
            "fields": fields,
            "reason": "Reviewed ride values only",
            "expires_at": (fixture.NOW + timedelta(hours=1)).isoformat(),
        }
        path = f"/api/v1/superadmin/disclosure-requests/{rid}"
        preview = self.request("POST", path + "/preview", self.sa, body).json()
        self.request(
            "POST", path + "/decision", self.sa,
            dict(body, preview_sha256=preview["preview_sha256"],
                 expires_at=preview["expires_at"]),
        )
        return rid, preview["data"]

    def test_pd11_call_snapshot_freezes_reviewed_rides_and_current_access_decides(self):
        start = fixture.NOW - timedelta(days=1)
        fields = ["rides.reference", "rides.pickup", "rides.destination", "rides.status"]
        r1 = self.booking(booking_id="R1", pickup_address="REVIEWED PICKUP",
                          drop_address="REVIEWED DESTINATION")
        self.booking(booking_id="R2", drop_address="OUTSIDE WINDOW",
                     created_at=fixture.NOW - timedelta(days=3))
        rid, preview = self.call_approval(start, fields)
        reviewed = [{"reference": "R1", "pickup": "REVIEWED PICKUP",
                     "destination": "REVIEWED DESTINATION", "status": "completed"}]
        self.assertEqual(preview["rides"], reviewed)
        path = f"/api/v1/shipping-company/disclosure-requests/{rid}/data"
        self.assertEqual(self.request("GET", path, self.admin).json()["data"]["rides"], reviewed)
        # Source changes and a backdated matching ride never widen the approved snapshot.
        r1.drop_address = "CHANGED AFTER APPROVAL"
        self.db.commit()
        self.booking(booking_id="R3", drop_address="NEW BACKDATED RIDE")
        stored = self.db.get(CompanyDisclosureRequest, rid).approved_scope
        body = self.request("GET", path, self.admin).json()
        self.assertEqual(body["data"]["rides"], reviewed)
        self.assertNotIn("CHANGED AFTER", str(body))
        self.assertNotIn("NEW BACKDATED", str(body))
        self.assertNotIn("OUTSIDE WINDOW", str(body))
        self.assertTrue(self.request("GET", path + "?format=pdf", self.admin).content.startswith(b"%PDF"))
        self.db.expire_all()
        self.assertEqual(self.db.get(CompanyDisclosureRequest, rid).approved_scope, stored)
        # A fresh review is the only way to release the changed and new values.
        _, fresh = self.call_approval(start, fields)
        self.assertEqual([r["destination"] for r in fresh["rides"]],
                         ["CHANGED AFTER APPROVAL", "NEW BACKDATED RIDE"])
        # Current membership decides visibility of the frozen snapshot.
        self.db.query(CompanyUserMembership).filter_by(user_id=self.admin.id).update({"enabled": False})
        self.db.commit()
        self.request("GET", path, self.admin, status=403)
        self.assertEqual(self.request("GET", path, self.admin2).json()["data"]["rides"], reviewed)
        self.request(
            "POST", f"/api/v1/superadmin/disclosure-requests/{rid}/decision", self.sa,
            {"action": "REVOKE", "reason": "Access withdrawn"},
        )
        self.request("GET", path, self.admin2, status=403)

    def test_export_history_records_success_failure_and_is_admin_only(self):
        from unittest.mock import patch
        from app.api.v1 import routes_company_administration as administration
        from app.db.models.shipping_company import CompanyAuditEvent
        from app.db.models.user import User

        self.client.app.include_router(
            administration.router, prefix="/api/v1/shipping-company/administration"
        )
        rid = self.report()["id"]
        base = f"/api/v1/shipping-company/report-centre/{rid}/export"
        self.request("GET", base + "?format=csv", self.admin)
        with patch.object(reports, "render_report", side_effect=RuntimeError("renderer down")):
            self.request("GET", base + "?format=pdf", self.admin, status=500)
        events = [
            (e.action, e.actor_user_id, e.target_id, e.after_state)
            for e in self.db.query(CompanyAuditEvent)
            .filter(CompanyAuditEvent.action.like("report_export%"))
            .order_by(CompanyAuditEvent.id)
        ]
        self.assertEqual(events, [
            ("report_exported", self.admin.id, rid, {"format": "csv", "inline": False}),
            ("report_export_failed", self.admin.id, rid, {"format": "pdf", "inline": False}),
        ])
        activity = self.request(
            "GET", "/api/v1/shipping-company/administration/activity?action=report_exported",
            self.admin,
        ).json()
        self.assertEqual(activity["total"], 1)
        self.assertEqual(activity["items"][0]["changes"], {"format": "csv", "inline": False})
        viewer = User(email="viewer@example.com", name="viewer", role="shipping_company",
                      hashed_password=fixture.FIXTURE_PASSWORD_HASH)
        self.db.add(viewer)
        self.db.flush()
        self.db.add(CompanyUserMembership(company_id=self.company.id, user_id=viewer.id,
                                          role="VIEWER", enabled=True))
        self.db.commit()
        self.request("GET", "/api/v1/shipping-company/administration/activity", viewer, status=403)

    def test_relationship_status_guides_approval_without_granting_anything(self):
        from app.db.models.shipping_company import CompanyAuditEvent, ShippingCompany
        from app.db.models.vessel import Vessel

        rid = self.request("POST", "/api/v1/shipping-company/disclosure-requests", self.admin, {
            "source_kind": "CALL", "source_id": self.call.id, "fields": ["rides.reference"],
            "reason": "Review monthly restricted records", "event_start": fixture.JAN.isoformat(),
            "event_end": (fixture.JAN + timedelta(days=20)).isoformat()}, 201).json()["id"]
        path = f"/api/v1/superadmin/disclosure-requests/{rid}"
        body = {"action": "APPROVE", "fields": ["rides.reference"], "reason": "Reviewed only the requested field"}
        claim = self.db.query(VesselRoleClaim).one()

        def state(**params):
            return self.client.get(path + "/relationship", params=params, headers=self.headers(self.sa)).json()

        def refused(text):
            self.assertIn(text, self.request("POST", path + "/preview", self.sa, body, 422).text)

        self.request("GET", path + "/relationship", self.admin, status=403)
        found = state()
        self.assertEqual((found["state"], found["blocker"]), ("APPROVED", None))
        self.assertTrue(found["claims"][0]["covers_dates"])
        self.request("POST", path + "/preview", self.sa, body)

        # Dates outside the call, then a relationship that ended before the dates.
        self.assertEqual(state(event_start=(fixture.JAN - timedelta(days=9)).isoformat(),
                               event_end=(fixture.JAN - timedelta(days=8)).isoformat())["state"], "WINDOW")
        claim.effective_start, claim.effective_end = fixture.JAN - timedelta(days=30), fixture.JAN - timedelta(days=1)
        self.db.commit()
        self.assertEqual(state()["state"], "OUT_OF_PERIOD")
        refused("does not cover the dates")

        # A declaration needs a decision; a conflict or missing evidence refuses it and leaves it as it was.
        claim.effective_start, claim.effective_end, claim.status = fixture.JAN, None, "SUBMITTED"
        self.db.flush()
        rival = ShippingCompany(legal_name="Rival company", normalized_name="RIVAL COMPANY", status="VERIFIED")
        self.db.add(rival)
        self.db.flush()
        other = VesselRoleClaim(company_id=rival.id, vessel_id=self.vessel.id, role=claim.role,
                                effective_start=fixture.JAN, status="APPROVED")
        self.db.add(other)
        self.db.commit()
        found = state()
        self.assertEqual(found["state"], "REVIEW_NEEDED")
        self.assertEqual([len(found["claims"]), found["claims"][0]["can_review"]], [1, True])
        self.assertEqual(found["claims"][0]["conflicts"][0]["company_name"], "Rival company")
        refused("Independently review")
        approve = f"/api/v1/superadmin/company-claims/{claim.id}/approve"
        evidence = {"evidence_type": "DOC", "evidence_reference": "DOC-1", "reason": "Checked"}
        self.request("POST", approve, self.sa, evidence, 409)
        self.db.expire_all()
        self.assertEqual(claim.status, "SUBMITTED")
        other.status, other.revoked_at = "REVOKED", fixture.NOW
        self.db.flush()
        claim.status = "AUTO_ACCEPTED"
        self.db.commit()
        self.assertEqual((state()["state"], state()["claims"][0]["conflicts"]), ("REVIEW_NEEDED", []))
        self.request("POST", approve, self.sa, {"reason": "no evidence"}, 400)
        self.request("POST", approve, self.admin, evidence, 403)
        self.db.expire_all()
        self.assertEqual(claim.status, "AUTO_ACCEPTED")
        self.assertEqual(self.db.query(CompanyAuditEvent).filter_by(target_type="vessel_role_claim").count(), 0)
        self.request("POST", approve, self.sa, evidence)
        events = self.db.query(CompanyAuditEvent).filter_by(target_type="vessel_role_claim", target_id=claim.id).order_by(CompanyAuditEvent.id)
        self.assertEqual([(e.action, e.actor_user_id) for e in events], [("review_started", self.sa.id), ("approved", self.sa.id)])
        self.assertEqual(state()["state"], "APPROVED")
        seen = self.request("POST", path + "/preview", self.sa, body).json()

        # Revoked after the preview: the confirmation is refused, nothing is released.
        self.request("POST", f"/api/v1/superadmin/company-claims/{claim.id}/revoke", self.sa, {"reason": "Management changed"})
        found = state()
        self.assertEqual((found["state"], found["claims"][0]["status"]), ("NONE", "REVOKED"))
        self.request("POST", path + "/decision", self.sa,
                     {**body, "preview_sha256": seen["preview_sha256"], "expires_at": seen["expires_at"]}, 422)
        self.assertEqual(self.db.get(CompanyDisclosureRequest, rid).status, "REQUESTED")

        # A relationship with a different vessel is not a match.
        vessel = Vessel(name="Another ship", imo_number="9321483", vessel_type="Bulk Carrier", agent_id=self.agent.id)
        self.db.add(vessel)
        self.db.flush()
        self.db.add(VesselRoleClaim(company_id=self.company.id, vessel_id=vessel.id, role="ISM_MANAGER",
                                    effective_start=fixture.JAN, status="APPROVED"))
        self.db.commit()
        self.assertEqual(state()["state"], "NONE")
        refused("No matching vessel relationship")
        refused(f"Needed: {self.company.legal_name}, {self.call.vessel_name}")
        refused("Approved for this company now: ")

    def test_an_open_call_can_be_approved_when_the_request_ends_later_than_next_week(self):
        """The clock used to be part of the approved period, so no preview ever matched its approval."""
        self.call.ended_at = None
        self.db.commit()
        rid = self.request("POST", "/api/v1/shipping-company/disclosure-requests", self.admin, {
            "source_kind": "CALL", "source_id": self.call.id, "fields": ["rides.reference"],
            "reason": "Review monthly restricted records", "event_start": fixture.JAN.isoformat(),
            "event_end": "2099-01-01T00:00:00+00:00"}, 201).json()["id"]
        path = f"/api/v1/superadmin/disclosure-requests/{rid}"
        body = {"action": "APPROVE", "fields": ["rides.reference"], "reason": "Reviewed only the requested field"}
        seen = self.request("POST", path + "/preview", self.sa, body).json()
        done = self.request("POST", path + "/decision", self.sa,
                            {**body, "preview_sha256": seen["preview_sha256"], "expires_at": seen["expires_at"]}).json()
        self.assertEqual(done["status"], "APPROVED")

    def test_a_relationship_that_starts_after_the_call_is_named_as_the_blocker(self):
        rid = self.request("POST", "/api/v1/shipping-company/disclosure-requests", self.admin, {
            "source_kind": "CALL", "source_id": self.call.id, "fields": ["rides.reference"],
            "reason": "Review monthly restricted records", "event_start": fixture.JAN.isoformat(),
            "event_end": (fixture.JAN + timedelta(days=20)).isoformat()}, 201).json()["id"]
        path = f"/api/v1/superadmin/disclosure-requests/{rid}"
        self.call.started_at = fixture.JAN
        self.call.ended_at, self.call.status = None, "ACTIVE"
        self.call.etd = fixture.JAN + timedelta(days=2)
        self.db.query(VesselRoleClaim).one().effective_start = fixture.JAN + timedelta(days=3)
        self.db.commit()
        found = self.client.get(path + "/relationship", headers=self.headers(self.sa)).json()
        self.assertEqual(found["state"], "CALL")
        self.assertIn("does not reach this port call", found["blocker"])
        self.request("POST", path + "/preview", self.sa,
                     {"action": "APPROVE", "fields": ["rides.reference"], "reason": "Reviewed only the requested field"}, 422)
