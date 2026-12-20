"""Run the real FastAPI application against a dedicated loopback Supplies fixture.

Requires the project's heyports-handoff-test-postgres container. This script
never reads the application .env or accepts a caller-provided database URL.
The three synthetic accounts use DemoSupplies!26 only in this local database.
"""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
from unittest.mock import patch

from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL

ROOT = Path(__file__).resolve().parents[1]
CONTAINER = "heyports-handoff-test-postgres"
DATABASE = "heyports_supplies_local"
MARKER = "HeyPorts local Supplies sandbox v1"
PORTS = [(101, "Vizag"), (102, "Chennai")]
ACCOUNTS = [
    ("crew@example.com", "Alex Roy", "crew"),
    ("second@example.com", "Sam Lee", "crew"),
    ("admin@example.com", "Demo Admin", "superadmin"),
]


def configure():
    info = json.loads(subprocess.check_output(["docker", "inspect", CONTAINER]))[0]
    ports = info["NetworkSettings"]["Ports"].get("5432/tcp")
    if ports != [{"HostIp": "127.0.0.1", "HostPort": "55957"}]:
        raise SystemExit("Expected the local PostgreSQL fixture at 127.0.0.1:55957")
    config = dict(s.split("=", 1) for s in info["Config"]["Env"] if "=" in s)
    url = URL.create("postgresql+psycopg2", host="127.0.0.1", port=55957,
                     username="fixture", password=config["POSTGRES_PASSWORD"], database=DATABASE)
    # Ignore caller database settings, credentials, proxy configuration and integration keys.
    for key in list(os.environ):
        if key not in {"HOME", "LANG", "PATH", "TMPDIR", "LC_ALL"}:
            del os.environ[key]
    os.environ.update(
        DATABASE_URL=url.render_as_string(hide_password=False),
        HEYPORTS_LOCAL_SUPPLIES="1",
        PYTHON_DOTENV_DISABLED="1",
        WHATSAPP_ENABLED="false",
        APP_PUBLIC_BASE_URL="http://127.0.0.1:5197",
        PGOPTIONS="-clock_timeout=5000 -cstatement_timeout=30000",
    )
    control = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with control.connect() as conn:
        row = conn.execute(text(
            "SELECT shobj_description(oid, 'pg_database') FROM pg_database WHERE datname=:name"
        ), {"name": DATABASE}).first()
        if row is None:
            conn.execute(text(f'CREATE DATABASE "{DATABASE}" TEMPLATE template0'))
            conn.execute(text(f"""COMMENT ON DATABASE "{DATABASE}" IS '{MARKER}'"""))
        elif row[0] != MARKER:
            raise SystemExit("Refusing to change an unmarked database.")
    control.dispose()

    # Keep local test sessions and pending delivery codes usable across API restarts.
    fixture = create_engine(url)
    with fixture.begin() as conn:
        conn.execute(text("CREATE TABLE IF NOT EXISTS local_fixture_key "
                          "(id int PRIMARY KEY CHECK (id=1), secret text NOT NULL)"))
        conn.execute(text("INSERT INTO local_fixture_key VALUES (1, :key) ON CONFLICT DO NOTHING"),
                     {"key": secrets.token_urlsafe(48)})
        os.environ["SECRET_KEY"] = conn.scalar(text("SELECT secret FROM local_fixture_key WHERE id=1"))
    fixture.dispose()


def seed():
    from app.db.models.crew_profile import CrewProfile
    from app.db.models.port import Port
    from app.db.models.port_rule import PortRule
    from app.db.models.user import User
    from app.db.session import SessionLocal
    from app.services.auth import get_password_hash
    from app.api.v1.routes_ports import require_crew_port

    with SessionLocal.begin() as db:
        for port_id, name in PORTS:
            if not db.get(Port, port_id):
                db.add(Port(id=port_id, name=name, crew_visible=True, is_active=True))
            if not db.query(PortRule).filter_by(port_name=name).first():
                db.add(PortRule(port_name=name, timezone="Asia/Kolkata"))
        db.flush()
        db.execute(text("SELECT setval(pg_get_serial_sequence('ports', 'id'), "
                        "GREATEST((SELECT max(id) FROM ports), (SELECT last_value FROM ports_id_seq)))"))
        for email, name, role in ACCOUNTS:
            if db.query(User).filter_by(email=email).first():
                continue
            user = User(email=email, name=name, role=role,
                        hashed_password=get_password_hash("DemoSupplies!26"))
            if role == "crew":
                user.crew_profile = CrewProfile(full_name=name, nationality="IN", rank="Officer",
                                                current_port="port_vizag")
            db.add(user)
        db.flush()
        require_crew_port(db, port_value="port_vizag")
        seed_voyage(db)
        seed_welfare(db)


