"""Repository-state mixin for the Local Bridge fast agent."""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
from pathlib import Path
from typing import Any

from scripts.lbfast_base import ACTIVE_MARKER, AgentError, git, issue_trailer, valid_path

REMOTE_ATTESTATION_ERROR = (
    "workspace origin must use the registered credential-free GitHub repository"
)
_REMOTE_COMPONENT = re.compile(r"^[A-Za-z0-9_.-]+$")


def _remote_identity(value: str) -> tuple[str, str]:
    """Return the strict GitHub repository identity and transport class."""
    patterns = (
        (r"https://github\.com/([^/]+)/([^/]+)", "https"),
        (r"git@github\.com:([^/]+)/([^/]+)", "ssh"),
        (r"ssh://git@github\.com/([^/]+)/([^/]+)", "ssh"),
    )
    for pattern, transport in patterns:
        match = re.fullmatch(pattern, value)
        if match is None:
            continue
        owner, name = match.groups()
        name = name.removesuffix(".git")
        if (
            not owner
            or not name
            or owner in {".", ".."}
            or name in {".", ".."}
            or _REMOTE_COMPONENT.fullmatch(owner) is None
            or _REMOTE_COMPONENT.fullmatch(name) is None
        ):
            break
        return f"{owner}/{name}".casefold(), transport
    raise AgentError(REMOTE_ATTESTATION_ERROR)


