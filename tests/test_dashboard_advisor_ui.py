from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

NODE = shutil.which("node")
ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(NODE is None, reason="Node is needed for the executable dashboard fixture")
@pytest.mark.parametrize(
    "scenario",
    [
        "advisor-current",
        "advisor-unknown",
        "advisor-stale",
        "advisor-unavailable",
        "dashboard-reload",
        "expanded-history",
    ],
)
def test_dashboard_advisor_evidence(scenario: str) -> None:
    result = subprocess.run(
        [NODE or "node", "tests/fixtures/dashboard_ui_test.cjs", scenario],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
