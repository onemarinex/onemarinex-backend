"""Retired: this script rewrote every CrewProfile.hpid in place (handoff HP-15).

An HPID is referenced by manifests, shore passes, incidents and history, so
regenerating it for every profile breaks those references and cannot be undone.
It is disabled rather than given a flag: there is no reviewed use for it. A
legacy reference repair goes through scripts/repair_hpid_links.py (dry-run by
default, reviewed mapping only) after an owner-approved data decision.
"""

import sys

REFUSAL = (
    "Refusing to run: this script overwrote every crew profile HPID and is "
    "retired (HP-15). No database connection was opened."
)

if __name__ == "__main__":
    print(REFUSAL, file=sys.stderr)
    sys.exit(2)
