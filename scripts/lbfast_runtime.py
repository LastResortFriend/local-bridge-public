"""Composed LBFAST agent and protocol-v3 runtime loop."""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
import time
from pathlib import Path
from typing import Any

from scripts.lbfast_base import AgentError, git, redact_diagnostic
from scripts.lbfast_consultation import ConsultationMixin, ConsultationStateError
from scripts.lbfast_coordination import CoordinationMixin
from scripts.lbfast_github import GitHubMixin
from scripts.lbfast_observation import Observation, observation_warning
from scripts.lbfast_ollama_commands import LOCAL_OPS, OllamaMixin
from scripts.lbfast_opencode import MUTATING as OPENCODE_MUTATING
from scripts.lbfast_recipes import RECIPE_NAMES, run_recipe
from scripts.lbfast_recovery import RecoveryMixin
from scripts.lbfast_repo import RepoMixin
from scripts.lbfast_verify import VerifyMixin
from scripts.lbfast_workspace_bindings import identity, read_bindings, validate_bindings
from scripts.lbfast_workspaces import (
    DEFAULT_WORKSPACE,
    WorkspaceSpec,
    control_workspace,
    load_workspace_registry,
    select_workspace,
)
from scripts.lbfast_write import WriteMixin


class WorkspaceRecoveryBlocked(AgentError):
    def __init__(self, workspace: str, blocker: dict[str, Any]) -> None:
        super().__init__(f"workspace {workspace} is blocked pending recovery")
        self.payload = {"recovery_pending": True, "workspace_recovery": dict(blocker)}


class WorkspaceAgent(WriteMixin, RecoveryMixin, VerifyMixin, RepoMixin):
    pass


