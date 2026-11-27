import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

import scripts.lbfast_write as write_module
from scripts.lbfast_base import AgentError
from scripts.lbfast_runtime import Agent
from scripts.lbfast_workspaces import (
    WorkspaceSpec,
    load_workspace_registry,
    parse_workspace_registry,
    select_workspace,
)
from tests.fast_remote_support import configure_remote


def registry_document(root: Path) -> dict[str, object]:
    return {
        "version": 1,
        "workspaces": {
            "local-bridge": {
                "path": str(root / "local-bridge"),
                "github_repo": "example-owner/local-bridge",
                "branch": "workbench",
            }
        },
    }


def test_parse_workspace_registry_accepts_bounded_project_path(tmp_path: Path) -> None:
    root = tmp_path / "Projects"
    document = registry_document(root)
    registry = parse_workspace_registry(document, project_root=root)
    assert registry == {
        "local-bridge": WorkspaceSpec(
            name="local-bridge",
            repo=(root / "local-bridge").resolve(),
            github_repo="example-owner/local-bridge",
            branch="workbench",
        )
    }


@pytest.mark.parametrize(
    "path_value",
    ["relative/repo", "ROOT", "OUTSIDE"],
)
def test_parse_workspace_registry_rejects_unconfined_paths(tmp_path: Path, path_value: str) -> None:
    root = tmp_path / "Projects"
    document = registry_document(root)
    if path_value == "ROOT":
        value = str(root)
    elif path_value == "OUTSIDE":
        value = str(tmp_path / "other")
    else:
        value = path_value
    document["workspaces"]["local-bridge"]["path"] = value
    with pytest.raises(AgentError, match="workspace path"):
        parse_workspace_registry(document, project_root=root)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("name", "Bad Name", "workspace name"),
        ("github_repo", "not-a-repository", "GitHub repository"),
        ("branch", "../escape", "workspace branch"),
        ("branch", "bad..branch", "workspace branch"),
        ("branch", "bad//branch", "workspace branch"),
        ("branch", "branch.lock", "workspace branch"),
        ("branch", "branch@{1}", "workspace branch"),
    ],
)
def test_parse_workspace_registry_rejects_invalid_identity_fields(
    tmp_path: Path, field: str, value: str, message: str
) -> None:
    root = tmp_path / "Projects"
    document = registry_document(root)
    if field == "name":
        spec = document["workspaces"].pop("local-bridge")
        document["workspaces"][value] = spec
    else:
        document["workspaces"]["local-bridge"][field] = value
    with pytest.raises(AgentError, match=message):
        parse_workspace_registry(document, project_root=root)


def test_parse_workspace_registry_selects_finite_verification_profile(tmp_path: Path) -> None:
    root = tmp_path / "Projects"
    document = registry_document(root)
    document["workspaces"]["local-bridge"]["verification_profile"] = "python-project"
    registry = parse_workspace_registry(document, project_root=root)
    assert registry["local-bridge"].verification_profile == "python-project"


@pytest.mark.parametrize("value", [None, True, 1, [], "other"])
def test_parse_workspace_registry_rejects_invalid_verification_profile(
    tmp_path: Path, value: object
) -> None:
    root = tmp_path / "Projects"
    document = registry_document(root)
    document["workspaces"]["local-bridge"]["verification_profile"] = value
    with pytest.raises(AgentError, match="verification_profile"):
        parse_workspace_registry(document, project_root=root)


def test_parse_workspace_registry_rejects_non_daemon_recipe(tmp_path: Path) -> None:
    root = tmp_path / "Projects"
    document = registry_document(root)
    document["workspaces"]["local-bridge"]["recipes"] = ["shell-anything"]
    with pytest.raises(AgentError, match="daemon-defined"):
        parse_workspace_registry(document, project_root=root)


def test_parse_workspace_registry_rejects_duplicate_resolved_paths(tmp_path: Path) -> None:
    root = tmp_path / "Projects"
    document = registry_document(root)
    document["workspaces"]["alias"] = {
        "path": str(root / "nested" / ".." / "local-bridge"),
        "github_repo": "example-owner/local-bridge",
        "branch": "other",
    }
    with pytest.raises(AgentError, match="duplicated"):
        parse_workspace_registry(document, project_root=root)


