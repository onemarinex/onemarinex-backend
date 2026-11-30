"""Retired (GAP-PM-05).

This script deleted every port except Dubai and Mumbai before re-inserting a
fixed list, which destroys port IDs and strands every record linked to them.
Ports are now created, edited, activated and published by a Super Admin
through /api/v1/ports/registry, which keeps IDs stable and audits each change.
"""

import sys

if __name__ == "__main__":
    sys.exit("update_ports.py is retired: manage ports from the Super Admin port registry.")
