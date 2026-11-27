"""A failed checkout must not become authority over an unrelated workspace."""

import json
import subprocess
from pathlib import Path

import pytest

from scripts.lbfast_base import AgentError
from scripts.lbfast_runtime import Agent, WorkspaceAgent, WorkspaceRecoveryBlocked
from tests.fast_remote_support import configure_remote


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def initialize(root: Path, name: str, branch: str) -> Path:
    remote = root / f"{name}.git"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    repo = root / name
    subprocess.run(["git", "clone", str(remote), str(repo)], check=True, capture_output=True)
    git(repo, "switch", "-c", branch)
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.invalid")
    (repo / "a.txt").write_text(f"{name}\n")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-m", "base")
    git(repo, "push", "-u", "origin", branch)
    github_repo = {"local-bridge": "owner/control", "feature": "owner/project"}[name]
    configure_remote(repo, remote, github_repo, branch)
    return repo


@pytest.fixture
def workspaces(tmp_path: Path):
    control = initialize(tmp_path, "local-bridge", "control")
    feature = initialize(tmp_path, "feature", "feature")
    entries = {
        "local-bridge": {"path": str(control), "github_repo": "owner/control", "branch": "control"},
        "feature": {"path": str(feature), "github_repo": "owner/project", "branch": "feature"},
    }
    (control / "config").mkdir()
    (control / "config/workspaces.json").write_text(
        json.dumps({"version": 1, "workspaces": entries})
    )
    git(control, "add", "config/workspaces.json")
    git(control, "commit", "-m", "register workspaces")
    git(control, "push")
    agent = Agent(control, "owner/control", "control", 5)
    _spec, target = agent.target_agent({"workspace": "feature"})
    return agent, target


def request(operation: str, workspace: str = "feature", **fields):
    return {"version": 3, "op": operation, "workspace": workspace, **fields}


def transport(agent, monkeypatch):
    results, blocked, closed = [], [], []
    monkeypatch.setattr(agent, "completed", lambda number: False)
    monkeypatch.setattr(agent, "comment", lambda number, result: results.append(result))
    monkeypatch.setattr(agent, "comment_blocked", lambda number, result: blocked.append(result))
    monkeypatch.setattr(agent, "close", closed.append)
    return results, blocked, closed


def corrupt_marker(target):
    target.active_marker.write_text('{"unrecognized":"preserve me"}')
    (target.repo / "a.txt").write_text("manual work\n")
    return target.active_marker.read_bytes()


def test_startup_marker_failure_preserves_feature_and_serves_control(workspaces):
    agent, target = workspaces
    original = corrupt_marker(target)
    feature_head = target.head()
    agent.startup_recover_workspaces()
    assert agent.recovery_blocker("feature")["stage"] == "startup_recovery"
    assert agent.recovery_blocker("local-bridge") is None
    claimed = agent.execute(
        request("claim", "local-bridge", worker="writer", objective="healthy"), 1
    )
    before = agent.head()
    result = agent.execute(
        request(
            "write",
            "local-bridge",
            claim=claimed["lease"]["claim"],
            base=before,
            files={"healthy.txt": "written\n"},
            verify="none",
        ),
        2,
    )
    assert result["head"] == agent.remote_head() != before
    assert agent.coordination_status("local-bridge")["lease"]["head"] == result["head"]
    assert target.head() == feature_head
    assert target.active_marker.read_bytes() == original
    assert (target.repo / "a.txt").read_text() == "manual work\n"


def test_dirty_control_checkout_is_isolated_when_shared_authority_is_valid(workspaces):
    agent, target = workspaces
    (agent.repo / "a.txt").write_text("manual control change\n")
    agent.startup_recover_workspaces()
    assert agent.recovery_blocker("local-bridge") is not None
    assert agent.recovery_blocker("feature") is None
    assert agent.execute(request("status"), 3)["head"] == target.head()
    assert (agent.repo / "a.txt").read_text() == "manual control change\n"


@pytest.mark.parametrize("source", ["registry", "coordination", "control-directory"])
def test_shared_authority_failure_prevents_all_startup_recovery(workspaces, monkeypatch, source):
    agent, target = workspaces
    touched = []
    monkeypatch.setattr(agent, "startup_recover", lambda: touched.append("control"))
    monkeypatch.setattr(WorkspaceAgent, "startup_recover", lambda target: touched.append("feature"))
    if source == "registry":
        (agent.repo / "config/workspaces.json").write_text("malformed")
    elif source == "coordination":
        agent.coordination_path().write_text("malformed")
    else:
        original = agent.repo / ".git"
        moved = agent.repo / "git-moved"
        original.rename(moved)
        original.symlink_to(moved, target_is_directory=True)
    with pytest.raises((AgentError, OSError)):
        agent.startup_recover_workspaces()
    assert touched == []
    assert not target.active_marker.exists()


