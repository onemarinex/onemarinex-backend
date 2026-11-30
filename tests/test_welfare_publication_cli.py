"""The release gate must reject operator commands before loading database code."""
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("operation", ["activate", "publish-closed-months"])
def test_cli_refuses_activation_before_live_acceptance(operation):
    script = Path(__file__).resolve().parents[1] / "scripts/publish_welfare_surveys.py"
    result = subprocess.run([sys.executable, str(script), operation], capture_output=True, text=True, timeout=5)
    assert result.returncode == 2
    assert "disabled pending organization integration and live release acceptance" in result.stderr
    assert "Traceback" not in result.stderr
