#!/bin/sh
# Run from the repository root. Re-review the ledger guard with each new head.
set -eu
python - <<'PY'
import os
from alembic.script import ScriptDirectory
from sqlalchemy import text
if not os.getenv('DATABASE_URL') or not os.getenv('SECRET_KEY'):
    raise SystemExit('Missing API environment bindings')
from app.db.session import engine
if engine.dialect.name != 'postgresql':
    raise SystemExit('Expected PostgreSQL')
scripts = ScriptDirectory('alembic')
target = 'd2f4b6c8e0a1'
previous = 'b9d1e3f5a7c9'
start = 's0t1u2v3w4x5'
if scripts.get_heads() != [target] or len(list(scripts.iterate_revisions(target, start))) != 60:
    raise SystemExit('Unexpected migration graph')
with engine.connect() as conn:
    conn.execute(text('SET TRANSACTION READ ONLY'))
    rows = conn.execute(text('SELECT version_num FROM alembic_version')).scalars().all()
    if rows not in ([start], [previous], [target]):
        raise SystemExit('Unexpected ledger. Stop for reconciliation.')
PY
python -m app.db.migrate
python - <<'PY'
from sqlalchemy import text
from app.db.session import engine
with engine.connect() as conn:
    if conn.execute(text('SELECT version_num FROM alembic_version')).scalars().all() != ['d2f4b6c8e0a1']:
        raise SystemExit('Ledger mismatch after migration')
PY
