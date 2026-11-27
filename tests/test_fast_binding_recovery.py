"""Uncommitted registry edits must never become durable routing authority."""

import json
import subprocess
from pathlib import Path

import pytest

from scripts.lbfast_base import AgentError
from scripts.lbfast_runtime import Agent
from scripts.lbfast_workspace_bindings import BINDINGS_FILE, read_bindings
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
    (repo / "a.txt").write_text("original\n")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-m", "base")
    git(repo, "push", "-u", "origin", branch)
    github_repo = {"local-bridge": "owner/control", "feature": "owner/project"}[name]
    configure_remote(repo, remote, github_repo, branch)
    return repo


def control_agent(root: Path, *, registered_feature: bool):
    control = initialize(root, "local-bridge", "control")
    feature = initialize(root, "feature", "feature")
    feature_spec = {"path": str(feature), "github_repo": "owner/project", "branch": "feature"}
    document = {
        "version": 1,
        "workspaces": {
            "local-bridge": {
                "path": str(control),
                "github_repo": "owner/control",
                "branch": "control",
            }
        },
    }
    if registered_feature:
        document["workspaces"]["feature"] = feature_spec
    (control / "config").mkdir()
    path = control / "config/workspaces.json"
    path.write_text(json.dumps(document))
    git(control, "add", "config/workspaces.json")
    git(control, "commit", "-m", "original registry")
    git(control, "push")
    agent = Agent(control, "owner/control", "control", 5)
    agent.workspace_registry()
    return agent, document, feature_spec


def test_startup_rolls_back_uncommitted_addition_without_binding_it(tmp_path):
    original, document, feature_spec = control_agent(tmp_path, registered_feature=False)
    registry_path = original.repo / "config/workspaces.json"
    old_registry = registry_path.read_bytes()
    bindings_path = original.repo / ".git" / BINDINGS_FILE
    old_bindings = bindings_path.read_bytes()
    before = original.head()
    original.mark_active(991, before)
    document["workspaces"]["feature"] = feature_spec
    registry_path.write_text(json.dumps(document))

    restarted = Agent(original.repo, "owner/control", "control", 5)
    restarted.startup_recover_workspaces()

    assert restarted.head() == restarted.remote_head() == before
    assert registry_path.read_bytes() == old_registry
    assert bindings_path.read_bytes() == old_bindings
    assert set(read_bindings(original.repo)) == {"local-bridge"}
    assert set(restarted.workspace_registry()) == {"local-bridge"}
    assert restarted.recovery_blocker("local-bridge") is None
    assert not restarted.active_marker.exists()
    assert git(original.repo, "status", "--porcelain") == ""


@pytest.mark.parametrize("declared_registry", [False, True])
def test_verifier_retarget_is_rejected_before_commit_and_restores_original_authority(
    tmp_path, monkeypatch, declared_registry
):
    agent, document, _feature_spec = control_agent(tmp_path, registered_feature=True)
    registry_path = agent.repo / "config/workspaces.json"
    old_registry = registry_path.read_bytes()
    bindings_path = agent.repo / ".git" / BINDINGS_FILE
    old_bindings = bindings_path.read_bytes()
    before = agent.head()
    verifier_ran = []

    def verification(_request):
        verifier_ran.append(True)
        document["workspaces"]["feature"]["branch"] = "unexpected-retarget"
        registry_path.write_text(json.dumps(document))
        return {"mode": "tests", "ok": True}

    monkeypatch.setattr(agent, "verify", verification)
    files = {"a.txt": "ordinary bounded edit\n"}
    if declared_registry:
        files["config/workspaces.json"] = old_registry.decode()
    with pytest.raises(AgentError, match="immutable"):
        agent.write({"base": before, "files": files}, 992)

    assert verifier_ran == [True]
    assert agent.head() == agent.remote_head() == before
    assert registry_path.read_bytes() == old_registry
    assert bindings_path.read_bytes() == old_bindings
    assert agent.workspace_registry()["feature"].branch == "feature"
    assert (agent.repo / "a.txt").read_text() == "original\n"
    assert not agent.active_marker.exists()
    assert git(agent.repo, "status", "--porcelain") == ""


def test_uncommitted_manual_addition_is_not_bound_by_inspection(tmp_path):
    agent, document, feature_spec = control_agent(tmp_path, registered_feature=False)
    path = agent.repo / "config/workspaces.json"
    before = path.read_bytes()
    bindings_path = agent.repo / ".git" / BINDINGS_FILE
    bound_before = bindings_path.read_bytes()
    document["workspaces"]["feature"] = feature_spec
    path.write_text(json.dumps(document))
    with pytest.raises(AgentError, match="uncommitted"):
        agent.workspace_registry()
    assert bindings_path.read_bytes() == bound_before
    path.write_bytes(before)
    assert set(agent.workspace_registry()) == {"local-bridge"}
