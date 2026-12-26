"""The deployment's ledger guard must name the newest migration, or production refuses the release."""
import re
from pathlib import Path

from alembic.script import ScriptDirectory

ROOT = Path(__file__).resolve().parents[1]


def test_predeploy_guard_matches_the_migration_head():
    guard = (ROOT / "scripts/predeploy.sh").read_text()
    names = dict(re.findall(r"^(target|previous|start) = '(\w+)'$", guard, re.M))
    count = int(re.search(r"iterate_revisions\(target, start\)\)\) != (\d+)", guard).group(1))
    scripts = ScriptDirectory(str(ROOT / "alembic"))

    assert scripts.get_heads() == [names["target"]]
    assert len(list(scripts.iterate_revisions(names["target"], names["start"]))) == count
    assert f".all() != ['{names['target']}']" in guard  # the check after migrating
