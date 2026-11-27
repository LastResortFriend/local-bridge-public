"""Strict runtime GitHub routing and effect-boundary regressions."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

import scripts.lbfast_write as write_module
from scripts.lbfast_base import AgentError
from scripts.lbfast_repo import REMOTE_ATTESTATION_ERROR, _remote_identity
from scripts.lbfast_runtime import Agent
from scripts.lbfast_write import WriteRecoveryError
from tests.fast_remote_support import configure_remote


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def initialized(tmp_path: Path) -> tuple[Agent, Path]:
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    repo = tmp_path / "repo"
    subprocess.run(["git", "clone", str(remote), str(repo)], check=True, capture_output=True)
    git(repo, "switch", "-c", "test")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.invalid")
    (repo / "a.txt").write_text("base\n")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-m", "base")
    git(repo, "push", "-u", "origin", "test")
    configure_remote(repo, remote, "Owner/Repo", "test")
    return Agent(repo, "owner/repo", "test", 5), remote


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/Owner/Repo",
        "https://github.com/Owner/Repo.git",
        "git@github.com:Owner/Repo",
        "git@github.com:Owner/Repo.git",
        "ssh://git@github.com/Owner/Repo",
        "ssh://git@github.com/Owner/Repo.git",
    ],
)
def test_strict_remote_identity_accepts_documented_forms(url: str) -> None:
    assert _remote_identity(url)[0] == "owner/repo"


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/Owner/Repo",
        "ftp://github.com/Owner/Repo",
        "https://git@github.com/Owner/Repo",
        "https://github.com:443/Owner/Repo",
        "https://example.com/Owner/Repo",
        "https://github.com/Owner/Repo/",
        "https://github.com/Owner/Repo?x=1",
        "https://github.com/Owner/Repo#x",
        "https://github.com/Owner/%52epo",
        "git@example.com:Owner/Repo",
        "ssh://root@github.com/Owner/Repo",
        "ssh://git@github.com:22/Owner/Repo",
        "file:///tmp/repo.git",
    ],
)
def test_strict_remote_identity_rejects_other_forms(url: str) -> None:
    with pytest.raises(AgentError, match=REMOTE_ATTESTATION_ERROR):
        _remote_identity(url)


@pytest.mark.parametrize(
    ("kind", "value"),
    [
        ("config", "core.sshCommand"),
        ("config", "remote.origin.uploadpack"),
        ("config", "remote.origin.receivepack"),
        ("environment", "GIT_SSH"),
        ("environment", "GIT_SSH_COMMAND"),
    ],
)
def test_ssh_transport_overrides_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, value: str
) -> None:
    agent, _remote = initialized(tmp_path)
    git(agent.repo, "remote", "set-url", "origin", "git@github.com:Owner/Repo.git")
    monkeypatch.delenv("GIT_SSH", raising=False)
    monkeypatch.delenv("GIT_SSH_COMMAND", raising=False)
    if kind == "config":
        git(agent.repo, "config", value, "/tmp/untrusted-command")
    else:
        monkeypatch.setenv(value, "/tmp/untrusted-command")
    with pytest.raises(AgentError, match=REMOTE_ATTESTATION_ERROR):
        agent.attest_remote()


def test_url_rewrite_and_multiple_or_mismatched_urls_are_refused(tmp_path: Path) -> None:
    agent, _remote = initialized(tmp_path)
    git(agent.repo, "config", "url.https://github.com/Owner/.insteadOf", "owner:")
    with pytest.raises(AgentError, match=REMOTE_ATTESTATION_ERROR):
        agent.attest_remote()
    git(agent.repo, "config", "--unset-all", "url.https://github.com/Owner/.insteadOf")
    git(agent.repo, "remote", "set-url", "--add", "origin", "https://github.com/Other/Repo")
    with pytest.raises(AgentError, match=REMOTE_ATTESTATION_ERROR):
        agent.attest_remote()
    git(agent.repo, "remote", "set-url", "--delete", "origin", "https://github.com/Other/Repo")
    git(
        agent.repo,
        "remote",
        "set-url",
        "--add",
        "--push",
        "origin",
        "https://github.com/Other/Repo",
    )
    with pytest.raises(AgentError, match=REMOTE_ATTESTATION_ERROR):
        agent.attest_remote()


def test_status_refuses_ssh_command_before_command_or_repository_effect(
    tmp_path: Path,
) -> None:
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    git(repo, "switch", "-c", "test")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.invalid")
    (repo / "a.txt").write_text("base\n")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-m", "base")
    git(repo, "remote", "add", "origin", "git@github.com:Owner/Repo.git")
    marker = tmp_path / "transport-ran"
    command = tmp_path / "ssh-command"
    command.write_text(f"#!/bin/sh\nprintf ran > {marker}\nexit 1\n")
    command.chmod(0o700)
    git(repo, "config", "core.sshCommand", str(command))
    agent = Agent(repo, "owner/repo", "test", 5)
    tracked = repo / "a.txt"
    metadata = tracked.stat()
    os.utime(
        tracked,
        ns=(metadata.st_atime_ns, metadata.st_mtime_ns + 2_000_000_000),
    )
    index_before = (repo / ".git/index").read_bytes()
    refs_before = git(repo, "show-ref")
    with pytest.raises(AgentError, match=REMOTE_ATTESTATION_ERROR):
        agent.status()
    assert not marker.exists()
    assert (repo / ".git/index").read_bytes() == index_before
    assert tracked.read_bytes() == b"base\n"
    assert git(repo, "show-ref") == refs_before
    assert not agent.active_marker.exists()


def test_fetch_uses_fixed_registered_branch_refmap(tmp_path: Path) -> None:
    agent, remote = initialized(tmp_path)
    before = agent.head()
    git(agent.repo, "push", "fixture", "HEAD:refs/heads/other")
    git(agent.repo, "update-ref", "refs/remotes/origin/other", before)
    git(
        agent.repo,
        "config",
        "--replace-all",
        "remote.origin.fetch",
        "+refs/heads/other:refs/remotes/origin/test",
    )
    agent.fetch()
    assert agent.remote_head() == before
    assert git(agent.repo, "rev-parse", "refs/remotes/origin/other") == before
    assert git(remote, "rev-parse", "refs/heads/test") == before


def test_verifier_remote_drift_preserves_uncommitted_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, _remote = initialized(tmp_path)
    before = agent.head()

    def verify(_request):
        git(agent.repo, "remote", "set-url", "origin", "ftp://github.com/Owner/Repo")
        return {"mode": "none", "ok": True}

    monkeypatch.setattr(agent, "verify", verify)
    with pytest.raises(WriteRecoveryError) as raised:
        agent.write(
            {"base": before, "files": {"a.txt": "changed\n"}, "verify": "none"},
            77,
        )
    assert raised.value.payload["recovery_pending"] is True
    assert raised.value.payload["stage"] == "rollback"
    assert agent.head() == before
    assert (agent.repo / "a.txt").read_text() == "changed\n"
    assert agent.active_marker.exists()


def test_postcommit_remote_drift_preserves_and_recovers_original_issue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, remote = initialized(tmp_path)
    before = agent.head()
    original_git = write_module.git

    def drift_after_commit(repo: Path, *args: str, **kwargs):
        result = original_git(repo, *args, **kwargs)
        if "commit" in args:
            git(repo, "remote", "set-url", "origin", "ftp://github.com/Owner/Repo")
        return result

    monkeypatch.setattr(write_module, "git", drift_after_commit)
    with pytest.raises(WriteRecoveryError) as raised:
        agent.write(
            {"base": before, "files": {"a.txt": "changed\n"}, "verify": "none"},
            78,
        )
    committed = agent.head()
    assert raised.value.payload["recovery_pending"] is True
    assert raised.value.payload["stage"] == "write_recovery"
    assert committed != before
    assert git(remote, "rev-parse", "refs/heads/test") == before
    assert agent.active_marker.exists()

    git(agent.repo, "remote", "set-url", "origin", "https://github.com/Owner/Repo.git")
    monkeypatch.setattr(write_module, "git", original_git)
    recovered = agent.recover_write(78)
    assert recovered is not None
    assert recovered["head"] == committed
    assert recovered["recovered_push"] is True
    assert git(remote, "rev-parse", "refs/heads/test") == committed