@pytest.mark.parametrize(
    "document",
    [
        {},
        {"version": 2, "workspaces": {}},
        {"version": 1, "workspaces": {}},
        {"version": 1, "workspaces": [], "extra": True},
    ],
)
def test_parse_workspace_registry_rejects_invalid_document_shape(
    tmp_path: Path, document: object
) -> None:
    with pytest.raises(AgentError):
        parse_workspace_registry(document, project_root=tmp_path / "Projects")


def test_load_and_select_workspace_defaults_to_local_bridge(tmp_path: Path) -> None:
    root = tmp_path / "Projects"
    path = tmp_path / "workspaces.json"
    path.write_text(json.dumps(registry_document(root)))
    registry = load_workspace_registry(path, project_root=root)
    assert select_workspace(registry).name == "local-bridge"
    with pytest.raises(AgentError, match="unknown workspace"):
        select_workspace(registry, "sampleapp")


def run_git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def init_workspace(root: Path, name: str, branch: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    remote = root / f"{name}.git"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    repo = root / name
    subprocess.run(["git", "clone", str(remote), str(repo)], check=True, capture_output=True)
    run_git(repo, "switch", "-c", branch)
    run_git(repo, "config", "user.name", "Test")
    run_git(repo, "config", "user.email", "test@example.invalid")
    (repo / "a.txt").write_text(f"{name}\n")
    run_git(repo, "add", "a.txt")
    run_git(repo, "commit", "-m", "base")
    run_git(repo, "push", "-u", "origin", branch)
    github_repo = {"local-bridge": "owner/control", "sampleapp": "owner/sampleapp"}[name]
    configure_remote(repo, remote, github_repo, branch)
    return repo


def install_runtime_registry(control: Path, target: Path) -> None:
    config = control / "config"
    config.mkdir()
    document = {
        "version": 1,
        "workspaces": {
            "local-bridge": {
                "path": str(control),
                "github_repo": "owner/control",
                "branch": "control",
            },
            "sampleapp": {
                "path": str(target),
                "github_repo": "owner/sampleapp",
                "branch": "dev",
                "recipes": ["inspect-status"],
                "verification_profile": "python-project",
            },
        },
    }
    (config / "workspaces.json").write_text(json.dumps(document))
    run_git(control, "add", "config/workspaces.json")
    run_git(control, "commit", "-m", "workspace registry")
    run_git(control, "push")


def test_runtime_routes_status_to_registered_workspace(tmp_path: Path) -> None:
    root = tmp_path / "Projects"
    control = init_workspace(root, "local-bridge", "control")
    target = init_workspace(root, "sampleapp", "dev")
    install_runtime_registry(control, target)
    agent = Agent(control, "owner/control", "control", 5)
    result = agent.execute({"version": 3, "op": "status", "workspace": "sampleapp"}, 1)
    assert result["workspace"] == "sampleapp"
    assert result["github_repo"] == "owner/sampleapp"
    assert result["branch"] == "dev"
    assert result["head"] == run_git(target, "rev-parse", "HEAD")
    assert result["working_tree"] == ""


def test_runtime_defaults_status_to_control_workspace(tmp_path: Path) -> None:
    root = tmp_path / "Projects"
    control = init_workspace(root, "local-bridge", "control")
    target = init_workspace(root, "sampleapp", "dev")
    install_runtime_registry(control, target)
    agent = Agent(control, "owner/control", "control", 5)
    result = agent.execute({"version": 3, "op": "status"}, 1)
    assert result["workspace"] == "local-bridge"
    assert result["github_repo"] == "owner/control"
    assert result["head"] == run_git(control, "rev-parse", "HEAD")


def marker_target(tmp_path: Path) -> Agent:
    root = tmp_path / "Projects"
    control = init_workspace(root, "local-bridge", "control")
    target_repo = init_workspace(root, "sampleapp", "dev")
    install_runtime_registry(control, target_repo)
    agent = Agent(control, "owner/control", "control", 5)
    return agent.target_agent({"workspace": "sampleapp"})[1]


def test_workspace_agent_binds_marker_identity_and_disables_reload(tmp_path: Path) -> None:
    root = tmp_path / "Projects"
    control = init_workspace(root, "local-bridge", "control")
    target_repo = init_workspace(root, "sampleapp", "dev")
    install_runtime_registry(control, target_repo)
    agent = Agent(control, "owner/control", "control", 5)
    workspace, target = agent.target_agent({"workspace": "sampleapp"})
    assert workspace.name == "sampleapp"
    assert target.github_repo == "owner/sampleapp"
    assert target.verification_profile == "python-project"
    assert target.allow_runtime_reload is False
    target.mark_active(91, target.head())
    marker = json.loads(target.active_marker.read_text())
    assert marker["workspace"] == "sampleapp"
    assert marker["github_repo"] == "owner/sampleapp"
    assert marker["branch"] == "dev"
    assert marker["issue"] == 91
    assert not (control / ".git" / "lbfast-active-write.json").exists()
    target.clear_active()


def test_active_marker_directory_sync_orders_publication_and_clear(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = marker_target(tmp_path)
    events: list[str] = []
    marker_expected_during_directory_sync = True
    original_fsync = os.fsync
    original_replace = os.replace

    def recording_fsync(descriptor: int) -> None:
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            assert target.active_marker.exists() is marker_expected_during_directory_sync
            events.append("directory-fsync")
        else:
            events.append("file-fsync")
        original_fsync(descriptor)

    def recording_replace(source, destination) -> None:
        events.append("replace")
        original_replace(source, destination)

    monkeypatch.setattr(os, "fsync", recording_fsync)
    monkeypatch.setattr(os, "replace", recording_replace)

    target.mark_active(92, target.head())
    assert events == ["file-fsync", "replace", "directory-fsync"]

    events.clear()
    marker_expected_during_directory_sync = False
    target.clear_active()
    assert events == ["directory-fsync"]
    assert not target.active_marker.exists()


@pytest.mark.parametrize(
    ("failure_stage", "message"),
    [
        ("open", "cannot open active write marker Git directory"),
        ("fsync", "cannot fsync active write marker Git directory"),
    ],
)
def test_mark_active_surfaces_directory_failure_after_replace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_stage: str,
    message: str,
) -> None:
    target = marker_target(tmp_path)
    marker_parent = os.fspath(target.active_marker.parent)
    if failure_stage == "open":
        original_open = os.open

        def failing_open(path, flags, mode=0o777, *, dir_fd=None):
            if flags & os.O_DIRECTORY and os.fspath(path) == marker_parent:
                raise OSError("simulated marker directory open failure")
            return original_open(path, flags, mode, dir_fd=dir_fd)

        monkeypatch.setattr(os, "open", failing_open)
    else:
        original_fsync = os.fsync

        def failing_fsync(descriptor: int) -> None:
            if stat.S_ISDIR(os.fstat(descriptor).st_mode):
                raise OSError("simulated marker directory fsync failure")
            original_fsync(descriptor)

        monkeypatch.setattr(os, "fsync", failing_fsync)

    with pytest.raises(AgentError, match=message):
        target.mark_active(93, target.head())
    assert target.active_marker.exists()


@pytest.mark.parametrize(
    ("failure_stage", "message"),
    [
        ("open", "cannot open active write marker Git directory"),
        ("fsync", "cannot fsync active write marker Git directory"),
    ],
)
def test_clear_active_surfaces_directory_failure_after_unlink(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_stage: str,
    message: str,
) -> None:
    target = marker_target(tmp_path)
    target.active_marker.write_text("{}")
    marker_parent = os.fspath(target.active_marker.parent)
    if failure_stage == "open":
        original_open = os.open

        def failing_open(path, flags, mode=0o777, *, dir_fd=None):
            if flags & os.O_DIRECTORY and os.fspath(path) == marker_parent:
                raise OSError("simulated marker directory open failure")
            return original_open(path, flags, mode, dir_fd=dir_fd)

        monkeypatch.setattr(os, "open", failing_open)
    else:
        original_fsync = os.fsync

        def failing_fsync(descriptor: int) -> None:
            if stat.S_ISDIR(os.fstat(descriptor).st_mode):
                raise OSError("simulated marker directory fsync failure")
            original_fsync(descriptor)

        monkeypatch.setattr(os, "fsync", failing_fsync)

    with pytest.raises(AgentError, match=message):
        target.clear_active()
    assert not target.active_marker.exists()


def test_clear_active_missing_marker_skips_directory_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = marker_target(tmp_path)

    def unexpected_sync() -> None:
        pytest.fail("missing marker must not create a directory durability transition")

    monkeypatch.setattr(target, "_sync_active_marker_directory", unexpected_sync)
    target.clear_active()


def test_external_workspace_recovery_never_requests_control_reload(tmp_path: Path) -> None:
    root = tmp_path / "Projects"
    control = init_workspace(root, "local-bridge", "control")
    target_repo = init_workspace(root, "sampleapp", "dev")
    install_runtime_registry(control, target_repo)
    agent = Agent(control, "owner/control", "control", 5)
    _workspace, target = agent.target_agent({"workspace": "sampleapp"})
    assert not target.recovered_reload({"changed_paths": ["scripts/local_bridge_fast_agent.py"]})


def test_external_workspace_recovers_local_issue_commit_by_push(tmp_path: Path) -> None:
    root = tmp_path / "Projects"
    control = init_workspace(root, "local-bridge", "control")
    target_repo = init_workspace(root, "sampleapp", "dev")
    install_runtime_registry(control, target_repo)
    control_head = run_git(control, "rev-parse", "HEAD")
    agent = Agent(control, "owner/control", "control", 5)
    _workspace, target = agent.target_agent({"workspace": "sampleapp"})
    (target_repo / "a.txt").write_text("changed\n")
    run_git(target_repo, "add", "a.txt")
    run_git(target_repo, "commit", "-m", "change", "-m", "LBFAST-Issue: 201")
    commit = run_git(target_repo, "rev-parse", "HEAD")
    recovered = target.recover_write(201)
    assert recovered is not None
    assert recovered["head"] == commit
    assert recovered["recovered_push"] is True
    assert target.remote_head() == commit
    assert run_git(control, "rev-parse", "HEAD") == control_head


def test_external_workspace_recovers_pushed_unreported_commit(tmp_path: Path) -> None:
    root = tmp_path / "Projects"
    control = init_workspace(root, "local-bridge", "control")
    target_repo = init_workspace(root, "sampleapp", "dev")
    install_runtime_registry(control, target_repo)
    control_head = run_git(control, "rev-parse", "HEAD")
    agent = Agent(control, "owner/control", "control", 5)
    _workspace, target = agent.target_agent({"workspace": "sampleapp"})
    (target_repo / "a.txt").write_text("changed\n")
    run_git(target_repo, "add", "a.txt")
    run_git(target_repo, "commit", "-m", "change", "-m", "LBFAST-Issue: 202")
    commit = run_git(target_repo, "rev-parse", "HEAD")
    run_git(target_repo, "push")
    recovered = target.recover_write(202)
    assert recovered is not None
    assert recovered["head"] == commit
    assert "recovered_push" not in recovered
    assert target.remote_head() == commit
    assert run_git(control, "rev-parse", "HEAD") == control_head


def test_completed_external_write_replay_recovers_selected_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "Projects"
    control = init_workspace(root, "local-bridge", "control")
    target_repo = init_workspace(root, "sampleapp", "dev")
    install_runtime_registry(control, target_repo)
    control_head = run_git(control, "rev-parse", "HEAD")
    (target_repo / "a.txt").write_text("changed\n")
    run_git(target_repo, "add", "a.txt")
    run_git(target_repo, "commit", "-m", "change", "-m", "LBFAST-Issue: 203")
    run_git(target_repo, "push")
    agent = Agent(control, "owner/control", "control", 5)
    monkeypatch.setattr(agent, "completed", lambda _number: True)
    closed: list[int] = []
    monkeypatch.setattr(agent, "close", closed.append)
    reload_requested = agent.process(
        {
            "number": 203,
            "body": '{"version":3,"op":"write","workspace":"sampleapp","files":{}}',
        }
    )
    assert reload_requested is False
    assert closed == [203]
    assert run_git(control, "rev-parse", "HEAD") == control_head


@pytest.mark.parametrize("accepted", [False, True])
@pytest.mark.parametrize("recovery_available", [False, True])
def test_external_workspace_push_failure_reconciles_or_preserves_only_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, accepted: bool, recovery_available: bool
) -> None:
    root = tmp_path / "Projects"
    control = init_workspace(root, "local-bridge", "control")
    target_repo = init_workspace(root, "sampleapp", "dev")
    install_runtime_registry(control, target_repo)
    control_head = run_git(control, "rev-parse", "HEAD")
    agent = Agent(control, "owner/control", "control", 5)
    _workspace, target = agent.target_agent({"workspace": "sampleapp"})
    before = target.head()
    original_git = write_module.git

    def fail_push(repo: Path, *args: str, **kwargs: object):
        if args and args[0] == "push":
            if accepted:
                original_git(repo, *args, **kwargs)
            raise AgentError("simulated push reply failure")
        return original_git(repo, *args, **kwargs)

    def fail_recovery(number: int):
        raise AgentError("remote unavailable during reconciliation")

    monkeypatch.setattr(write_module, "git", fail_push)
    request = {
        "base": before,
        "files": {"scripts/lbfast_runtime.py": "# external runtime path\n"},
        "verify": "none",
        "message": "external test write",
    }
    if recovery_available:
        result = target.write(request, 204)
        assert result["parent"] == before
        assert result["head"] == target.head() == target.remote_head()
        assert result["recovered"] is True
        assert result["reload"] is False
        assert result.get("recovered_push", False) is not accepted
        assert not target.active_marker.exists()
    else:
        monkeypatch.setattr(target, "recover_write", fail_recovery)
        with pytest.raises(AgentError, match="simulated push reply failure") as failure:
            target.write(request, 204)
        assert failure.value.payload["recovery_pending"] is True
        assert failure.value.payload["stage"] == "write_recovery"
        assert failure.value.payload["head"] == target.head()
        assert "remote unavailable" in failure.value.payload["cleanup_error"]
        assert target.active_marker.exists()
        remote = run_git(target_repo, "ls-remote", "fixture", "refs/heads/dev").split()[0]
        assert remote == (target.head() if accepted else before)
    assert target.head() != before
    assert run_git(target_repo, "rev-list", "--count", "HEAD") == "2"
    assert (target_repo / "scripts/lbfast_runtime.py").read_text() == "# external runtime path\n"
    assert run_git(target_repo, "status", "--porcelain") == ""
    assert run_git(control, "rev-parse", "HEAD") == control_head
    assert run_git(control, "status", "--porcelain") == ""
    assert not agent.active_marker.exists()


