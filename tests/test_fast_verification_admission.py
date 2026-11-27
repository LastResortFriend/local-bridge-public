"""Verification admission failure identity and boundary regressions."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scripts import lbfast_verify
from scripts.lbfast_base import AgentError, git
from scripts.lbfast_execution import VerificationError
from scripts.lbfast_github import MAX_RESULT_BYTES, result_body
from scripts.lbfast_recipes import run_recipe
from scripts.lbfast_repo import RepoMixin
from scripts.lbfast_runtime import Agent
from scripts.lbfast_verify import VerifyMixin
from scripts.lbfast_write import WriteMixin, WriteRecoveryError
from tests.fast_remote_support import configure_remote


class Harness(WriteMixin, VerifyMixin, RepoMixin):
    def __init__(
        self,
        repo: Path,
        *,
        profile: str = "local-bridge",
        interpreter: Path | None = None,
        cleanup_failure: bool = False,
    ) -> None:
        super().__init__(repo, "owner/repo", "test", 0)
        self.verification_profile = profile
        self.test_python = interpreter or repo / "missing-python"
        self.cleanup_failure = cleanup_failure
        self.marker_issue: int | None = None
        self.mark_calls = 0
        self.rollback_calls = 0
        self.clear_calls = 0

    def sync(self) -> None:
        return None

    def mark_active(self, number: int, before: str) -> None:
        assert before == self.head()
        self.mark_calls += 1
        self.marker_issue = number

    def rollback(self) -> None:
        self.rollback_calls += 1
        if self.cleanup_failure:
            raise AgentError("injected cleanup failure")
        git(self.repo, "reset", "--hard", "HEAD")

    def clear_active(self) -> None:
        self.clear_calls += 1
        self.marker_issue = None


class FailureSurface:
    def selected_workspace(self, _request: dict[str, Any]) -> Any:
        return SimpleNamespace(name="fixture", github_repo="owner/repo")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    remote = tmp_path / "origin.git"
    git(tmp_path, "init", "--bare", str(remote))
    result = tmp_path / "repo"
    git(tmp_path, "clone", str(remote), str(result))
    git(result, "switch", "-c", "test")
    git(result, "config", "user.name", "Test")
    git(result, "config", "user.email", "test@example.invalid")
    (result / "tracked.txt").write_text("base\n")
    (result / "tests").mkdir()
    (result / "tests" / "test_ok.py").write_text("def test_ok():\n    assert True\n")
    git(result, "add", ".")
    git(result, "commit", "-m", "base")
    git(result, "push", "-u", "origin", "test")
    configure_remote(result, remote, "owner/repo", "test")
    assert git(result, "remote", "get-url", "origin").stdout.strip() == (
        "https://github.com/owner/repo.git"
    )
    assert (
        git(result, "rev-parse", "refs/remotes/origin/test").stdout.strip()
        == git(result, "rev-parse", "HEAD").stdout.strip()
    )
    assert git(result, "status", "--porcelain").stdout == ""
    return result


def decode_result(body: str) -> dict[str, Any]:
    fence = chr(96) * 3
    return json.loads(body.split(f"{fence}json\n", 1)[1].split(f"\n{fence}", 1)[0])


def verification_payload(error: VerificationError) -> dict[str, Any]:
    value = error.payload["verification"]
    assert value["ok"] is False
    assert value["steps"] == []
    assert value["output"] == ""
    assert value["output_truncated"] is False
    assert "step" not in value
    assert "returncode" not in value
    assert "timed_out" not in value
    return value


@pytest.mark.parametrize("profile", ["local-bridge", "python-project"])
@pytest.mark.parametrize("mode", ["tests", "full"])
@pytest.mark.parametrize(
    "case",
    [
        "missing-interpreter",
        "malformed-list",
        "oversized-list",
        "invalid-path",
        "symlink-escape",
        "symlink-loop",
    ],
)
def test_admission_failures_retain_selected_identity_without_commands(
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    profile: str,
    mode: str,
    case: str,
) -> None:
    interpreter = repo / "missing-python" if case == "missing-interpreter" else Path(sys.executable)
    agent = Harness(repo, profile=profile, interpreter=interpreter)
    request: dict[str, Any] = {"verify": mode}
    if case == "malformed-list":
        request["tests"] = "tests/test_ok.py"
    elif case == "oversized-list":
        request["tests"] = ["tests/test_ok.py"] * 51
    elif case == "invalid-path":
        request["tests"] = ["../escape.py"]
    elif case == "symlink-escape":
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "test.py").write_text("raise RuntimeError\n")
        (repo / "escape").symlink_to(outside, target_is_directory=True)
        request["tests"] = ["escape/test.py"]
    elif case == "symlink-loop":
        (repo / "loop").symlink_to("loop")
        request["tests"] = ["loop"]

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("verification command must not run")

    monkeypatch.setattr(lbfast_verify, "run_diagnostic", forbidden)
    with pytest.raises(VerificationError) as caught:
        agent.verify(request)
    payload = verification_payload(caught.value)
    assert payload["mode"] == mode
    assert payload["verification_profile"] == profile
    assert payload["scope"] == (
        "scripts-and-tests" if profile == "local-bridge" else "project-root"
    )


@pytest.mark.parametrize(
    ("verification_request", "profile"),
    [
        ({"verify": "unknown"}, "local-bridge"),
        ({"verify": "tests"}, "unknown"),
    ],
)
def test_invalid_mode_or_profile_does_not_fabricate_verification_identity(
    repo: Path, verification_request: dict[str, Any], profile: str
) -> None:
    agent = Harness(repo, profile=profile, interpreter=Path(sys.executable))
    with pytest.raises(AgentError) as caught:
        agent.verify(verification_request)
    assert getattr(caught.value, "payload", {}) == {}


def test_verify_none_preserves_exact_legacy_shape(repo: Path) -> None:
    agent = Harness(repo, profile="python-project")
    assert agent.verify({"verify": "none"}) == {"mode": "none", "ok": True}


@pytest.mark.parametrize("operation", ["test", "recipe"])
def test_failure_result_and_serialization_preserve_caller_identity(
    repo: Path, operation: str
) -> None:
    agent = Harness(repo, profile="python-project")
    request = {"version": 3, "op": operation, "workspace": "fixture"}
    if operation == "recipe":
        request["recipe"] = "full-verify"
    with pytest.raises(VerificationError) as caught:
        if operation == "test":
            agent.test({"verify": "tests"})
        else:
            run_recipe(agent, "full-verify")
    result = Agent.failure_result(FailureSurface(), request, 8101, caught.value)
    decoded = decode_result(result_body(result))
    verification = verification_payload(caught.value)
    assert decoded["operation"] == operation
    assert decoded["workspace"] == "fixture"
    assert decoded["github_repo"] == "owner/repo"
    assert decoded["verification"] == verification
    if operation == "recipe":
        assert decoded["recipe"] == "full-verify"
    else:
        assert decoded["repository_after"]["clean"] is True


@pytest.mark.parametrize("operation", ["test", "recipe"])
def test_unresolved_symlink_retains_identity_through_real_caller_serialization(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    agent = Harness(repo, profile="python-project", interpreter=Path(sys.executable))
    request = {"version": 3, "op": operation, "workspace": "fixture"}
    if operation == "test":
        (repo / "loop").symlink_to("loop")
        invoke = lambda: agent.test({"verify": "tests", "tests": ["loop"]})
    else:
        (repo / "tests" / "test_ok.py").unlink()
        (repo / "tests").rmdir()
        (repo / "tests").symlink_to("tests")
        request["recipe"] = "full-verify"
        invoke = lambda: run_recipe(agent, "full-verify")

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("verification command must not run")

    monkeypatch.setattr(lbfast_verify, "run_diagnostic", forbidden)
    with pytest.raises(VerificationError) as caught:
        invoke()
    result = Agent.failure_result(FailureSurface(), request, 8104, caught.value)
    decoded = decode_result(result_body(result))
    verification = verification_payload(caught.value)
    assert decoded["operation"] == operation
    assert decoded["workspace"] == "fixture"
    assert decoded["verification"] == verification
    assert verification["verification_profile"] == "python-project"
    assert verification["scope"] == "project-root"
    if operation == "recipe":
        assert decoded["recipe"] == "full-verify"
    else:
        assert "repository_after" in decoded


@pytest.mark.parametrize("cleanup_failure", [False, True])
def test_write_cleanup_retains_verification_and_original_issue_semantics(
    repo: Path, cleanup_failure: bool
) -> None:
    agent = Harness(repo, profile="python-project", cleanup_failure=cleanup_failure)
    before = agent.head()
    request = {
        "base": before,
        "files": {"tracked.txt": "changed\n"},
        "verify": "tests",
    }
    expected = WriteRecoveryError if cleanup_failure else VerificationError
    with pytest.raises(expected) as caught:
        agent.write(request, 8102)
    payload = verification_payload(caught.value)
    assert payload["verification_profile"] == "python-project"
    assert payload["scope"] == "project-root"
    assert agent.mark_calls == 1
    assert agent.rollback_calls == 1
    if cleanup_failure:
        assert caught.value.payload["recovery_pending"] is True
        assert agent.clear_calls == 0
        assert agent.marker_issue == 8102
        assert (repo / "tracked.txt").read_text() == "changed\n"
    else:
        assert agent.clear_calls == 1
        assert agent.marker_issue is None
        assert (repo / "tracked.txt").read_text() == "base\n"
        assert git(repo, "status", "--porcelain").stdout == ""


def test_oversized_transport_keeps_profile_scope_and_empty_steps() -> None:
    body = result_body(
        {
            "ok": False,
            "issue": 8103,
            "operation": "test",
            "workspace": "fixture",
            "verification": {
                "mode": "full",
                "ok": False,
                "verification_profile": "python-project",
                "scope": "project-root",
                "output": "x" * (MAX_RESULT_BYTES * 2),
                "steps": [],
                "output_truncated": False,
            },
        }
    )
    decoded = decode_result(body)
    assert len(body.encode()) <= MAX_RESULT_BYTES
    assert decoded["result_truncated"] is True
    assert decoded["verification"]["verification_profile"] == "python-project"
    assert decoded["verification"]["scope"] == "project-root"
    assert decoded["verification"]["steps"] == []
