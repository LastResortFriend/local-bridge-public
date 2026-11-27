"""Bounded mutation mixin for LBFAST whole-file and exact-text writes."""

from __future__ import annotations

import re
from typing import Any

from scripts.lbfast_base import (
    MAX_BYTES,
    MAX_EDITS,
    MAX_FILES,
    RUNTIME_PATHS,
    AgentError,
    git,
    issue_trailer,
    redact_diagnostic,
    run,
    valid_path,
)
from scripts.lbfast_edits import EditError, apply_exact_edits


class WriteRecoveryError(AgentError):
    """Keep an established failure and its diagnostics pending safe recovery."""

    def __init__(self, original: Exception, cleanup: Exception, stage: str) -> None:
        payload = getattr(original, "payload", {})
        self.payload = dict(payload) if isinstance(payload, dict) else {}
        self.payload.update(
            recovery_pending=True,
            stage=stage,
            cleanup_error=redact_diagnostic(str(cleanup))[-4000:],
        )
        super().__init__(
            f"write failed: {redact_diagnostic(str(original))[-12000:]}; "
            f"{stage} incomplete, state preserved: {self.payload['cleanup_error']}"
        )


class WriteMixin:
    def write(self, request: dict[str, Any], number: int) -> dict[str, Any]:
        self.sync()
        before = self.head()
        expected = request.get("base")
        if not isinstance(expected, str) or re.fullmatch(r"[0-9a-f]{40}", expected) is None:
            raise AgentError("base must be an exact 40-character commit SHA")
        if expected != before:
            raise AgentError(f"base mismatch: requested {expected}, current {before}")
        files = request.get("files", {})
        edits = request.get("edits", {})
        deletes = request.get("delete", [])
        formats = request.get("format", [])
        if (
            not isinstance(files, dict)
            or not isinstance(edits, dict)
            or not isinstance(deletes, list)
            or not isinstance(formats, list)
        ):
            raise AgentError("files and edits must be objects; delete and format must be lists")
        raw_paths = [*files, *edits, *deletes]
        paths = [valid_path(path) for path in raw_paths]
        format_paths = [valid_path(path) for path in formats]
        if len(set(paths) | set(format_paths)) > MAX_FILES:
            raise AgentError("too many file changes")
        if len(set(paths)) != len(paths):
            raise AgentError("a path may appear only once across files, edits, and delete")
        if len(set(format_paths)) != len(format_paths):
            raise AgentError("format paths must be unique")
        if set(format_paths) & {valid_path(path) for path in deletes}:
            raise AgentError("a deleted path cannot also be formatted")

        try:
            self.mark_active(number, before)
        except Exception as exc:
            try:
                marker = self.read_active()
            except Exception as inspection_exc:  # noqa: BLE001
                raise WriteRecoveryError(exc, inspection_exc, "marker_publication") from exc
            if marker is None:
                raise
            raise WriteRecoveryError(
                exc,
                AgentError("active write marker requires its original Issue recovery"),
                "marker_publication",
            ) from exc
        committed = False
        commit_started = False
        after = None
        try:
            self.attest_remote()
            total = 0
            for raw, content in files.items():
                target, path = self.target_for_write(raw), valid_path(raw)
                if not isinstance(content, str):
                    raise AgentError(f"file content must be text: {path}")
                total += len(content.encode())
                if total > MAX_BYTES:
                    raise AgentError("write payload too large")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content)

            edit_count = 0
            for raw, raw_edits in edits.items():
                target, path = self.target_for_write(raw), valid_path(raw)
                if not target.is_file():
                    raise AgentError(f"edit target must be an existing file: {path}")
                if isinstance(raw_edits, list):
                    edit_count += len(raw_edits)
                    if edit_count > MAX_EDITS:
                        raise AgentError(f"too many edits; maximum is {MAX_EDITS}")
                try:
                    updated, payload_bytes = apply_exact_edits(
                        target.read_text(), raw_edits, max_edits=MAX_EDITS
                    )
                except EditError as exc:
                    raise AgentError(f"invalid edits for {path}: {exc}") from exc
                total += payload_bytes
                if total > MAX_BYTES:
                    raise AgentError("write payload too large")
                target.write_text(updated)

            for raw in deletes:
                target, path = self.target_for_delete(raw), valid_path(raw)
                if target.is_symlink() or target.is_file():
                    target.unlink()
                elif target.is_dir():
                    raise AgentError(f"directory deletion is not supported: {path}")

            if format_paths:
                if not self.test_python.is_file():
                    raise AgentError("project test Python is unavailable")
                for path in format_paths:
                    target = self.target_for_write(path)
                    if not target.is_file() or target.suffix != ".py":
                        raise AgentError(f"format target must be an existing Python file: {path}")
                formatted = run(
                    [str(self.test_python), "-m", "ruff", "format", *format_paths],
                    cwd=self.repo,
                    timeout=120,
                    check=False,
                )
                if formatted.returncode:
                    raise AgentError((formatted.stdout + formatted.stderr)[-12000:])

            if self.allow_runtime_reload and "config/workspaces.json" in paths:
                from scripts.lbfast_workspace_bindings import validate_configuration_update

                validate_configuration_update(self)
            verification = self.verify(request)
            self.attest_remote()
            git(self.repo, "add", "-A")
            changed = [
                x
                for x in git(self.repo, "diff", "--cached", "--name-only").stdout.splitlines()
                if x
            ]
            if not changed:
                raise AgentError("write produced no changes")
            if self.allow_runtime_reload and "config/workspaces.json" in changed:
                from scripts.lbfast_workspace_bindings import validate_configuration_update

                validate_configuration_update(self)
            message = request.get("message", "local bridge fast write")
            if not isinstance(message, str) or not message or len(message) > 200 or "\n" in message:
                raise AgentError("message must be one line up to 200 characters")
            self.attest_remote()
            commit_started = True
            git(
                self.repo,
                "-c",
                "user.name=Local Bridge Fast Agent",
                "-c",
                "user.email=local-bridge-fast@localhost",
                "commit",
                "-m",
                message,
                "-m",
                issue_trailer(number),
            )
            committed = True
            after = self.head()
            self.attest_remote()
            git(self.repo, "push", "origin", f"HEAD:refs/heads/{self.branch}", timeout=180)
            result = {
                "operation": "write",
                "branch": self.branch,
                "parent": before,
                "head": after,
                "tree": self.tree(),
                "changed_paths": changed,
                "verification": verification,
                "reload": self.allow_runtime_reload
                and any(path in RUNTIME_PATHS for path in changed),
            }
            self.clear_active()
            return result
        except Exception as exc:
            if commit_started and not committed:
                # Git may update HEAD before a post-commit hook or its captured
                # command result fails. Inspect the ref before choosing rollback;
                # changed refs still need the existing marker/Issue validation.
                try:
                    self.require_branch()
                    after = self.head()
                except Exception as inspection_exc:  # noqa: BLE001
                    pending = WriteRecoveryError(exc, inspection_exc, "commit_outcome")
                    pending.payload.update(
                        operation="write", parent=before, verification=verification
                    )
                    raise pending from exc
                committed = after != before
            if committed:
                # The server may have accepted a push whose reply was lost. Preserve
                # the Issue commit and reconcile publication before choosing an outcome.
                try:
                    recovered = self.recover_write(number)
                    if recovered is None:
                        raise AgentError("established Issue commit could not be recovered")
                    marker = self.read_active()
                    if marker is not None:
                        self.validate_active_state(marker)
                        self.clear_active()
                except Exception as recovery_exc:  # noqa: BLE001
                    pending = WriteRecoveryError(exc, recovery_exc, "write_recovery")
                    pending.payload.update(
                        operation="write", parent=before, verification=verification
                    )
                    if after is not None:
                        pending.payload["head"] = after
                    raise pending from exc
                recovered["verification"] = verification
                recovered["reload"] = self.recovered_reload(recovered)
                recovered["recovery_warning"] = redact_diagnostic(str(exc))[-4000:]
                return recovered
            try:
                self.rollback()
            except Exception as cleanup_exc:  # noqa: BLE001
                raise WriteRecoveryError(exc, cleanup_exc, "rollback") from exc
            try:
                self.clear_active()
            except Exception as cleanup_exc:  # noqa: BLE001
                raise WriteRecoveryError(exc, cleanup_exc, "marker_cleanup") from exc
            raise
