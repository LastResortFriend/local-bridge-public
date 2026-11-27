import json
import subprocess
from pathlib import Path

import pytest

from scripts import lbfast_repo
from scripts.lbfast_base import AgentError
from scripts.lbfast_runtime import Agent
from tests.fast_remote_support import configure_remote


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, text=True, capture_output=True, check=True
    ).stdout.strip()


@pytest.fixture
def agent(tmp_path: Path) -> Agent:
    remote, repo = tmp_path / "remote.git", tmp_path / "repo"
    git(tmp_path, "init", "--bare", str(remote))
    git(tmp_path, "clone", str(remote), str(repo))
    git(repo, "switch", "-c", "test")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.invalid")
    (repo / "a.txt").write_text("base\n")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-m", "base")
    git(repo, "push", "-u", "origin", "test")
    configure_remote(repo, remote, "owner/repo", "test")
    return Agent(repo, "owner/repo", "test", 5)


def dirty_files(agent: Agent) -> None:
    (agent.repo / "a.txt").write_text("manual tracked change\n")
    (agent.repo / "notes.txt").write_text("manual untracked work\n")


def assert_dirty_preserved(agent: Agent) -> None:
    assert (agent.repo / "a.txt").read_text() == "manual tracked change\n"
    assert (agent.repo / "notes.txt").read_text() == "manual untracked work\n"
    assert agent.active_marker.exists() or agent.active_marker.is_symlink()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("version", True),
        ("version", 2),
        ("issue", True),
        ("issue", 0),
        ("issue", "41"),
        ("workspace", "other"),
        ("github_repo", "other/repo"),
        ("branch", "other"),
        ("before", None),
        ("before", "HEAD"),
        ("before", "0" * 40),
    ],
)
def test_invalid_marker_preserves_unrelated_work(agent: Agent, field: str, value: object) -> None:
    agent.mark_active(41, agent.head())
    document = json.loads(agent.active_marker.read_text())
    document[field] = value
    agent.active_marker.write_text(json.dumps(document))
    dirty_files(agent)
    with pytest.raises(AgentError):
        agent.startup_recover()
    assert_dirty_preserved(agent)


@pytest.mark.parametrize("raw", ["{", "[]", "{}", "x" * 4097])
def test_malformed_marker_preserves_unrelated_work(agent: Agent, raw: str) -> None:
    agent.active_marker.write_text(raw)
    dirty_files(agent)
    with pytest.raises(AgentError):
        agent.startup_recover()
    assert_dirty_preserved(agent)


@pytest.mark.parametrize("dangling", [False, True])
def test_symlink_marker_preserves_target_and_checkout(agent: Agent, dangling: bool) -> None:
    outside = agent.repo.parent / "outside.json"
    if not dangling:
        outside.write_text("outside marker\n")
    agent.active_marker.symlink_to(outside)
    dirty_files(agent)
    with pytest.raises(AgentError):
        agent.startup_recover()
    with pytest.raises(AgentError, match="already exists"):
        agent.mark_active(42, agent.head())
    assert_dirty_preserved(agent)
    assert agent.active_marker.is_symlink()
    assert outside.exists() is not dangling
    if not dangling:
        assert outside.read_text() == "outside marker\n"


def test_valid_partial_write_is_cleaned(agent: Agent) -> None:
    before = agent.head()
    agent.mark_active(41, before)
    dirty_files(agent)
    agent.startup_recover()
    assert agent.head() == before
    assert (agent.repo / "a.txt").read_text() == "base\n"
    assert not (agent.repo / "notes.txt").exists()
    assert not agent.active_marker.exists()


@pytest.mark.parametrize("pushed", [False, True])
def test_committed_write_survives_startup_for_issue_recovery(agent: Agent, pushed: bool) -> None:
    agent.mark_active(41, agent.head())
    (agent.repo / "a.txt").write_text("committed write\n")
    git(agent.repo, "add", "a.txt")
    git(agent.repo, "commit", "-m", "change", "-m", "LBFAST-Issue: 41")
    commit = agent.head()
    if pushed:
        git(agent.repo, "push")
    agent.startup_recover()
    assert agent.head() == commit
    assert not agent.active_marker.exists()
    recovered = agent.recover_write(41)
    assert recovered is not None
    assert recovered["head"] == commit
    assert agent.remote_head() == commit
    assert recovered.get("recovered_push", False) is not pushed


