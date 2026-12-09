"""Local pg_dump/psql rehearsal, not proof of a production backup or rollout.

The complete current model schema is copied with representative port, call,
audit and retained report records. Production migration guards and delivery
procedures are verified separately; this test checks actual dump/restore and
preservation of identifiers, relationships and artifact bytes.
"""
import hashlib
import json
import os
import subprocess
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session


CONTAINER = "heyports-handoff-test-postgres"


def test_disposable_backup_restores_port_links_audit_and_report_artifacts():
    url = os.environ.get("WELFARE_INVITATION_POSTGRES_URL")
    if not url:
        pytest.skip("Disposable PostgreSQL fixture unavailable")
    parsed = make_url(url)
    assert (parsed.get_backend_name(), parsed.host, parsed.port, parsed.database, parsed.username) == (
        "postgresql", "127.0.0.1", 55957, "company_ops_fixture", "fixture"
    )
    from app.db.base import Base
    from app.db.models.user import User
    from app.db.models.port import Port
    from app.db.models.vessel_call import VesselCall
    from app.db.models.report_snapshot import ReportSnapshot
    from app.db.models.shipping_company import CompanyAuditEvent

    source = "restore_source_" + uuid4().hex
    restored = "restore_target_" + uuid4().hex
    control = create_engine(url)
    scratch = None
    try:
        with control.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{source}"'))
        # Do not include public: create_all must create every table in our schema.
        scratch = create_engine(url, connect_args={"options": f"-csearch_path={source}"})
        Base.metadata.create_all(scratch)
        payload = {"schema_version": 1, "source_reference": "SOS-RESTORE-FIXTURE", "notes": ["Retained evidence"]}
        payload_hash = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        artifact = b"%PDF-1.4\nsynthetic retained-artifact byte fixture\n%%EOF\n"
        artifact_hash = hashlib.sha256(artifact).hexdigest()
        with Session(scratch) as db:
            actor = User(id=11, email="restore-fixture@example.invalid", role="superadmin", hashed_password="unused")
            port = Port(id=22, name="Restore Fixture Harbour", is_active=True, crew_visible=True)
            db.add_all([actor, port]); db.flush()
            call = VesselCall(id=33, vessel_name="Restore Fixture Vessel", port_id=port.id,
                              port_name=port.code, port_timezone="Asia/Kolkata")
            db.add(call); db.flush()
            db.add(CompanyAuditEvent(id=44, actor_user_id=actor.id, target_type="port", target_id=port.id,
                                    action="verified_rollout_fixture", before_state={"crew_visible": False},
                                    after_state={"crew_visible": True}, evidence_reference="FIXTURE-VERIFIED-22"))
            db.add(ReportSnapshot(id=55, report_kind="SOS", source_id=66, source_reference="SOS-RESTORE-FIXTURE",
                                  vessel_call_id=call.id, generated_by_user_id=actor.id, payload=payload,
                                  payload_sha256=payload_hash, pdf_bytes=artifact, pdf_sha256=artifact_hash))
            db.commit()

        dumped = subprocess.run(
            ["docker", "exec", CONTAINER, "pg_dump", "-U", "fixture", "-d", "company_ops_fixture",
             "--schema", source, "--no-owner", "--no-privileges"],
            capture_output=True, check=True,
        ).stdout
        assert source.encode() in dumped and restored.encode() not in dumped
        # Generated schema names cannot occur in our fixed synthetic data. Remap
        # this one owned namespace, never a real schema or user-supplied name.
        restore_sql = dumped.replace(source.encode(), restored.encode())
        with control.begin() as connection:
            connection.execute(text(f'UPDATE "{source}".ports SET crew_visible=false WHERE id=22'))
            assert connection.execute(text(f'SELECT crew_visible FROM "{source}".ports WHERE id=22')).scalar() is False
        subprocess.run(
            ["docker", "exec", "-i", CONTAINER, "psql", "-X", "-U", "fixture", "-d", "company_ops_fixture",
             "--set", "ON_ERROR_STOP=1", "--quiet"],
            input=restore_sql, capture_output=True, check=True,
        )
        with control.connect() as connection:
            assert connection.execute(text(f'SELECT id, crew_visible FROM "{restored}".ports')).one() == (22, True)
            assert connection.execute(text(f'SELECT id, port_id FROM "{restored}".vessel_calls')).one() == (33, 22)
            port_fk = next(fk for fk in inspect(connection).get_foreign_keys("vessel_calls", schema=restored) if fk["constrained_columns"] == ["port_id"])
            assert (port_fk["referred_schema"], port_fk["referred_table"]) == (restored, "ports")
            audit = connection.execute(text(f'SELECT id, actor_user_id, target_id, evidence_reference, after_state FROM "{restored}".company_audit_events')).one()
            assert audit == (44, 11, 22, "FIXTURE-VERIFIED-22", {"crew_visible": True})
            row = connection.execute(text(f'SELECT id, vessel_call_id, generated_by_user_id, payload, payload_sha256, pdf_bytes, pdf_sha256 FROM "{restored}".report_snapshots')).one()
            assert row[:5] == (55, 33, 11, payload, payload_hash)
            assert bytes(row.pdf_bytes) == artifact
            assert hashlib.sha256(bytes(row.pdf_bytes)).hexdigest() == row.pdf_sha256 == artifact_hash
            # Source remains independently changed, proving this is the dumped state.
            assert connection.execute(text(f'SELECT crew_visible FROM "{source}".ports WHERE id=22')).scalar() is False
    finally:
        if scratch is not None:
            scratch.dispose()
        with control.begin() as connection:
            for owned in (restored, source):
                connection.execute(text(f'DROP SCHEMA IF EXISTS "{owned}" CASCADE'))
        control.dispose()
