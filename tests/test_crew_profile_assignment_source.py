from sqlalchemy import create_engine

from app.db.base import Base
from app.db.models.crew_assignment import CrewAssignment
import test_shore_leave_status_card as fixture


def test_profile_reports_own_assignment_source(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(fixture, "engine", engine)
    case = fixture.ShoreLeaveStatusTests()
    case.setUp()
    try:
        vessel = case.vessel(agency_name="Other")
        call = case.assign(vessel, eligible=False)
        assignment = case.db.query(CrewAssignment).filter_by(vessel_call_id=call.id).one()
        assignment.source = "SELF_SELECTED_UNMANAGED"
        case.db.flush()
        assert case.card().assignment_source == "SELF_SELECTED_UNMANAGED"
        assignment.source = "MANIFEST"
        case.db.flush()
        assert case.card().assignment_source == "MANIFEST"
    finally:
        case.tearDown()
        engine.dispose()
