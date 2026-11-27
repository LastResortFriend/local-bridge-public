"""Issue-bound write recovery mixin for LBFAST."""

from __future__ import annotations

from typing import Any

from scripts.lbfast_base import RUNTIME_PATHS, AgentError, git, issue_trailer


class RecoveryMixin:
    def find_issue_commit(self, number: int) -> dict[str, Any] | None:
        p = git(
            self.repo,
            "log",
            "--max-count=1",
            "--extended-regexp",
            f"--grep=^{issue_trailer(number)}$",
            "--format=%H",
            check=False,
        )
        commit = p.stdout.strip()
        if p.returncode:
            raise AgentError("cannot inspect Git history for the original Issue commit")
        if not commit:
            return None
        parent = git(self.repo, "rev-parse", f"{commit}^").stdout.strip()
        tree = git(self.repo, "rev-parse", f"{commit}^{{tree}}").stdout.strip()
        changed = [
            x
            for x in git(
                self.repo, "diff-tree", "--no-commit-id", "--name-only", "-r", commit
            ).stdout.splitlines()
            if x
        ]
        return {
            "operation": "write",
            "branch": self.branch,
            "parent": parent,
            "head": commit,
            "tree": tree,
            "changed_paths": changed,
            "recovered": True,
        }

    def recover_write(self, number: int) -> dict[str, Any] | None:
        self.require_branch()
        # Absence after unlink is not evidence that deletion was durable. This
        # also retries a failed clear before an established commit becomes final.
        self._sync_active_marker_directory()
        self.fetch()
        marker = self.read_active()
        if marker is not None:
            if marker["issue"] != number:
                raise AgentError("active write marker belongs to another Issue")
            self.validate_active_state(marker)
        recovered = self.find_issue_commit(number)
        if recovered is None:
            if marker is not None:
                if self.head() != marker["before"]:
                    raise AgentError("changed HEAD has no identified Issue commit; state preserved")
                # Match startup recovery: an uncommitted owned attempt can be
                # cleaned and retried only through the normal claim/base gates.
                # Retry rollback even if an earlier attempt cleaned then failed.
                self.rollback()
                self.clear_active()
            self.require_clean()
            return None
        self.require_clean()
        commit, parent, remote = (
            str(recovered["head"]),
            str(recovered["parent"]),
            self.remote_head(),
        )
        if self.is_ancestor(commit, remote):
            local = self.head()
            if local != remote:
                if self.is_ancestor(local, remote):
                    git(self.repo, "merge", "--ff-only", f"origin/{self.branch}")
                elif local != commit:
                    raise AgentError("local checkout cannot be reconciled with recovered write")
            return recovered
        if self.head() == commit and parent == remote:
            self.attest_remote()
            git(self.repo, "push", "origin", f"HEAD:refs/heads/{self.branch}", timeout=180)
            self.fetch()
            if not self.is_ancestor(commit, self.remote_head()):
                raise AgentError("recovered write push was not visible on origin")
            recovered["recovered_push"] = True
            return recovered
        raise AgentError("issue commit exists locally but is not safely recoverable against origin")

    def recovered_reload(self, recovered: dict[str, Any] | None) -> bool:
        changed = recovered.get("changed_paths", []) if recovered else []
        return self.allow_runtime_reload and any(path in RUNTIME_PATHS for path in changed)
