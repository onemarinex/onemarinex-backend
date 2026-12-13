from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

import app.db.base  # noqa: F401
from app.api.v1.routes_agency_transfers import TransferIn, create
from app.db.models.crew_assignment import CrewAssignment
from app.db.models.vessel_call import VesselCall


@pytest.mark.parametrize("case", ["active", "ended", "signed_off", "other_call"])
def test_transfer_checks_each_passengers_current_assignment(case):
    engine = create_engine("sqlite:///:memory:")
    CrewAssignment.__table__.create(engine)
    with Session(engine) as session:
        session.execute(text(
            "INSERT INTO crew_assignments (id, vessel_call_id, crew_name, ended_at, signed_off_at) "
            "VALUES (1, :call, 'Test Crew', :ended, :off)"
        ), {"call": 2 if case == "other_call" else 1,
            "ended": "2026-01-01 00:00:00" if case == "ended" else None,
            "off": "2026-01-01 00:00:00" if case == "signed_off" else None})
        session.commit()
        db = MagicMock()
        call_query = MagicMock()
        call_query.filter_by.return_value.with_for_update.return_value.populate_existing.return_value.first.return_value = SimpleNamespace(
            id=1, agency_id=1, ended_at=None,
            etd=datetime.now(timezone.utc) - timedelta(days=1),
        )
        db.query.side_effect = lambda model: session.query(model) if model is CrewAssignment else call_query if model is VesselCall else MagicMock()
        body = TransferIn(
            vessel_call_id=1, provider_id=1, assignment_ids=[1], movement_type="SIGN_OFF",
            pickup="Port", destination="Airport", travel_at=datetime.now(timezone.utc),
        )
        with patch("app.api.v1.routes_agency_transfers.agent", return_value=SimpleNamespace(id=1)), \
             patch("app.api.v1.routes_agency_transfers.selected_provider"), \
             patch("app.api.v1.routes_agency_transfers.require_agent_call_port"), \
             patch("app.api.v1.routes_agency_transfers.record"):
            if case == "active":
                assert create(body, db=db, actor=SimpleNamespace(id=1, role="agent"))["assignment_ids"] == [1]
                db.commit.assert_called_once()
            else:
                with pytest.raises(HTTPException) as error:
                    create(body, db=db, actor=SimpleNamespace(id=1, role="agent"))
                assert error.value.status_code == 422
                db.add.assert_not_called()
                db.commit.assert_not_called()
    engine.dispose()