def test_external_workspace_write_commits_and_pushes_without_control_reload(tmp_path: Path) -> None:
    root = tmp_path / "Projects"
    control = init_workspace(root, "local-bridge", "control")
    target_repo = init_workspace(root, "sampleapp", "dev")
    install_runtime_registry(control, target_repo)
    control_head = run_git(control, "rev-parse", "HEAD")
    agent = Agent(control, "owner/control", "control", 5)
    _workspace, target = agent.target_agent({"workspace": "sampleapp"})
    before = target.head()
    result = target.write(
        {
            "base": before,
            "files": {"b.txt": "external\n"},
            "verify": "none",
            "message": "external write",
        },
        205,
    )
    assert result["parent"] == before
    assert result["head"] == target.remote_head()
    assert result["reload"] is False
    assert (target_repo / "b.txt").read_text() == "external\n"
    assert run_git(control, "rev-parse", "HEAD") == control_head


def test_external_workspace_write_rejects_stale_base_without_mutation(tmp_path: Path) -> None:
    root = tmp_path / "Projects"
    control = init_workspace(root, "local-bridge", "control")
    target_repo = init_workspace(root, "sampleapp", "dev")
    install_runtime_registry(control, target_repo)
    control_head = run_git(control, "rev-parse", "HEAD")
    agent = Agent(control, "owner/control", "control", 5)
    _workspace, target = agent.target_agent({"workspace": "sampleapp"})
    before = target.head()
    with pytest.raises(AgentError, match="base mismatch"):
        target.write(
            {
                "base": "0" * 40,
                "files": {"b.txt": "should not exist\n"},
                "verify": "none",
            },
            206,
        )
    assert target.head() == before
    assert target.remote_head() == before
    assert not (target_repo / "b.txt").exists()
    assert not target.active_marker.exists()
    assert run_git(control, "rev-parse", "HEAD") == control_head