@pytest.mark.parametrize("operation", ["claim", "write", "test", "recipe", "resolve-proposal"])
def test_blocked_workspace_rejects_execution_before_checkout_access(
    workspaces, monkeypatch, operation
):
    agent, target = workspaces
    original = corrupt_marker(target)
    agent.startup_recover_workspaces()
    monkeypatch.setattr(
        WorkspaceAgent, "sync", lambda self: pytest.fail("blocked checkout was synced")
    )
    with pytest.raises(WorkspaceRecoveryBlocked) as failure:
        agent.execute(request(operation), 4)
    assert failure.value.payload["recovery_pending"] is True
    assert target.active_marker.read_bytes() == original


def test_blocked_status_coordination_proposal_release_need_no_checkout_access(
    workspaces, monkeypatch
):
    agent, target = workspaces
    lease = agent.execute(request("claim", worker="writer", objective="claim first"), 5)["lease"]
    corrupt_marker(target)
    agent.startup_recover_workspaces()
    monkeypatch.setattr(
        WorkspaceAgent, "sync", lambda self: pytest.fail("blocked checkout was synced")
    )
    results, blocked, closed = transport(agent, monkeypatch)
    for number, operation in enumerate(("status", "coordination"), 6):
        agent.process({"number": number, "body": json.dumps(request(operation))})
        assert results[-1]["workspace_recovery"]["state"] == "blocked"
        assert "head" not in results[-1]
        assert "recovery_pending" not in results[-1]
    proposal = agent.execute(request("proposal", worker="reviewer", objective="repair needed"), 8)
    released = agent.execute(request("release", claim=lease["claim"]), 9)
    assert proposal["proposal"]["workspace"] == "feature"
    assert released["lease"]["state"] == "released"
    assert closed == [6, 7]
    assert blocked == []


def test_recovery_check_never_removes_marker_or_partial_work(workspaces, monkeypatch):
    agent, target = workspaces
    target.mark_active(10, target.head())
    original = target.active_marker.read_bytes()
    (target.repo / "a.txt").write_text("partial\n")
    agent.block_workspace("feature", AgentError("rollback unavailable"), "execution", 10)
    for method in ("fetch", "sync", "rollback", "clear_active"):
        monkeypatch.setattr(
            WorkspaceAgent, method, lambda self: pytest.fail("check mutated checkout")
        )
    for _ in range(2):
        with pytest.raises(WorkspaceRecoveryBlocked):
            agent.execute(request("recovery-check"), 11)
    assert target.active_marker.read_bytes() == original
    assert (target.repo / "a.txt").read_text() == "partial\n"


def test_recovery_check_readmits_only_after_manual_repair(workspaces, monkeypatch):
    agent, target = workspaces
    original = corrupt_marker(target)
    agent.startup_recover_workspaces()
    assert target.active_marker.read_bytes() == original
    (target.repo / "a.txt").write_text("feature\n")
    target.active_marker.unlink()  # Explicit test operator repair, never the recheck operation.
    monkeypatch.setattr(WorkspaceAgent, "fetch", lambda self: pytest.fail("check fetched"))
    result = agent.execute(request("recovery-check"), 12)
    assert result["head"] == target.head()
    assert result["workspace_recovery"]["state"] == "clear"
    assert agent.recovery_blocker("feature") is None
    assert git(target.repo, "status", "--porcelain") == ""


@pytest.mark.parametrize("with_marker", [False, True])
def test_original_issue_commit_can_recover_through_blocker(workspaces, monkeypatch, with_marker):
    agent, target = workspaces
    before = target.head()
    if with_marker:
        target.mark_active(13, before)
    (target.repo / "a.txt").write_text("committed\n")
    git(target.repo, "add", "a.txt")
    git(target.repo, "commit", "-m", "feature commit", "-m", "LBFAST-Issue: 13")
    commit = target.head()
    agent.block_workspace("feature", AgentError("push outcome unavailable"), "write_recovery", 13)
    results, blocked, closed = transport(agent, monkeypatch)
    agent.process(
        {"number": 13, "body": json.dumps(request("write", files={"a.txt": "must not run"}))}
    )
    assert results[0]["ok"] is True
    assert results[0]["head"] == target.remote_head() == commit
    assert results[0]["recovered"] is True
    assert closed == [13] and blocked == []
    assert not target.active_marker.exists()
    assert agent.recovery_blocker("feature") is None
    assert git(target.repo, "rev-list", "--count", "HEAD") == "2"


