from app.db.base import Base
from app.db.session import engine
from sqlalchemy import text

from company_fixture_safety import require_owned_fixture

schema = require_owned_fixture(engine)
Base.metadata.create_all(engine)
with engine.begin() as c:
    c.execute(text(f'SET LOCAL search_path TO "{schema}", public'))
    c.execute(text("CREATE EXTENSION IF NOT EXISTS btree_gist WITH SCHEMA public"))
    c.execute(
        text(
            """DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='uq_vessel_role_claims_no_overlap' AND conrelid='vessel_role_claims'::regclass) THEN ALTER TABLE vessel_role_claims ADD CONSTRAINT uq_vessel_role_claims_no_overlap EXCLUDE USING gist (vessel_id WITH =, role WITH =, tstzrange(effective_start, effective_end, '[)') WITH &&) WHERE (status = 'APPROVED' AND revoked_at IS NULL); END IF; END $$"""
        )
    )
from app.db.fleet_schema import ensure_fleet_schema

with engine.begin() as c:
    c.execute(text(f'SET LOCAL search_path TO "{schema}", public'))
    ensure_fleet_schema(c)
require_owned_fixture(engine, require_model_tables=True)
print("Disposable fixture schema ready")
