"""Both orderings serialize on the call in a designated disposable PostgreSQL schema."""
import os
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from threading import Event
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

import app.db.base
from app.db.base import Base
from app.db.models.user import User
from app.db.models.vessel import Vessel
from app.db.models.vessel_call import VesselCall
from app.db.models.vessel_crew import VesselCrew
from app.db.models.crew_assignment import CrewAssignment
from app.services.crew_movement import sign_on
from app.services.historical_context import assignment_for_manifest


@pytest.mark.parametrize("first_operation", ["manifest", "signon"])
def test_manifest_and_signon_share_one_assignment(first_operation):
    url = os.environ.get("WELFARE_INVITATION_POSTGRES_URL")
    if not url:
        pytest.skip("Designated disposable PostgreSQL fixture is not configured")
    parsed = make_url(url)
    if (parsed.get_backend_name(), parsed.host, parsed.port, parsed.database, parsed.username) != (
        "postgresql", "127.0.0.1", 55957, "company_ops_fixture", "fixture"
    ):
        pytest.fail("Refusing to run outside the designated disposable local fixture")
    schema = "manifest_signon_" + uuid4().hex
    control = create_engine(url)
    with control.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema} -clock_timeout=5000 -cstatement_timeout=10000"})
    try:
        Base.metadata.create_all(engine)
        with Session(engine) as db:
            agent = User(email="agent@example.com", role="agent", hashed_password="x")
            db.add(agent)
            db.flush()
            vessel = Vessel(name="Fixture", imo_number="9000013", vessel_type="Cargo", agent_id=agent.id, status="Active")
            db.add(vessel)
            db.flush()
            call = VesselCall(vessel_id=vessel.id, vessel_name=vessel.name, status="ACTIVE")
            manifest = VesselCrew(vessel_id=vessel.id, name="Crew Member", rank="AB", nationality="IN", passport_number="P1234567")
            db.add_all([call, manifest])
            db.commit()
            vessel_id, manifest_id = vessel.id, manifest.id
        acquired, release, second_started = Event(), Event(), Event()
        def perform(operation, first):
            with Session(engine) as db:
                vessel = db.get(Vessel, vessel_id)
                manifest = db.get(VesselCrew, manifest_id)
                if not first:
                    second_started.set()
                assignment = assignment_for_manifest(db, vessel, manifest) if operation == "manifest" else sign_on(
                    db, vessel=vessel, crew_name="Crew Member", passport_number="P1234567", nationality="IN")
                ref = assignment.public_ref
                if first:
                    acquired.set()
                    assert release.wait(5)
                db.commit()
                return ref
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(perform, first_operation, True)
            assert acquired.wait(5)
            second = pool.submit(perform, "signon" if first_operation == "manifest" else "manifest", False)
            assert second_started.wait(5)
            try:
                with pytest.raises(TimeoutError):
                    second.result(timeout=0.2)
            finally:
                release.set()
            assert first.result(timeout=5) == second.result(timeout=5)
        with Session(engine) as db:
            assignment = db.query(CrewAssignment).one()
            assert assignment.vessel_crew_id == manifest_id
            assert assignment.public_ref
    finally:
        engine.dispose()
        with control.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        control.dispose()