def seed_welfare(db):
    """Synthetic directory and exclusion cases for the two local ports."""
    from app.db.models.user import User
    from app.db.models.welfare_facility import (
        WelfareFacility, WelfareFacilityEvidence, WelfareFacilityOperator,
        WelfareFacilityPortLink, WelfareFacilityService,
    )

    operator_name = "Local welfare fixture"
    if db.query(WelfareFacilityOperator).filter_by(name=operator_name).first():
        return
    operator = WelfareFacilityOperator(name=operator_name,
                                       contact_details={"contact_email": "private-operator@example.com"})
    db.add(operator)
    db.flush()
    admin = db.query(User).filter_by(email="admin@example.com").one()
    now = datetime.now(timezone.utc)
    for name, pid, published in (
        ("Harbour Seafarers Centre", 101, True),
        ("Private draft centre", 101, False),
        ("Chennai Seafarers Centre", 102, True),
    ):
        row = WelfareFacility(
            canonical_name=name, facility_type="CENTRE", operational_state="OPERATIONAL",
            description="A quiet place for visiting crew to rest and contact family.",
            address="Pier Road, Gate 2", operator_id=operator.id,
            public_image_urls=["https://supplies.example/welfare.svg"] if published else [],
            created_by_user_id=admin.id, updated_by_user_id=admin.id,
        )
        if published:
            row.verification_state = "HEYPORTS_VERIFIED"
            row.verified_at, row.verified_by_user_id = now, admin.id
            row.source_reference = "https://supplies.example/private-verification"
            row.publication_state = "PUBLISHED"
        db.add(row)
        db.flush()
        db.add(WelfareFacilityPortLink(facility_id=row.id, port_id=pid, terminal="Main terminal",
                                       entrance_location="Gate 2", access_notes="Show your crew ID at reception."))
        if not published or pid != 101:
            continue
        db.add(WelfareFacilityEvidence(facility_id=row.id, kind="DOCUMENT", visibility="PRIVATE",
                                       storage_reference="https://supplies.example/private-evidence.pdf",
                                       uploaded_by_user_id=admin.id, review_status="ACCEPTED"))
        hours = {"timezone": "Asia/Kolkata", "weekly": {
            day: [{"opens": "09:00", "closes": "18:00"}]
            for day in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
        }}
        for kind, label, pricing in (("WIFI", "Wi-Fi lounge", "FREE"),
                                     ("LAUNDRY", "Laundry service", "PAID")):
            db.add(WelfareFacilityService(
                facility_id=row.id, service_type=kind, display_name=label, pricing_model=pricing,
                operational_state="OPERATIONAL", hours=hours, eligibility="Visiting seafarers",
                booking_required=False, accessibility="Step-free access",
            ))


def seed_voyage(db):
    """Create one synthetic managed voyage once, never reopen a closed call."""
    from app.db.models.agent_profile import AgentProfile
    from app.db.models.user import User
    from app.db.models.vessel import Vessel
    from app.db.models.vessel_crew import VesselCrew
    from app.services.auth import get_password_hash
    from app.services.historical_context import active_vessel_call, assignment_for_manifest

    if db.query(Vessel).filter_by(imo_number="9900015").first():
        return
    agent = User(email="supplies-agent@example.com", role="agent", name="Local Agent",
                 hashed_password=get_password_hash(secrets.token_urlsafe(24)))
    agent.agent_profile = AgentProfile(agency_name="Demo Maritime", location="Vizag",
                                       assigned_port="port_vizag", status="Active")
    ship = Vessel(name="MV Horizon", imo_number="9900015", vessel_type="Container",
                  agent=agent, agency_name=agent.agent_profile.agency_name, status="Active")
    db.add(ship)
    db.flush()
    call = active_vessel_call(db, ship, vessel_classification="COASTAL")
    if not call or call.port_id != 101:
        raise RuntimeError("Expected an active Vizag vessel call")
    for email, _, role in ACCOUNTS:
        if role != "crew":
            continue
        profile = db.query(User).filter_by(email=email).one().crew_profile
        profile.vessel = ship.name
        profile.selected_vessel_id = ship.id
        row = VesselCrew(vessel_id=ship.id, name=profile.full_name, rank=profile.rank,
                         nationality=profile.nationality, status="Mapped")
        db.add(row)
        db.flush()
        assignment_for_manifest(db, ship, row, profile=profile)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--seed-only", action="store_true")
    options.add_argument("--import-file", type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if args.apply and not args.import_file:
        parser.error("--apply requires --import-file")
    if args.import_file:
        args.import_file = args.import_file.resolve()
    os.chdir(ROOT)
    sys.path.insert(0, str(ROOT))
    configure()
    if args.import_file:
        from scripts.import_supplies import main as run_import
        os.environ["SUPPLIES_DATABASE_URL"] = os.environ["DATABASE_URL"]
        sys.argv = ["import_supplies", str(args.import_file)] + (["--apply"] if args.apply else [])
        run_import()
        return

    # Older python-dotenv versions do not honor PYTHON_DOTENV_DISABLED.
    with patch("dotenv.load_dotenv", return_value=False):
        import uvicorn
        from app import main as api
        from app.api.v1.routes_supplies import install
        from app.db.session import engine

        api.origins[:] = [f"http://{host}:{port}" for host in ("127.0.0.1", "localhost")
                          for port in (5196, 5197)]
        with patch.object(api.scheduler, "start"), patch.object(api.scheduler, "add_job"):
            api.on_startup()
        seed()
        with engine.begin() as conn:
            install(conn)
        if not args.seed_only:
            uvicorn.run(api.app, host="127.0.0.1", port=8196, lifespan="off")


if __name__ == "__main__":
    main()
