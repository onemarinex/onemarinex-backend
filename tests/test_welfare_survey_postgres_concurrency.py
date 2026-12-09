"""Concurrency check against an explicitly designated disposable local database."""
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session


def test_concurrent_survey_upsert_postgres():
    database_url = os.getenv("WELFARE_SURVEY_TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("Disposable PostgreSQL fixture not configured")
    url = make_url(database_url)
    fixture = (url.get_backend_name(), url.host, url.port, url.database)
    if fixture not in {
        ("postgresql", "127.0.0.1", 58684, "welfare_fixture"),
        ("postgresql", "127.0.0.1", 55957, "company_ops_fixture"),
    }:
        pytest.fail("Refusing to alter a database other than an isolated welfare fixture")

    from app.db.base import Base
    from app.db.models.user import User
    from app.db.models.crew_profile import CrewProfile
    from app.db.models.crew_assignment import CrewAssignment
    from app.db.models.port import Port
    from app.db.models.vessel_call import VesselCall
    from app.db.models.welfare_feedback import WelfareFeedback
    from app.api.v1.routes_welfare import SurveyIn, submit

    schema = "survey_test_" + uuid4().hex
    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    engine = None
    try:
        with admin.connect() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
        Base.metadata.create_all(engine)
        now = datetime.now(timezone.utc)
        with Session(engine) as db:
            db.add_all([
                User(id=1, role="crew", email="survey@example.invalid", hashed_password="unused"),
                Port(id=1, name="Fixture Port", code="fixture", canonical_key="fixture"),
                CrewProfile(id=1, user_id=1, full_name="Crew", rank="AB", nationality="IN"),
                VesselCall(id=1, vessel_name="Example", port_id=1, port_name="Fixture Port", started_at=now - timedelta(hours=2), status="ACTIVE"),
                CrewAssignment(id=1, vessel_call_id=1, crew_profile_id=1, crew_name="Crew", source="MANIFEST", started_at=now - timedelta(hours=1)),
            ])
            db.commit()
        barrier = Barrier(2)

        def send(_):
            with Session(engine) as db:
                actor = db.get(User, 1)
                body = SurveyIn(assignment_id=1, experience_at=now, survey_version=2, went_ashore="YES", difficulty="NONE")
                barrier.wait(timeout=10)
                return submit(body, db, actor)["created"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            created = list(pool.map(send, range(2)))
        assert sorted(created) == [False, True]
        with Session(engine) as db:
            assert db.query(WelfareFeedback).count() == 1
    finally:
        if engine is not None:
            engine.dispose()
        with admin.connect() as connection:
            connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        admin.dispose()