class RepoMixin:
    def __init__(self, repo: Path, github_repo: str, branch: str, poll: float) -> None:
        self.repo = repo.resolve()
        self.github_repo = github_repo
        self.branch = branch
        self.poll = poll
        self.test_python = self.repo / ".venv/bin/python"
        self.active_marker = self.repo / ".git" / ACTIVE_MARKER
        self.workspace_name = "local-bridge"
        self.allow_runtime_reload = True

    def head(self) -> str:
        return git(self.repo, "rev-parse", "HEAD").stdout.strip()

    def tree(self) -> str:
        return git(self.repo, "rev-parse", "HEAD^{tree}").stdout.strip()

    def remote_head(self) -> str:
        return git(self.repo, "rev-parse", f"refs/remotes/origin/{self.branch}").stdout.strip()

    def is_ancestor(self, older: str, newer: str) -> bool:
        return (
            git(self.repo, "merge-base", "--is-ancestor", older, newer, check=False).returncode == 0
        )

    def require_branch(self) -> None:
        self.require_repo_root()
        current = git(self.repo, "branch", "--show-current").stdout.strip()
        if current != self.branch:
            raise AgentError(f"source checkout must remain on {self.branch}; found {current}")

    def require_repo_root(self) -> None:
        top = git(self.repo, "rev-parse", "--show-toplevel").stdout.strip()
        if Path(top).resolve() != self.repo:
            raise AgentError("workspace path must be the exact Git top-level directory")

    def require_clean(self) -> None:
        dirty = git(self.repo, "--no-optional-locks", "status", "--porcelain").stdout
        if dirty:
            raise AgentError("source checkout is dirty:\n" + dirty[-12000:])

    def _config_present(self, *args: str) -> bool:
        result = git(self.repo, "config", *args, check=False)
        if result.returncode not in {0, 1}:
            raise AgentError(REMOTE_ATTESTATION_ERROR)
        return result.returncode == 0

    def _remote_urls(self, *, push: bool) -> list[str]:
        args = ["remote", "get-url"]
        if push:
            args.append("--push")
        args.extend(["--all", "origin"])
        result = git(self.repo, *args, check=False)
        if result.returncode:
            raise AgentError(REMOTE_ATTESTATION_ERROR)
        return result.stdout.splitlines()

    def attest_remote(self) -> None:
        """Refuse ambiguous or executable routing before a Git effect boundary."""
        if self._config_present("--get-regexp", r"^url\..*\.(insteadof|pushinsteadof)$"):
            raise AgentError(REMOTE_ATTESTATION_ERROR)
        fetch_urls = self._remote_urls(push=False)
        push_urls = self._remote_urls(push=True)
        if len(fetch_urls) != 1 or len(push_urls) != 1:
            raise AgentError(REMOTE_ATTESTATION_ERROR)
        fetch_identity, fetch_transport = _remote_identity(fetch_urls[0])
        push_identity, push_transport = _remote_identity(push_urls[0])
        expected = self.github_repo.casefold()
        if fetch_identity != expected or push_identity != expected:
            raise AgentError(REMOTE_ATTESTATION_ERROR)
        if self._config_present("--get-all", "remote.origin.uploadpack") or self._config_present(
            "--get-all", "remote.origin.receivepack"
        ):
            raise AgentError(REMOTE_ATTESTATION_ERROR)
        if "ssh" in {fetch_transport, push_transport} and (
            self._config_present("--get-all", "core.sshCommand")
            or bool(os.environ.get("GIT_SSH"))
            or bool(os.environ.get("GIT_SSH_COMMAND"))
        ):
            raise AgentError(REMOTE_ATTESTATION_ERROR)

    def fetch(self) -> None:
        self.attest_remote()
        git(
            self.repo,
            "fetch",
            "--no-tags",
            "--prune",
            "origin",
            f"+refs/heads/{self.branch}:refs/remotes/origin/{self.branch}",
        )

    def sync(self) -> None:
        self.require_branch()
        self.require_clean()
        self.fetch()
        local, remote = self.head(), self.remote_head()
        if local == remote:
            return
        if self.is_ancestor(local, remote):
            git(self.repo, "merge", "--ff-only", f"origin/{self.branch}")
            self.require_clean()
            return
        if self.is_ancestor(remote, local):
            raise AgentError("source checkout is ahead of origin; pending LBFAST write recovery")
        raise AgentError("source checkout has diverged from origin")

    def rollback(self) -> None:
        self.require_branch()
        marker = self.read_active()
        if marker is None:
            raise AgentError("rollback requires an active write marker")
        self.fetch()
        self.validate_active_state(marker)
        git(self.repo, "reset", "--hard", f"origin/{self.branch}")
        git(self.repo, "clean", "-fd")
        self.require_clean()

    def mark_active(self, number: int, before: str) -> None:
        self.require_branch()
        self.attest_remote()
        issue_trailer(number)
        if self.active_marker.exists() or self.active_marker.is_symlink():
            raise AgentError("active write marker already exists; recovery is required")
        marker = {
            "version": 1,
            "issue": number,
            "workspace": self.workspace_name,
            "github_repo": self.github_repo,
            "branch": self.branch,
            "before": before,
        }
        fd, temporary = tempfile.mkstemp(prefix="lbfast-active-", dir=self.active_marker.parent)
        try:
            with os.fdopen(fd, "w") as stream:
                stream.write(json.dumps(marker, sort_keys=True, separators=(",", ":")) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.active_marker)
            self._sync_active_marker_directory()
        finally:
            Path(temporary).unlink(missing_ok=True)

    def _sync_active_marker_directory(self) -> None:
        try:
            directory = os.open(
                self.active_marker.parent,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            )
        except OSError as exc:
            raise AgentError("cannot open active write marker Git directory") from exc
        try:
            os.fsync(directory)
        except OSError as exc:
            raise AgentError("cannot fsync active write marker Git directory") from exc
        finally:
            os.close(directory)

    def read_active(self) -> dict[str, Any] | None:
        try:
            fd = os.open(self.active_marker, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            if self.active_marker.is_symlink():
                raise AgentError("active write marker must not be a symlink") from None
            return None
        except OSError as exc:
            raise AgentError(f"cannot read active write marker: {exc}") from exc
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise AgentError("active write marker must be a regular file")
            with os.fdopen(fd, "r", closefd=False) as stream:
                raw = stream.read(4097)
            if len(raw) > 4096:
                raise AgentError("active write marker is too large")
            marker = json.loads(raw)
        except (OSError, ValueError) as exc:
            raise AgentError(f"invalid active write marker: {exc}") from exc
        finally:
            os.close(fd)
        fields = {"version", "issue", "workspace", "github_repo", "branch", "before"}
        if (
            not isinstance(marker, dict)
            or set(marker) != fields
            or type(marker["version"]) is not int
            or marker["version"] != 1
            or marker["workspace"] != self.workspace_name
            or marker["github_repo"] != self.github_repo
            or marker["branch"] != self.branch
            or type(marker["issue"]) is not int
            or marker["issue"] <= 0
            or not isinstance(marker["before"], str)
            or re.fullmatch(r"[0-9a-f]{40}", marker["before"]) is None
        ):
            raise AgentError("active write marker has invalid shape or workspace identity")
        return marker

    def clear_active(self) -> None:
        try:
            self.active_marker.unlink()
        except FileNotFoundError:
            return
        self._sync_active_marker_directory()

    def startup_recover(self) -> None:
        self.require_branch()
        # A prior unlink may have become visible before its directory fsync failed.
        # Settle that boundary even after a restart lost the in-memory blocker.
        self._sync_active_marker_directory()
        marker = self.read_active()
        self.fetch()
        if marker is None:
            return
        dirty = self.validate_active_state(marker)
        if dirty:
            self.rollback()
        self.clear_active()

    def validate_active_state(self, marker: dict[str, Any]) -> bool:
        before, local, remote = marker["before"], self.head(), self.remote_head()
        dirty = bool(git(self.repo, "status", "--porcelain").stdout)
        if local == before and self.is_ancestor(before, remote):
            return dirty
        parents = git(self.repo, "rev-list", "--parents", "-n", "1", "HEAD").stdout.split()
        message = git(self.repo, "show", "-s", "--format=%B", "HEAD").stdout.splitlines()
        if (
            dirty
            or parents != [local, before]
            or issue_trailer(marker["issue"]) not in message
            or not (remote == before or self.is_ancestor(local, remote))
        ):
            raise AgentError("active write marker does not match recoverable checkout state")
        return False

    def target_for_write(self, raw: Any) -> Path:
        path = valid_path(raw)
        target = self.repo / path
        if not target.parent.resolve(strict=False).is_relative_to(self.repo):
            raise AgentError(f"path escapes repository through symlink: {path}")
        if target.is_symlink():
            raise AgentError(f"refusing to write through symlink: {path}")
        return target

    def target_for_delete(self, raw: Any) -> Path:
        path = valid_path(raw)
        target = self.repo / path
        if not target.parent.resolve(strict=False).is_relative_to(self.repo):
            raise AgentError(f"path escapes repository through symlink: {path}")
        return target
