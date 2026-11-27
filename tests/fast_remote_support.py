"""Explicit offline GitHub-transport shim for real-Git LBFAST tests."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import scripts.lbfast_recovery as recovery_module
import scripts.lbfast_repo as repo_module
import scripts.lbfast_write as write_module
from scripts.lbfast_base import git as base_git

_REMOTES: dict[Path, Path] = {}
_INSTALLED = False


def _transport_git(repo: Path, *args: str, **kwargs: Any):
    routed = list(args)
    remote = _REMOTES.get(Path(repo).resolve())
    if remote is not None and routed and routed[0] in {"fetch", "push"}:
        routed = ["fixture" if value == "origin" else value for value in routed]
    return base_git(repo, *routed, **kwargs)


def configure_remote(repo: Path, remote: Path, github_repo: str, branch: str) -> None:
    """Expose a strict GitHub origin while routing only test fetch/push to a bare repo."""
    global _INSTALLED
    repo = repo.resolve()
    remote = remote.resolve()
    subprocess.run(
        ["git", "remote", "add", "fixture", str(remote)],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "remote.fixture.fetch", "+refs/heads/*:refs/remotes/origin/*"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "remote", "set-url", "origin", f"https://github.com/{github_repo}.git"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", f"branch.{branch}.remote", "fixture"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", f"branch.{branch}.merge", f"refs/heads/{branch}"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    _REMOTES[repo] = remote
    if not _INSTALLED:
        repo_module.git = _transport_git
        recovery_module.git = _transport_git
        write_module.git = _transport_git
        _INSTALLED = True
