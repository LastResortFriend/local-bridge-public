"""Transport clipping must not turn a workspace blocker into a healthy result."""

import json

import pytest

from scripts.lbfast_github import MAX_RESULT_BYTES, is_final_result, result_body


def decode(body: str):
    assert len(body.encode("utf-8")) <= MAX_RESULT_BYTES
    return json.loads(body.split("```json\n", 1)[1].split("\n```", 1)[0])


@pytest.mark.parametrize("noise", ["🦉" * 12000, "\x00" * 12000, "\ud800" * 12000])
@pytest.mark.parametrize("operation", ["status", "coordination"])
def test_oversized_successful_diagnostic_preserves_workspace_blocker(noise, operation):
    blocker = {
        "state": "blocked",
        "stage": "startup_recovery",
        "error": "active write marker does not match recoverable checkout state",
        "observed_at": 1788820000,
        "issue": 901,
    }
    result = {
        "ok": True,
        "issue": 902,
        "operation": operation,
        "workspace": "builder-a",
        "github_repo": "owner/project",
        "branch": "builders/a",
        "workspace_recovery": blocker,
        "extra": noise,
    }
    body = result_body(result)
    actual = decode(body)
    assert actual["result_truncated"] is True
    assert actual["workspace_recovery"] == blocker
    for key in ("ok", "issue", "operation", "workspace", "github_repo", "branch"):
        assert actual[key] == result[key]
    assert "recovery_pending" not in actual
    assert is_final_result(body)  # The diagnostic completed; the workspace remains blocked.


@pytest.mark.parametrize("noise", ["界" * 12000, "\x00" * 12000, "\ud800" * 12000])
def test_oversized_pending_failure_preserves_identity_and_redacted_blocker(noise):
    result = {
        "ok": False,
        "issue": 903,
        "operation": "write",
        "workspace": "builder-b",
        "github_repo": "owner/project",
        "branch": "builders/b",
        "parent": "a" * 40,
        "head": "b" * 40,
        "recovery_pending": True,
        "error": "verification failed; rollback incomplete",
        "cleanup_error": "network unavailable",
        "workspace_recovery": {
            "state": "blocked",
            "stage": "write_recovery",
            "error": noise + " password=example-secret; original marker retained",
            "observed_at": 1788820001,
            "issue": 903,
        },
        "verification": {
            "mode": "full",
            "ok": False,
            "steps": [{"step": "pytest", "returncode": 1, "timed_out": False}],
            "output": noise + "\nAssertionError: original verification evidence",
        },
        "repository_after": {"branch": "builders/b", "head": "b" * 40, "clean": False},
    }
    original = json.dumps(result)
    body = result_body(result)
    actual = decode(body)
    assert not is_final_result(body)
    for key in (
        "ok",
        "issue",
        "operation",
        "workspace",
        "github_repo",
        "branch",
        "parent",
        "head",
        "recovery_pending",
    ):
        assert actual[key] == result[key]
    blocker = actual["workspace_recovery"]
    for key in ("state", "stage", "observed_at", "issue"):
        assert blocker[key] == result["workspace_recovery"][key]
    assert len(json.dumps(blocker["error"], ensure_ascii=True)) <= 2048
    assert blocker["error"].endswith("original marker retained")
    assert "example-secret" not in body
    assert "[REDACTED" in blocker["error"]
    assert actual["diagnostic_tail"].endswith("AssertionError: original verification evidence")
    assert actual["repository_after"] == result["repository_after"]
    assert actual["verification"]["steps"] == result["verification"]["steps"]
    assert json.dumps(result) == original


@pytest.mark.parametrize("noise", ["🦉" * 12000, "\x00" * 12000, "\ud800" * 12000])
def test_oversized_recovery_check_success_preserves_explicit_clear(noise):
    result = {
        "ok": True,
        "issue": 904,
        "operation": "recovery-check",
        "workspace": "builder-a",
        "github_repo": "owner/project",
        "branch": "builders/a",
        "head": "c" * 40,
        "workspace_recovery": {"state": "clear", "checked_at": 1788820002},
        "extra": noise,
    }
    body = result_body(result)
    actual = decode(body)
    assert actual["workspace_recovery"] == result["workspace_recovery"]
    assert actual["workspace"] == result["workspace"]
    assert actual["head"] == result["head"]
    assert actual["operation"] == "recovery-check"
    assert "recovery_pending" not in actual
    assert is_final_result(body)