class Agent(
    OllamaMixin,
    ConsultationMixin,
    CoordinationMixin,
    WriteMixin,
    RecoveryMixin,
    VerifyMixin,
    GitHubMixin,
    RepoMixin,
):
    def observe(self, method: str = "update", *args: Any, **kwargs: Any) -> None:
        """Observation is deliberately unable to change a command's outcome."""
        try:
            observer = getattr(self, "observation", None)
            if observer is not None:
                getattr(observer, method)(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001
            observation_warning(exc)

    def publish_result(self, number: int, result: dict[str, Any], *, blocked: bool = False) -> None:
        self.observe("result", number, result, "pending")
        try:
            if blocked:
                self.comment_blocked(number, result)
            else:
                self.comment(number, result)
        except Exception:
            self.observe("result", number, result, "unknown")
            raise
        self.observe("result", number, result, "published")

    def close_observed(self, number: int) -> None:
        self.close(number)
        self.observe(current_issue=None, phase="idle")

    def workspace_registry(self, *, persist: bool = True) -> dict[str, WorkspaceSpec]:
        path = self.repo / "config/workspaces.json"
        if not path.parent.resolve().is_relative_to(self.repo):
            raise AgentError("workspace registry directory escapes control checkout")
        if not path.exists() and not path.is_symlink():
            registry = {
                DEFAULT_WORKSPACE: WorkspaceSpec(
                    name=DEFAULT_WORKSPACE,
                    repo=self.repo,
                    github_repo=self.github_repo,
                    branch=self.branch,
                    recipes=frozenset(),
                )
            }
        else:
            registry = load_workspace_registry(path, project_root=self.repo.parent)
        default = select_workspace(registry)
        if (
            default.repo != self.repo
            or default.github_repo.casefold() != self.github_repo.casefold()
            or default.branch != self.branch
        ):
            raise AgentError("local-bridge workspace must match the daemon control checkout")
        validate_bindings(self.repo, registry, persist=False)
        expected = {name: identity(spec) for name, spec in registry.items()}
        if persist and read_bindings(self.repo) != expected:
            if path.exists() and (
                git(
                    self.repo,
                    "ls-files",
                    "--error-unmatch",
                    "--",
                    "config/workspaces.json",
                    check=False,
                ).returncode
                or git(self.repo, "status", "--porcelain", "--", "config/workspaces.json").stdout
            ):
                raise AgentError("uncommitted workspace registrations cannot acquire bindings")
            validate_bindings(self.repo, registry)
        return registry

    def selected_workspace(self, request: dict[str, Any]) -> WorkspaceSpec:
        return select_workspace(self.workspace_registry(), request.get("workspace"))

    def workspace_agent(self, workspace: WorkspaceSpec) -> WorkspaceAgent:
        target = WorkspaceAgent(workspace.repo, workspace.github_repo, workspace.branch, self.poll)
        target.workspace_name = workspace.name
        target.allow_runtime_reload = False
        return target

    def target_agent(self, request: dict[str, Any]) -> tuple[WorkspaceSpec, Any]:
        workspace = self.selected_workspace(request)
        target = self if workspace.name == DEFAULT_WORKSPACE else self.workspace_agent(workspace)
        target.verification_profile = workspace.verification_profile
        return workspace, target

    def validate_control_state(self) -> None:
        """Shared authority failures are global, never a checkout-local blocker."""
        directory = self.repo / ".git"
        if not stat.S_ISDIR(directory.lstat().st_mode):
            raise AgentError("control Git directory must be a regular directory")
        self.load_coordination_state()

    def recovery_blocker(self, workspace: str) -> dict[str, Any] | None:
        blocker = getattr(self, "workspace_recovery_blockers", {}).get(workspace)
        return dict(blocker) if blocker is not None else None

    def block_workspace(
        self, workspace: str, exc: Exception, stage: str, number: int | None = None
    ) -> dict[str, Any]:
        blockers = getattr(self, "workspace_recovery_blockers", None)
        if blockers is None:
            self.workspace_recovery_blockers = blockers = {}
        prior = blockers.get(workspace)
        blocker = {
            "state": "blocked",
            "stage": stage,
            "error": redact_diagnostic(str(exc))[-1000:],
            "observed_at": int(time.time()),
        }
        if number is not None:
            blocker["issue"] = number
        # Keep one stable observation so repeated blocked replies can deduplicate.
        if prior is not None and all(
            prior.get(key) == value for key, value in blocker.items() if key != "observed_at"
        ):
            return dict(prior)
        blockers[workspace] = blocker
        self.observe("error", f"workspace_recovery:{workspace}", exc)
        return dict(blocker)

    def clear_workspace_blocker(self, workspace: str) -> None:
        getattr(self, "workspace_recovery_blockers", {}).pop(workspace, None)

    def startup_recover_workspaces(self) -> None:
        self.validate_control_state()
        try:
            marker = self.read_active()
        except AgentError:
            marker = None  # Preserve/report it through normal per-workspace recovery below.
        if marker is None:
            self.workspace_registry(persist=False)
        # Recover our own interrupted registry write before admitting new names.
        # Control identity comes from the fixed daemon arguments, not dirty config.
        try:
            self.startup_recover()
            self.require_clean()
        except Exception as exc:  # noqa: BLE001
            self.block_workspace(DEFAULT_WORKSPACE, exc, "startup_recovery")
        else:
            self.clear_workspace_blocker(DEFAULT_WORKSPACE)
        registry = self.workspace_registry()
        for name, workspace in registry.items():
            if name == DEFAULT_WORKSPACE:
                continue
            target = self.workspace_agent(workspace)
            try:
                target.startup_recover()
                target.require_clean()
            except Exception as exc:  # noqa: BLE001
                self.block_workspace(name, exc, "startup_recovery")
            else:
                self.clear_workspace_blocker(name)

    def check_workspace_recovery(self, workspace: WorkspaceSpec, target: Any) -> dict[str, Any]:
        """Re-admit a repaired checkout without fetching, resetting or deleting markers."""
        previous = self.recovery_blocker(workspace.name)
        try:
            target.require_branch()
            target.require_clean()
            target.attest_remote()
            target._sync_active_marker_directory()
            if target.read_active() is not None:
                raise AgentError("active write marker requires its original Issue recovery")
            head = target.head()
        except Exception as exc:
            blocker = self.block_workspace(
                workspace.name, exc, "recovery_check", previous.get("issue") if previous else None
            )
            raise WorkspaceRecoveryBlocked(workspace.name, blocker) from exc
        self.clear_workspace_blocker(workspace.name)
        return {
            "operation": "recovery-check",
            "branch": workspace.branch,
            "head": head,
            "workspace_recovery": {"state": "clear", "checked_at": int(time.time())},
        }

    def require_write_recovery_admission(
        self, workspace: WorkspaceSpec, target: Any, number: int
    ) -> None:
        blocker = self.recovery_blocker(workspace.name)
        if blocker is None:
            return
        marker = target.read_active()
        if marker is not None:
            if marker["issue"] != number:
                raise WorkspaceRecoveryBlocked(workspace.name, blocker)
            target.require_branch()
            target.fetch()
            target.validate_active_state(marker)
        elif blocker.get("issue") != number:
            try:
                recovered = target.find_issue_commit(number)
            except Exception as exc:
                # Uncertain admission cannot transfer an existing marker-free
                # blocker from its owning Issue to this unrelated request.
                raise WorkspaceRecoveryBlocked(workspace.name, blocker) from exc
            if recovered is None:
                raise WorkspaceRecoveryBlocked(workspace.name, blocker)

    def finish_write_claim(self, workspace: str, claim: Any, payload: dict[str, Any]) -> None:
        """Reconcile an established commit without undoing its successful outcome."""
        if "parent" not in payload or "head" not in payload:
            return
        try:
            self.reconcile_write_claim(
                workspace, claim, str(payload["parent"]), str(payload["head"])
            )
        except Exception as exc:  # noqa: BLE001
            payload["coordination_error"] = redact_diagnostic(str(exc))[-2000:]

    def execute(self, request: dict[str, Any], number: int) -> dict[str, Any]:
        if request.get("version") != 3:
            raise AgentError("request.version must be 3")
        op = request.get("op")
        workspace, target = self.target_agent(request)
        blocker = self.recovery_blocker(workspace.name)
        if blocker is not None and op not in {
            "status",
            "coordination",
            "proposal",
            "release",
            "recovery-check",
            "advisor-status",
            "ollama-status",
            "ollama-job-status",
            "ollama-artifact",
        }:
            raise WorkspaceRecoveryBlocked(workspace.name, blocker)
        if op == "status":
            payload = (
                {"operation": "status", "branch": workspace.branch, "workspace_recovery": blocker}
                if blocker is not None
                else target.status()
            )
        elif op == "recovery-check":
            payload = self.check_workspace_recovery(workspace, target)
        elif op == "advisor-status":
            payload = self.advisor_status()
        elif op in LOCAL_OPS:
            payload = self.ollama_command(request, number, workspace, target)
        elif op == "consult":
            payload = self.consultation_command(request, number, workspace, target)
        elif op == "test":
            payload = target.test(request)
        elif op == "write":
            target.sync()
            claim = request.get("claim")
            self.require_write_claim(workspace.name, claim, target.head())
            payload = target.write(request, number)
            self.finish_write_claim(workspace.name, claim, payload)
        elif op == "coordination":
            payload = self.coordination_status(workspace.name, request.get("offset", 0))
            if blocker is not None:
                payload["workspace_recovery"] = blocker
        elif op in ("claim", "release", "proposal", "resolve-proposal"):
            return self.coordination_command(
                number,
                workspace.name,
                workspace.github_repo,
                request,
                lambda: target.status()["head"],
            )
        elif op == "recipe":
            recipe = request.get("recipe")
            if not isinstance(recipe, str) or recipe not in RECIPE_NAMES:
                raise AgentError("recipe must be a daemon-defined name")
            if recipe not in workspace.recipes:
                raise AgentError(f"recipe is not enabled for workspace {workspace.name}")
            if recipe in OPENCODE_MUTATING:
                if workspace.name != DEFAULT_WORKSPACE:
                    raise AgentError("OpenCode lifecycle requires the control workspace")
                self.require_write_claim(workspace.name, request.get("claim"), target.head())
            payload = run_recipe(target, recipe)
        else:
            raise AgentError(
                "supported ops: status, test, write, coordination, claim, release, proposal, resolve-proposal, recipe, recovery-check, consult, advisor-status, ollama-status, ollama-submit, ollama-job-status, ollama-artifact"
            )
        payload["workspace"] = workspace.name
        payload["github_repo"] = workspace.github_repo
        return payload

    def publish_pending_coordination(self, number: int, completed: bool) -> bool:
        payload = self.pending_coordination_result(number)
        if payload is None:
            return False
        if not completed:
            self.publish_result(number, {"ok": True, "issue": number, **payload})
        else:
            self.observe("result", number, {"ok": True, "issue": number, **payload}, "published")
        self.acknowledge_coordination(number)
        self.close_observed(number)
        return True

    def process(self, issue: dict[str, Any]) -> bool:
        number = int(issue["number"])
        self.observe("begin_issue", number)
        try:
            reload_requested = self._process(issue, number)
        except Exception as exc:
            self.observe("error", "process", exc)
            raise
        if reload_requested:
            self.observe(phase="reloading")
        return reload_requested

    def _process(self, issue: dict[str, Any], number: int) -> bool:
        completed = self.completed(number)
        # An established outcome wins even if the open Issue body was later edited.
        if self.publish_pending_coordination(number, completed):
            return False
        local_replay_error = None
        try:
            if self.publish_pending_local_job(number, completed):
                return False
        except AgentError as exc:
            self.observe("error", "local_jobs", exc)
            local_replay_error = exc
        if self.local_job_reservation_seen(number):
            if completed:
                self.close_observed(number)
                return False
            self.publish_result(
                number,
                {
                    "ok": False,
                    "issue": number,
                    "operation": "ollama-submit",
                    "local_job_pending": True,
                    "error": "Restore local job state to reconcile this original submission; no new inference was dispatched.",
                },
                blocked=True,
            )
            return False
        advisor_replay_error = None
        try:
            if self.publish_pending_consultation(number, completed):
                return False
        except ConsultationStateError as exc:
            # Advisor-accounting trouble refuses paid calls in execute, while
            # unrelated workspace operations remain usable for diagnosis/repair.
            self.observe("error", "advisor_accounting", exc)
            advisor_replay_error = exc
        if self.consultation_job_active(number):
            return False
        if self.consultation_reservation_seen(number):
            if completed and advisor_replay_error is None:
                self.close_observed(number)
                return False
            # No saved receipt plus a published reservation is also uncertain:
            # a missing or incompletely restored ledger must never resend it.
            self.publish_result(
                number,
                {
                    "ok": False,
                    "issue": number,
                    "operation": "consult",
                    "consultation_pending": True,
                    "error": "Restore advisor accounting to reconcile this original consultation.",
                },
                blocked=True,
            )
            return False
        try:
            request = json.loads(str(issue.get("body") or ""))
            if not isinstance(request, dict):
                raise AgentError("issue body must be one JSON object")
            self.observe("request", request)
        except Exception as exc:  # noqa: BLE001
            if completed:
                self.close_observed(number)
            else:
                self.publish_result(
                    number,
                    {"ok": False, "issue": number, "error": redact_diagnostic(str(exc))[-24000:]},
                )
                self.close_observed(number)
            return False

        if request.get("op") == "ollama-submit" and local_replay_error is not None:
            result = self.failure_result(request, number, local_replay_error)
            result["local_job_pending"] = True
            self.publish_result(number, result, blocked=True)
            return False

        if request.get("op") == "consult" and advisor_replay_error is not None:
            result = self.failure_result(request, number, advisor_replay_error)
            result["consultation_pending"] = True
            self.publish_result(number, result, blocked=True)
            return False

        if request.get("version") == 3 and request.get("op") == "write":
            try:
                workspace, target = self.target_agent(request)
            except AgentError as exc:
                self.publish_result(number, self.failure_result(request, number, exc))
                self.close_observed(number)
                return False
            try:
                self.require_write_recovery_admission(workspace, target, number)
                recovered = target.recover_write(number)
                marker = target.read_active()
                if recovered is None and marker is not None:
                    raise AgentError("active write marker requires recovery before re-execution")
                if recovered is not None and marker is not None and marker["issue"] == number:
                    target.validate_active_state(marker)
                    target.clear_active()
                # Recovery settled the directory, owned partial state and marker.
                # An uncommitted retry still needs the current claim and exact base.
                self.clear_workspace_blocker(workspace.name)
            except Exception as exc:  # noqa: BLE001
                blocker = (
                    self.recovery_blocker(workspace.name)
                    if isinstance(exc, WorkspaceRecoveryBlocked)
                    else self.block_workspace(workspace.name, exc, "write_recovery", number)
                )
                result = self.failure_result(request, number, exc)
                result.update(
                    recovery_pending=True,
                    github_repo=workspace.github_repo,
                    workspace_recovery=blocker,
                )
                self.publish_result(number, result, blocked=True)
                return False
            if recovered is not None:
                self.clear_workspace_blocker(workspace.name)
                self.finish_write_claim(workspace.name, request.get("claim"), recovered)
                reload_requested = target.recovered_reload(recovered)
                recovered.update(workspace=workspace.name, github_repo=workspace.github_repo)
                if not completed:
                    self.publish_result(number, {"ok": True, "issue": number, **recovered})
                else:
                    self.observe(
                        "result", number, {"ok": True, "issue": number, **recovered}, "published"
                    )
                self.close_observed(number)
                return reload_requested
        if completed:
            self.close_observed(number)
            return False

        try:
            payload = self.execute(request, number)
            reload_requested = bool(payload.pop("reload", False))
            result = {"ok": True, "issue": number, **payload}
        except Exception as exc:  # noqa: BLE001
            reload_requested = False
            if request.get("op") == "consult":
                try:
                    if self.publish_pending_consultation(number, False):
                        return False
                except ConsultationStateError:
                    pass
            if request.get("op") == "ollama-submit":
                try:
                    if self.publish_pending_local_job(number, False):
                        return False
                except AgentError:
                    result = self.failure_result(request, number, exc)
                    result["local_job_pending"] = True
                    self.publish_result(number, result, blocked=True)
                    return False
            # A save can become durable before its caller observes an error.
            if request.get("op") in (
                "claim",
                "release",
                "proposal",
                "resolve-proposal",
            ) and self.publish_pending_coordination(number, False):
                return False
            result = self.failure_result(request, number, exc)
            if request.get("op") == "consult" and isinstance(exc, ConsultationStateError):
                result["consultation_pending"] = True
        if result.pop("consultation_dispatched", False):
            return False
        if result.get("consultation_pending") is True:
            self.publish_result(number, result, blocked=True)
            return False
        if result.get("recovery_pending") is True:
            workspace = self.selected_workspace(request)
            if "workspace_recovery" not in result:
                result["workspace_recovery"] = self.block_workspace(
                    workspace.name,
                    AgentError(str(result.get("error", "recovery is pending"))),
                    str(result.get("stage", "execution"))[:100],
                    number,
                )
            self.publish_result(number, result, blocked=True)
            return False
        self.publish_result(number, result)
        if request.get("op") in ("claim", "release", "proposal", "resolve-proposal"):
            self.acknowledge_coordination(number)
        elif request.get("op") == "consult":
            self.acknowledge_consultation(number)
        self.close_observed(number)
        return reload_requested

    def failure_result(
        self, request: dict[str, Any], number: int, exc: Exception
    ) -> dict[str, Any]:
        result = dict(getattr(exc, "payload", {}))
        for key in ("op", "workspace", "recipe"):
            value = request.get(key, DEFAULT_WORKSPACE if key == "workspace" else None)
            if isinstance(value, str):
                result["operation" if key == "op" else key] = value[:200]
        try:
            workspace = self.selected_workspace(request)
            result["workspace"] = workspace.name
            result["github_repo"] = workspace.github_repo
        except Exception:  # noqa: BLE001
            result["workspace_unresolved"] = True
        result.update(ok=False, issue=number, error=redact_diagnostic(str(exc))[-24000:])
        return result

    def loop(self) -> None:
        try:
            self.observation = Observation(self.repo)
        except Exception as exc:  # noqa: BLE001
            observation_warning(exc)
        try:
            self.startup_recover_workspaces()
        except Exception as exc:
            self.observe("error", "startup_recovery", exc)
            raise
        print(json.dumps({"event": "LBFAST_V3_STARTED", "branch": self.branch}), flush=True)
        while True:
            self.consultation_tick()
            self.local_job_tick()
            self.observe("poll", True)
            try:
                for issue in self.issues():
                    try:
                        self.consultation_tick()
                        self.local_job_tick()
                        if self.process(issue):
                            os.execv(sys.executable, [sys.executable, *sys.argv])
                    except Exception as exc:  # noqa: BLE001
                        self.observe("error", "issue", exc)
                        print(
                            json.dumps(
                                {
                                    "event": "LBFAST_V3_ISSUE_ERROR",
                                    "issue": issue.get("number"),
                                    "error": redact_diagnostic(str(exc))[-12000:],
                                }
                            ),
                            file=sys.stderr,
                            flush=True,
                        )
            except Exception as exc:  # noqa: BLE001
                self.observe("error", "poll", exc)
                print(
                    json.dumps(
                        {
                            "event": "LBFAST_V3_LOOP_ERROR",
                            "error": redact_diagnostic(str(exc))[-12000:],
                        }
                    ),
                    file=sys.stderr,
                    flush=True,
                )
            self.consultation_tick()
            self.local_job_tick()
            self.observe("poll", False)
            time.sleep(self.poll)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--github-repo")
    parser.add_argument("--branch")
    parser.add_argument("--poll-seconds", type=float, default=5)
    args = parser.parse_args()
    if not args.github_repo or not args.branch:
        control = control_workspace(args.repo)
        args.github_repo = args.github_repo or control.github_repo
        args.branch = args.branch or control.branch
    if not 1 <= args.poll_seconds <= 300:
        raise SystemExit("poll interval must be between 1 and 300 seconds")
    agent = Agent(args.repo, args.github_repo, args.branch, args.poll_seconds)
    agent.require_branch()
    agent.attest_remote()
    agent.issues()  # Confirm private mailbox ownership before startup recovery.
    agent.loop()
    return 0
