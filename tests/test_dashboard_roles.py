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
        "global",
        "exact-workers",
        "evidence",
        "revision-identity",
        "freshness",
        "blocked",
        "offline",
        "proposal-link",
    ],
)
def test_dashboard_observed_workflow(scenario: str) -> None:
    result = subprocess.run(
        [NODE or "node", "tests/fixtures/dashboard_ui_test.cjs", scenario],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_dashboard_static_label_matches_four_role_read_only_surface() -> None:
    source = (ROOT / "dashboard/index.html").read_text(encoding="utf-8")
    assert "FOUR ROLES · READ-ONLY OBSERVATION" in source
    assert "All workspaces" in source
    assert "Selected workspace" in source
    assert "Expected hourly" not in source