def test_unrelated_issue_cannot_push_or_clear_matching_marker(workspaces, monkeypatch):
    agent, target = workspaces
    before = target.head()
    target.mark_active(14, before)
    (target.repo / "a.txt").write_text("committed\n")
    git(target.repo, "add", "a.txt")
    git(target.repo, "commit", "-m", "feature commit", "-m", "LBFAST-Issue: 14")
    marker = target.active_marker.read_bytes()
    agent.block_workspace("feature", AgentError("push outcome unavailable"), "write_recovery", 14)
    monkeypatch.setattr(
        WorkspaceAgent, "recover_write", lambda self, number: pytest.fail("wrong Issue recovered")
    )
    results, blocked, closed = transport(agent, monkeypatch)
    for _ in range(2):
        agent.process({"number": 15, "body": json.dumps(request("write"))})
    assert blocked[0] == blocked[1]
    assert blocked[0]["workspace_recovery"]["issue"] == 14
    assert results == closed == []
    assert target.active_marker.read_bytes() == marker
    assert target.remote_head() == before


def test_matching_issue_does_not_bypass_invalid_marker_state(workspaces, monkeypatch):
    agent, target = workspaces
    target.mark_active(16, target.head())
    (target.repo / "a.txt").write_text("unrelated commit\n")
    git(target.repo, "add", "a.txt")
    git(target.repo, "commit", "-m", "manual commit without Issue trailer")
    marker = target.active_marker.read_bytes()
    agent.startup_recover_workspaces()
    monkeypatch.setattr(
        WorkspaceAgent, "recover_write", lambda self, number: pytest.fail("invalid marker admitted")
    )
    results, blocked, closed = transport(agent, monkeypatch)
    agent.process({"number": 16, "body": json.dumps(request("write"))})
    assert blocked[0]["recovery_pending"] is True
    assert results == closed == []
    assert target.active_marker.read_bytes() == marker


def test_runtime_recovery_failure_blocks_subsequent_workspace_execution(workspaces, monkeypatch):
    agent, target = workspaces

    def unavailable(self, number):
        raise AgentError("remote unavailable")

    monkeypatch.setattr(WorkspaceAgent, "recover_write", unavailable)
    results, blocked, closed = transport(agent, monkeypatch)
    agent.process({"number": 17, "body": json.dumps(request("write"))})
    assert agent.recovery_blocker("feature")["issue"] == 17
    with pytest.raises(WorkspaceRecoveryBlocked):
        agent.execute(request("test"), 18)
    assert agent.execute(request("status", "local-bridge"), 19)["head"] == agent.head()
    assert blocked[0]["recovery_pending"] is True
    assert results == closed == []
    assert not target.active_marker.exists()


def test_pending_receipt_replays_before_registry_or_blocker_validation(workspaces, monkeypatch):
    agent, target = workspaces
    result = agent.execute(request("proposal", worker="scout", objective="saved advisory"), 20)
    agent.block_workspace("feature", AgentError("broken marker"), "startup_recovery")
    (agent.repo / "config/workspaces.json").write_text("invalid registry")
    results, blocked, closed = transport(agent, monkeypatch)
    agent.process({"number": 20, "body": "edited invalid request"})
    assert results[0]["proposal"] == result["proposal"]
    assert results[0]["replayed"] is True
    assert closed == [20] and blocked == []
    assert agent.pending_coordination_result(20) is None
    assert not target.active_marker.exists()


def test_blocker_diagnostics_are_redacted_bounded_and_stable(workspaces):
    agent, _target = workspaces
    error = AgentError("https://user:credential@example.invalid/repo " + "x" * 5000)
    first = agent.block_workspace("feature", error, "startup_recovery")
    second = agent.block_workspace("feature", error, "startup_recovery")
    assert first == second
    assert len(first["error"]) <= 1000
    assert "credential" not in json.dumps(first)
    first["error"] = "caller mutation"
    assert agent.recovery_blocker("feature")["error"] != "caller mutation"