def test_external_workspace_startup_recovery_cleans_only_daemon_owned_dirty_target(
    tmp_path: Path,
) -> None:
    root = tmp_path / "Projects"
    control = init_workspace(root, "local-bridge", "control")
    target_repo = init_workspace(root, "sampleapp", "dev")
    install_runtime_registry(control, target_repo)
    control_head = run_git(control, "rev-parse", "HEAD")
    agent = Agent(control, "owner/control", "control", 5)
    _workspace, target = agent.target_agent({"workspace": "sampleapp"})
    before = target.head()
    target.mark_active(207, before)
    (target_repo / "a.txt").write_text("interrupted\n")
    (target_repo / "temporary.txt").write_text("partial\n")
    agent.startup_recover_workspaces()
    assert target.head() == before
    assert (target_repo / "a.txt").read_text() == "sampleapp\n"
    assert not (target_repo / "temporary.txt").exists()
    assert not target.active_marker.exists()
    assert run_git(control, "rev-parse", "HEAD") == control_head


def test_runtime_routes_external_workspace_write(tmp_path: Path) -> None:
    root = tmp_path / "Projects"
    control = init_workspace(root, "local-bridge", "control")
    target_repo = init_workspace(root, "sampleapp", "dev")
    install_runtime_registry(control, target_repo)
    control_head = run_git(control, "rev-parse", "HEAD")
    agent = Agent(control, "owner/control", "control", 5)
    before = run_git(target_repo, "rev-parse", "HEAD")
    claim = agent.execute(
        {
            "version": 3,
            "op": "claim",
            "workspace": "sampleapp",
            "worker": "writer.route",
            "objective": "route one external write",
        },
        208,
    )
    result = agent.execute(
        {
            "version": 3,
            "op": "write",
            "workspace": "sampleapp",
            "base": before,
            "claim": claim["lease"]["claim"],
            "files": {"runtime-write.txt": "routed\n"},
            "verify": "none",
            "message": "routed external write",
        },
        208,
    )
    assert result["workspace"] == "sampleapp"
    assert result["github_repo"] == "owner/sampleapp"
    assert result["head"] == run_git(target_repo, "rev-parse", "HEAD")
    assert result["head"] != before
    assert result["reload"] is False
    assert (target_repo / "runtime-write.txt").read_text() == "routed\n"
    coordination = agent.execute(
        {"version": 3, "op": "coordination", "workspace": "sampleapp"}, 210
    )
    assert coordination["lease"]["head"] == result["head"]
    assert run_git(control, "rev-parse", "HEAD") == control_head


