from unittest.mock import MagicMock
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import app.db.base
from app.db.base import Base
from app.db.models.user import User
from app.db.models.crew_profile import CrewProfile
from app.db.models.shipping_company import CompanyAuditEvent
from app.api.v1.routes_crew import correct_own_identity, PassportCorrectionIn, update_crew_profile, ProfileUpdateIn
from app.services.crew_movement import sign_on, MovementError


def test_signon_requires_valid_composite_identity_before_lookup():
    for passport, nationality in [("NOT_PROVIDED", "IN"), ("P1234567", None), ("P1234567", "NONSENSE")]:
        db = MagicMock()
        with pytest.raises(MovementError):
            sign_on(db, vessel=MagicMock(), crew_name="Crew", passport_number=passport, nationality=nationality)
        db.query.assert_not_called()
        db.add.assert_not_called()


def test_own_profile_correction_has_evidence_audit_and_stale_guard():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        actor = User(email="crew@example.test", role="crew", hashed_password="x")
        db.add(actor)
        db.flush()
        profile = CrewProfile(user_id=actor.id, full_name="Fixture", rank="AB", nationality="IN", passport_number="P1234567", hpid="HP-RETAINED")
        db.add(profile)
        db.commit()
        with pytest.raises(HTTPException) as ordinary:
            update_crew_profile(ProfileUpdateIn(passport_number="P7654321"), db, actor)
        assert ordinary.value.status_code == 422
        body = PassportCorrectionIn(expected_passport_number="P1234567", passport_number="P7654321",
            nationality="IN", reason="Corrected passport evidence", evidence_reference="PASSPORT-SCAN-19")
        correct_own_identity(body, db, actor)
        assert profile.passport_number == "P7654321"
        assert profile.hpid == "HP-RETAINED"
        audit = db.query(CompanyAuditEvent).one()
        assert audit.actor_user_id == actor.id
        assert audit.before_state["passport_number"] == "P1234567"
        assert audit.after_state["passport_number"] == "P7654321"
        assert audit.evidence_reference == "PASSPORT-SCAN-19"
        with pytest.raises(HTTPException) as stale:
            correct_own_identity(body, db, actor)
        assert stale.value.status_code == 409
        update_crew_profile(ProfileUpdateIn(nationality="PH"), db, actor)
        assert db.query(CompanyAuditEvent).count() == 2
        assert profile.hpid == "HP-RETAINED"


def test_composite_assignment_index_upgrade_preserves_distinct_nationalities():
    import importlib.util
    from pathlib import Path
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import text
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    path = next((Path(__file__).parents[1] / "alembic/versions").glob("f9d1b3c5e7a9*.py"))
    spec = importlib.util.spec_from_file_location("composite_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            migration.downgrade()
            migration.upgrade()
            for nation in ("IN", "PH"):
                conn.execute(text("INSERT INTO crew_assignments (vessel_call_id, crew_name, passport_number, nationality) VALUES (1, 'Fixture', 'P1234567', :nation)"), {"nation": nation})
            assert conn.execute(text("SELECT count(*) FROM crew_assignments")).scalar() == 2
            with pytest.raises(RuntimeError, match="Distinct nationality"):
                migration.downgrade()
