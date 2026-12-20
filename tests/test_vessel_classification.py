"""Cab pricing vessel classification contract. Existing lifecycle fixtures remain applicable."""
from datetime import datetime, timedelta, timezone
import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from test_p1_vessel_context import context  # noqa: F401
from app.api.v1 import routes_superadmin as sa, routes_vessels as ag
from app.db.models.user import User
from app.db.models.vessel_call import VesselCall
from app.db.models.pricing_controls import PricingAuditLog


@pytest.fixture
def voyage(context):
    db, agent, profile, port, _ = context
    admin = User(email="ops@example.org", role="superadmin", hashed_password="x")
    db.add(admin)
    db.commit()
    return db, agent, admin, port


def payload(kind="COASTAL", agency="Agency"):
    return dict(name="Harbour One", imo_number="9876505", vessel_type="Cargo",
                agency_name=agency, vessel_classification=kind)


@pytest.mark.parametrize("kind", ["COASTAL", "FOREIGN_GOING"])
@pytest.mark.parametrize("agency", ["Agency", "Other"])
def test_master_classification_and_filter(voyage, kind, agency):
    db, agent, admin, port = voyage
    vessel = sa.create_vessel_superadmin(sa.ClassifiedVesselCreate(**payload(kind, agency)), db, admin)
    assert vessel.vessel_classification == kind
    assert db.query(VesselCall).one().vessel_classification == kind
    assert vessel.agent_id == (agent.id if agency == "Agency" else admin.id)
    assert [v.id for v in sa.list_all_vessels_superadmin(db, admin, vessel_classification=kind)] == [vessel.id]
    assert not sa.list_all_vessels_superadmin(db, admin, vessel_classification="UNCLASSIFIED")


@pytest.mark.parametrize("schema", [sa.ClassifiedVesselCreate, ag.ClassifiedVesselCreate])
def test_explicit_choice(schema):
    for value in (None, "Tanker", "UNCLASSIFIED", ""):
        with pytest.raises(ValidationError):
            schema(**payload(value))
    missing = payload()
    del missing["vessel_classification"]
    with pytest.raises(ValidationError):
        schema(**missing)


def test_agency_entry_and_correction(voyage):
    db, agent, admin, port = voyage
    vessel = sa.create_vessel_under_agent(agent.id, sa.ClassifiedVesselCreate(**payload()), db, admin)
    call = db.query(VesselCall).one()
    original = call.id, call.agency_id, call.port_id, call.status, vessel.agent_id, vessel.imo_number
    assert call.vessel_classification == "COASTAL"
    change = sa.ClassificationChange(call_ids=[call.id], expected_classification="COASTAL",
                                     vessel_classification="FOREIGN_GOING", reason="Reviewed registry")
    with pytest.raises(HTTPException) as denied:
        sa.classify_calls(change, db, agent)
    assert denied.value.status_code == 403
    assert sa.classify_calls(change, db, admin)["results"][0]["saved"]
    assert not sa.classify_calls(change, db, admin)["results"][0]["saved"]
    assert call.vessel_classification == "FOREIGN_GOING"
    assert original == (call.id, call.agency_id, call.port_id, call.status, vessel.agent_id, vessel.imo_number)
    assert not call.crew_assignments
    event = sa.classification_history(vessel.id, db, admin)[0]["changes"][0]
    assert event["before"] == "COASTAL" and event["after"] == "FOREIGN_GOING"
    assert event["actor"] == str(admin.id) and event["reason"] == change.reason and event["at"]
    # Super Admin onboarding is recorded too (founder decision 3.2), then the one correction.
    assert sorted(a.action for a in db.query(PricingAuditLog)) == ["CORRECT", "ONBOARD"]


def test_agent_edit_return_and_duplicate(voyage):
    db, agent, admin, _ = voyage
    vessel = ag.create_vessel(ag.ClassifiedVesselCreate(**payload()), agent, db)
    first = db.query(VesselCall).one()
    assert first.vessel_classification == "COASTAL"
    with pytest.raises(HTTPException) as duplicate:
        ag.create_vessel(ag.ClassifiedVesselCreate(**payload()), agent, db)
    assert duplicate.value.status_code == 409
    with pytest.raises(HTTPException) as denied:
        ag.update_vessel(vessel.id, ag.VesselIn(**payload("FOREIGN_GOING")), agent, db)
    assert denied.value.status_code == 403
    edit = payload()
    del edit["vessel_classification"]
    ag.update_vessel(vessel.id, ag.VesselIn(**edit, berth_assignment="B2"), agent, db)
    assert vessel.berth_assignment == "B2" and first.vessel_classification == "COASTAL"
    vessel.status = "Departed"
    first.ended_at, first.status = datetime.now(timezone.utc) - timedelta(days=1), "SAILED"
    db.commit()
    returned = ag.create_vessel(ag.ClassifiedVesselCreate(**payload("FOREIGN_GOING")), agent, db)
    assert returned.id == vessel.id and first.vessel_classification == "COASTAL"
    assert returned.vessel_classification == "FOREIGN_GOING"
    assert len(sa.classification_history(vessel.id, db, admin)) == 2


def test_bulk_only_unclassified_active_calls(voyage):
    db, agent, admin, _ = voyage
    from app.db.models.vessel import Vessel
    for index, kind in enumerate((None, None, "COASTAL")):
        vessel = Vessel(name=f"Ship {index}", imo_number=str(1234560+index), vessel_type="Cargo", agent_id=agent.id)
        db.add(vessel)
        db.flush()
        db.add(VesselCall(vessel_id=vessel.id, vessel_name=vessel.name, vessel_classification=kind))
    db.commit()
    ids = [c.id for c in db.query(VesselCall).order_by(VesselCall.id)]
    assert len(sa.list_all_vessels_superadmin(db, admin, vessel_classification="UNCLASSIFIED")) == 2
    change = sa.ClassificationChange(call_ids=ids, expected_classification=None,
                                    vessel_classification="FOREIGN_GOING", reason="Bulk review")
    assert [r["saved"] for r in sa.classify_calls(change, db, admin)["results"]] == [True, True, False]
    assert db.query(PricingAuditLog).count() == 2
    assert db.get(VesselCall, ids[-1]).vessel_classification == "COASTAL"


def test_other_call_uses_explicit_operational_port(voyage):
    db, agent, admin, port = voyage
    body = sa.ClassifiedVesselCreate(**payload(agency="Other"), operational_port_id=port.id)
    with pytest.raises(HTTPException) as invalid:
        sa.create_vessel_superadmin(body.model_copy(update={"operational_port_id":999999}), db, admin)
    assert invalid.value.status_code == 422
    vessel = sa.create_vessel_superadmin(body, db, admin)
    call = db.query(VesselCall).one()
    assert call.vessel_id == vessel.id and call.port_id == port.id
    assert call.port_timezone == "Europe/London" and call.agency_id is None