def test_runtime_rejects_write_without_claim(tmp_path: Path) -> None:
    root = tmp_path / "Projects"
    control = init_workspace(root, "local-bridge", "control")
    target_repo = init_workspace(root, "sampleapp", "dev")
    install_runtime_registry(control, target_repo)
    agent = Agent(control, "owner/control", "control", 5)
    before = run_git(target_repo, "rev-parse", "HEAD")
    with pytest.raises(AgentError, match="write claim is required"):
        agent.execute(
            {
                "version": 3,
                "op": "write",
                "workspace": "sampleapp",
                "base": before,
                "files": {"forbidden.txt": "no lease\n"},
                "verify": "none",
            },
            211,
        )
    assert run_git(target_repo, "rev-parse", "HEAD") == before
    assert not (target_repo / "forbidden.txt").exists()


def test_runtime_routes_coordination_through_control_state(tmp_path: Path) -> None:
    root = tmp_path / "Projects"
    control = init_workspace(root, "local-bridge", "control")
    target_repo = init_workspace(root, "sampleapp", "dev")
    install_runtime_registry(control, target_repo)
    agent = Agent(control, "owner/control", "control", 5)
    claim = agent.execute(
        {
            "version": 3,
            "op": "claim",
            "workspace": "sampleapp",
            "worker": "writer.one",
            "objective": "coordinate a bounded change",
        },
        301,
    )
    assert claim["workspace"] == "sampleapp"
    assert claim["lease"]["head"] == run_git(target_repo, "rev-parse", "HEAD")
    assert (control / ".git" / "lbfast-coordination.json").is_file()
    assert not (target_repo / ".git" / "lbfast-coordination.json").exists()
    with pytest.raises(AgentError, match="already leased"):
        agent.execute(
            {
                "version": 3,
                "op": "claim",
                "workspace": "sampleapp",
                "worker": "writer.two",
                "objective": "conflicting work",
            },
            302,
        )
    proposal = agent.execute(
        {
            "version": 3,
            "op": "proposal",
            "workspace": "sampleapp",
            "worker": "reviewer.one",
            "objective": "Add a regression test",
            "evidence": ["tests/example.py"],
            "priority": "high",
        },
        303,
    )
    assert proposal["proposal"]["priority"] == "high"
    coordination = agent.execute(
        {"version": 3, "op": "coordination", "workspace": "sampleapp"}, 304
    )
    assert coordination["lease"]["claim"] == claim["lease"]["claim"]
    assert coordination["proposals"][0]["proposal"] == proposal["proposal"]["proposal"]
    released = agent.execute(
        {
            "version": 3,
            "op": "release",
            "workspace": "sampleapp",
            "claim": claim["lease"]["claim"],
        },
        305,
    )
    assert released["lease"]["state"] == "released"
    status = agent.execute({"version": 3, "op": "status", "workspace": "sampleapp"}, 306)
    assert status["working_tree"] == ""
    assert run_git(control, "status", "--porcelain") == ""
    assert run_git(target_repo, "status", "--porcelain") == ""