@pytest.mark.parametrize("message", ["manual commit", "LBFAST-Issue: 410"])
def test_marker_does_not_authorize_cleanup_of_unrelated_commit(agent: Agent, message: str) -> None:
    agent.mark_active(41, agent.head())
    (agent.repo / "a.txt").write_text("manual commit\n")
    git(agent.repo, "add", "a.txt")
    git(agent.repo, "commit", "-m", message)
    unrelated = agent.head()
    dirty_files(agent)
    with pytest.raises(AgentError, match="does not match"):
        agent.startup_recover()
    assert agent.head() == unrelated
    assert_dirty_preserved(agent)


def test_manual_dirty_work_after_issue_commit_is_preserved(agent: Agent) -> None:
    agent.mark_active(41, agent.head())
    (agent.repo / "a.txt").write_text("committed write\n")
    git(agent.repo, "add", "a.txt")
    git(agent.repo, "commit", "-m", "LBFAST-Issue: 41")
    dirty_files(agent)
    with pytest.raises(AgentError, match="does not match"):
        agent.startup_recover()
    assert_dirty_preserved(agent)


def test_diverged_remote_preserves_partial_write(agent: Agent, tmp_path: Path) -> None:
    agent.mark_active(41, agent.head())
    dirty_files(agent)
    other = tmp_path / "other"
    git(tmp_path, "clone", str(tmp_path / "remote.git"), str(other))
    git(other, "switch", "--orphan", "replacement")
    git(other, "config", "user.name", "Test")
    git(other, "config", "user.email", "test@example.invalid")
    (other / "different.txt").write_text("unrelated history\n")
    git(other, "add", "different.txt")
    git(other, "commit", "-m", "unrelated root")
    git(other, "push", "--force", "origin", "HEAD:refs/heads/test")
    with pytest.raises(AgentError, match="does not match"):
        agent.startup_recover()
    assert_dirty_preserved(agent)


def test_nested_workspace_is_rejected_before_parent_mutation(agent: Agent) -> None:
    nested = agent.repo / "nested"
    nested.mkdir()
    child = Agent(nested, "owner/child", "test", 5)
    dirty_files(agent)
    with pytest.raises(AgentError, match="exact Git top-level"):
        child.startup_recover()
    with pytest.raises(AgentError, match="exact Git top-level"):
        child.sync()
    assert (agent.repo / "a.txt").read_text() == "manual tracked change\n"
    assert (agent.repo / "notes.txt").read_text() == "manual untracked work\n"
    assert not child.active_marker.exists()


@pytest.mark.parametrize(
    "message", ["LBFAST-Issue: 410", "prefix LBFAST-Issue: 41", "LBFAST-Issue: 41 suffix"]
)
def test_recovery_matches_an_exact_issue_line(agent: Agent, message: str) -> None:
    git(agent.repo, "commit", "--allow-empty", "-m", "change", "-m", "LBFAST-Issue: 41")
    matching = agent.head()
    git(agent.repo, "commit", "--allow-empty", "-m", message)
    recovered = agent.find_issue_commit(41)
    assert recovered is not None
    assert recovered["head"] == matching


def test_failed_marker_publication_leaves_checkout_untouched(
    agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_replace(_source: str, _target: Path) -> None:
        raise OSError("simulated marker publication failure")

    monkeypatch.setattr(lbfast_repo.os, "replace", fail_replace)
    with pytest.raises(OSError, match="publication failure"):
        agent.mark_active(41, agent.head())
    assert not agent.active_marker.exists()
    assert list(agent.active_marker.parent.glob("lbfast-active-*")) == []
    assert (agent.repo / "a.txt").read_text() == "base\n"


@pytest.mark.parametrize("failed_step", ["fetch", "reset", "clean"])
def test_failed_rollback_preserves_recovery_marker(
    agent: Agent, monkeypatch: pytest.MonkeyPatch, failed_step: str
) -> None:
    agent.mark_active(41, agent.head())
    dirty_files(agent)
    original_git = lbfast_repo.git

    def fail_step(repo: Path, *args: str, **kwargs: object) -> subprocess.CompletedProcess[str]:
        if args[0] == failed_step:
            raise AgentError(f"simulated {failed_step} failure")
        return original_git(repo, *args, **kwargs)

    monkeypatch.setattr(lbfast_repo, "git", fail_step)
    with pytest.raises(AgentError, match=f"{failed_step} failure"):
        agent.rollback()
    assert agent.active_marker.exists()
    assert (agent.repo / "notes.txt").read_text() == "manual untracked work\n"


def test_rollback_without_marker_preserves_manual_work(agent: Agent) -> None:
    dirty_files(agent)
    with pytest.raises(AgentError, match="requires an active write marker"):
        agent.rollback()
    assert (agent.repo / "a.txt").read_text() == "manual tracked change\n"
    assert (agent.repo / "notes.txt").read_text() == "manual untracked work\n"
