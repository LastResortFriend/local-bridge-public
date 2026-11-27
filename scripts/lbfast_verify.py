"""Verification and read-only operation mixin for LBFAST."""

from __future__ import annotations

import subprocess
import time
from typing import Any

from scripts.lbfast_base import AgentError, git, valid_path
from scripts.lbfast_execution import VerificationError, output_tail, run_diagnostic

FULL_VERIFY_TIMEOUT = 120 + 120 + 900
TEST_TIMEOUT = 900


class VerifyMixin:
    def verify(self, request: dict[str, Any]) -> dict[str, Any]:
        mode = request.get("verify", "tests")
        if mode not in {"none", "tests", "full"}:
            raise AgentError("verify must be none, tests, or full")
        profile = getattr(self, "verification_profile", "local-bridge")
        if profile not in {"local-bridge", "python-project"}:
            raise AgentError("workspace verification profile is invalid")
        scope = "scripts-and-tests" if profile == "local-bridge" else "project-root"
        if mode == "none":
            return {"mode": mode, "ok": True}
        result: dict[str, Any] = {
            "mode": mode,
            "ok": False,
            "verification_profile": profile,
            "scope": scope,
            "output": "",
            "steps": [],
            "output_truncated": False,
        }
        try:
            if not self.test_python.is_file():
                raise AgentError("project test Python is unavailable")
            targets = request.get("tests", [])
            if not isinstance(targets, list) or len(targets) > 50:
                raise AgentError("tests must be a list of at most 50 repository paths")
            targets = [valid_path(x) for x in targets]
            lint_targets = ["scripts", "tests"] if profile == "local-bridge" else ["."]
            checked_paths = [*(targets or ["tests"]), *(lint_targets if mode == "full" else [])]
            for path in checked_paths:
                if not (self.repo / path).resolve().is_relative_to(self.repo.resolve()):
                    raise AgentError(f"verification path escapes repository: {path}")
        except AgentError as exc:
            raise VerificationError(str(exc), {"verification": result}) from exc
        except (OSError, RuntimeError) as exc:
            raise VerificationError(
                "verification path could not be resolved", {"verification": result}
            ) from exc
        python = str(self.test_python)
        commands: list[tuple[str, list[str], float]] = []
        if mode == "full":
            commands.extend(
                [
                    (
                        "ruff-format",
                        [python, "-m", "ruff", "format", "--check", *lint_targets],
                        120,
                    ),
                    ("ruff-check", [python, "-m", "ruff", "check", *lint_targets], 120),
                ]
            )
        commands.append(
            ("pytest", [python, "-m", "pytest", "-q", *(targets or ["tests"])], TEST_TIMEOUT)
        )
        deadline = time.monotonic() + (FULL_VERIFY_TIMEOUT if mode == "full" else TEST_TIMEOUT)
        result["ok"] = True
        for step, argv, limit in commands:
            remaining = min(limit, deadline - time.monotonic())
            detail: dict[str, Any] = {"step": step, "returncode": None, "timed_out": remaining <= 0}
            output = ""
            truncated = False
            error = ""
            if remaining > 0:
                try:
                    command = run_diagnostic(argv, cwd=self.repo, timeout=remaining)
                    detail.update(returncode=command.returncode, timed_out=command.timed_out)
                    output, truncated = command.output, command.output_truncated
                except OSError as exc:
                    error = f"cannot start verification step {step}: {exc}"
                    detail["launch_error"] = output_tail(str(exc))
            combined = result["output"] + ("\n" if result["output"] else "") + output
            result["output"] = output_tail(combined)
            result["output_truncated"] |= truncated or result["output"] != combined
            result["steps"].append(detail)
            if detail["timed_out"] or detail["returncode"] != 0:
                result.update(ok=False, **detail)
                if not error:
                    error = (
                        f"verification step {step} timed out"
                        if detail["timed_out"]
                        else f"verification step {step} failed ({detail['returncode']})"
                    )
                raise VerificationError(error, {"verification": result})
        return result

    def status(self) -> dict[str, Any]:
        self.sync()
        return {
            "operation": "status",
            "branch": self.branch,
            "head": self.head(),
            "tree": self.tree(),
            "working_tree": "",
        }

    def test(self, request: dict[str, Any]) -> dict[str, Any]:
        self.sync()
        before = self.head()
        verification: dict[str, Any] = {}
        failure: AgentError | None = None
        try:
            verification = self.verify(request)
        except AgentError as exc:
            failure = exc
        finally:
            after = self.verification_state()
        stable = (
            after["branch"] == self.branch
            and after["head"] == before
            and after["clean"] is True
            and not after["errors"]
        )
        result = {
            "operation": "test",
            "workspace": self.workspace_name,
            "head": before,
            "verification": verification,
            "repository_after": after,
        }
        if failure is not None:
            result.update(getattr(failure, "payload", {}))
            raise VerificationError(str(failure), result) from failure
        if not stable:
            raise VerificationError(
                "verification changed repository state; changes preserved", result
            )
        return result

    def verification_state(self) -> dict[str, Any]:
        after: dict[str, Any] = {"branch": None, "head": None, "clean": None, "errors": []}
        for field, inspect in (
            ("branch", lambda: git(self.repo, "branch", "--show-current").stdout.strip()),
            ("head", self.head),
            ("clean", self.require_clean),
        ):
            try:
                observed = inspect()
                after[field] = True if field == "clean" else observed
            except (AgentError, OSError, subprocess.SubprocessError) as exc:
                if field == "clean":
                    after[field] = False
                after["errors"].append(output_tail(str(exc)))
        return after