def test_runtime_routes_fixed_inspect_recipe_without_mutation(tmp_path: Path) -> None:
    root = tmp_path / "Projects"
    control = init_workspace(root, "local-bridge", "control")
    target_repo = init_workspace(root, "sampleapp", "dev")
    install_runtime_registry(control, target_repo)
    agent = Agent(control, "owner/control", "control", 5)
    result = agent.execute(
        {
            "version": 3,
            "op": "recipe",
            "workspace": "sampleapp",
            "recipe": "inspect-status",
        },
        307,
    )
    assert result["operation"] == "recipe"
    assert result["recipe"] == "inspect-status"
    assert result["workspace"] == "sampleapp"
    assert result["head"] == run_git(target_repo, "rev-parse", "HEAD")
    assert run_git(control, "status", "--porcelain") == ""
    assert run_git(target_repo, "status", "--porcelain") == ""


def test_runtime_rejects_recipe_not_enabled_for_workspace(tmp_path: Path) -> None:
    root = tmp_path / "Projects"
    control = init_workspace(root, "local-bridge", "control")
    target_repo = init_workspace(root, "sampleapp", "dev")
    install_runtime_registry(control, target_repo)
    agent = Agent(control, "owner/control", "control", 5)
    with pytest.raises(AgentError, match="not enabled"):
        agent.execute(
            {
                "version": 3,
                "op": "recipe",
                "workspace": "sampleapp",
                "recipe": "full-verify",
            },
            308,
        )
    assert run_git(target_repo, "status", "--porcelain") == ""


def test_runtime_rejects_registry_control_identity_mismatch(tmp_path: Path) -> None:
    root = tmp_path / "Projects"
    control = init_workspace(root, "local-bridge", "control")
    document = registry_document(root)
    document["workspaces"]["local-bridge"]["path"] = str(control)
    document["workspaces"]["local-bridge"]["branch"] = "control"
    (control / "config").mkdir()
    (control / "config/workspaces.json").write_text(json.dumps(document))
    agent = Agent(control, "owner/control", "control", 5)
    with pytest.raises(AgentError, match="must match the daemon control checkout"):
        agent.selected_workspace({})


def test_load_workspace_registry_rejects_invalid_json(tmp_path: Path) -> None:
    path = tmp_path / "workspaces.json"
    path.write_text("{broken")
    with pytest.raises(AgentError, match="cannot load workspace registry"):
        load_workspace_registry(path, project_root=tmp_path / "Projects")
