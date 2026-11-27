"""Thread-safe read-only dashboard cache, isolated from the command executor."""

from __future__ import annotations

import copy
import datetime as dt
import json
import os
import stat
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from scripts.lbfast_advisor import validate_config as validate_advisor_config
from scripts.lbfast_base import AgentError
from scripts.lbfast_consultation import MAX_STATE_BYTES as MAX_ADVISOR_STATE_BYTES
from scripts.lbfast_consultation import STATE_NAME as ADVISOR_STATE_NAME
from scripts.lbfast_consultation import _validate_state as validate_advisor_state
from scripts.lbfast_coordination import (
    MAX_COORDINATION_STATE_BYTES,
    proposal_view,
    validate_coordination_state,
)
from scripts.lbfast_dashboard_github import (
    GitHubReader,
    ObservationError,
    epoch,
    head,
    read_command,
    safe_text,
)
from scripts.lbfast_observation import validate_observation
from scripts.lbfast_workspaces import MAX_WORKSPACES, parse_workspace_registry

SOURCE_NAMES = (
    "registry",
    "local_git",
    "coordination",
    "observation",
    "service",
    "advisor",
    "github_refs",
    "commands",
    "work_items",
)
PROVENANCE = {
    "registry": "Validated config/workspaces.json; registration is not runtime status",
    "local_git": "Non-mutating local Git reads; no fetch or checkout",
    "coordination": "Local atomic coordination and active-write files",
    "observation": "Daemon-owned observation; last reported activity, not a live heartbeat",
    "service": "Read-only systemctl user-service state",
    "advisor": "Validated local advisor configuration and accounting; observation only, not provider billing or call admission",
    "github_refs": "Fixed GitHub GET ref observations",
    "commands": "Bounded GitHub Issue/result history; scheduler state is unavailable",
    "work_items": "Bounded GitHub title search and explicit work-item records; advisory evidence, not assignment authority",
}
_MISSING_ADVISOR_STATE = object()


def read_json(path: Path, limit: int) -> Any:
    """Never follow a final symlink or block on a nonregular observation file."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise ObservationError("Observation file unavailable") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ObservationError("Observation file is not a regular file")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ObservationError("Observation file exceeded size limit")
        return json.loads(raw)
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise ObservationError("Observation file contains invalid JSON") from exc
    finally:
        os.close(fd)


def advisor_json(repo: Path, directory: str, name: str, limit: int) -> Any:
    """Read a fixed local advisor source through pinned, non-symlink directories.

    Missing accounting is the daemon's initial empty state. Nothing is fsynced,
    repaired or written here, and missing configuration never means disabled.
    """
    root = os.open(repo, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    parent = None
    descriptor = None
    try:
        parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
        try:
            descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        except FileNotFoundError:
            if directory == ".git" and name == ADVISOR_STATE_NAME:
                return _MISSING_ADVISOR_STATE
            raise ObservationError("Advisor configuration unavailable") from None
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ObservationError("Advisor source must be a bounded regular file")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ObservationError("Advisor source exceeded read budget")
        return json.loads(raw)
    except (OSError, UnicodeError, ValueError, RecursionError) as exc:
        raise ObservationError("Advisor source unavailable or invalid") from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if parent is not None:
            os.close(parent)
        os.close(root)


def observation_view(value: Any) -> dict[str, Any]:
    validate_observation(value)
    if (
        not isinstance(value, dict)
        or type(value.get("version")) is not int
        or value["version"] != 1
        or epoch(value.get("observed_at")) is None
    ):
        raise ObservationError("Invalid daemon observation schema")
    result: dict[str, Any] = {"version": 1}
    for name in ("instance", "phase"):
        result[name] = safe_text(value.get(name), 100)
    for name in ("started_at", "observed_at", "last_poll_start", "last_poll_end"):
        result[name] = epoch(value.get(name))
    source = value.get("source")
    if isinstance(source, dict):
        result["source"] = {
            "startup_checkout_head": head(source.get("startup_checkout_head")),
            "loaded_head": head(source.get("loaded_head")),
            "loaded_code_fingerprint": safe_text(source.get("loaded_code_fingerprint"), 64),
            "fingerprint_kind": safe_text(source.get("fingerprint_kind"), 64),
        }
    for name in ("current_issue", "last_result", "last_error"):
        item = value.get(name)
        result[name] = None
        if not isinstance(item, dict):
            continue
        projected: dict[str, Any] = {}
        for field in ("number", "issue"):
            if type(item.get(field)) is int and 0 < item[field] < 2**63:
                projected[field] = item[field]
        for field in (
            "operation",
            "workspace",
            "worker",
            "publication",
            "stage",
            "type",
            "message",
            "coordination_error",
        ):
            if isinstance(item.get(field), str):
                projected[field] = safe_text(
                    item[field], 1000 if field in ("message", "coordination_error") else 100
                )
        for field in ("ok", "recovery_pending"):
            if type(item.get(field)) is bool:
                projected[field] = item[field]
        for field in ("head", "parent"):
            if head(item.get(field)):
                projected[field] = item[field]
        for field in ("observed_at", "started_at"):
            if epoch(item.get(field)) is not None:
                projected[field] = epoch(item[field])
        result[name] = projected
    return result


class DashboardCollector:
    """Background workers refresh sources; browser snapshots only copy cached data."""

    def __init__(self, repo: Path, github_repo: str, branch: str) -> None:
        self.repo = repo.resolve()
        self.github_repo, self.branch = github_repo, branch
        self.github = GitHubReader(self.repo, github_repo, branch)
        self._lock = threading.Lock()
        self._local_lock = threading.Lock()
        self._github_lock = threading.Lock()
        self._sources = {
            name: {
                "data": None,
                "observed_at": None,
                "attempted_at": None,
                "state": "loading",
                "error": None,
                "partial": False,
                "provenance": PROVENANCE[name],
            }
            for name in SOURCE_NAMES
        }
        self._workspaces = {
            "local-bridge": {"repo": self.repo, "github_repo": github_repo, "branch": branch}
        }
        self._github_failures = 0
        self._next_github = 0.0
        self._git_cursor = 0

    def _collect(self, name: str, collect: Callable[[], tuple[Any, bool]]) -> bool:
        attempted = time.time()
        try:
            data, partial = collect()
        except (ObservationError, AgentError, OSError, ValueError) as exc:
            with self._lock:
                source = self._sources[name]
                source.update(
                    attempted_at=attempted,
                    state="stale" if source["observed_at"] is not None else "unavailable",
                    error=safe_text(str(exc), 300),
                )
            return False
        with self._lock:
            self._sources[name].update(
                data=copy.deepcopy(data),
                observed_at=time.time(),
                attempted_at=attempted,
                state="fresh",
                error=None,
                partial=partial,
            )
        return True

    def snapshot(self) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            sources = copy.deepcopy(self._sources)
        for name, source in sources.items():
            limit = 90 if name in ("github_refs", "commands", "work_items") else 20
            if source["state"] == "fresh" and now - source["observed_at"] > limit:
                source["state"] = "stale"
                source["error"] = "No recent collector observation"
            if name == "advisor" and source["data"]:
                for part in ("config", "accounting"):
                    observed = source["data"].get(f"{part}_observed_at")
                    if (
                        source["data"].get(f"{part}_state") == "fresh"
                        and observed is not None
                        and now - observed > 20
                    ):
                        source["data"][f"{part}_state"] = "stale"
                        source["data"][f"{part}_error"] = "No recent advisor observation"
            if name in ("local_git", "coordination") and source["data"]:
                for row in source["data"]["workspaces"]:
                    observations = [row]
                    if isinstance(row.get("active_write"), dict):
                        observations.append(row["active_write"])
                    for item in observations:
                        if item.get("state") == "fresh" and now - item["observed_at"] > 20:
                            item["state"] = "stale"
                            item["error"] = "No recent workspace observation"
        coordination = sources["coordination"]["data"]
        if coordination:
            for workspace in coordination["workspaces"]:
                lease = workspace["lease"]
                if lease and lease["state"] == "active" and lease["expires_at"] <= now:
                    lease["state"] = "expired"
        return {
            "schema_version": 1,
            "generated_at": now,
            "github_repo": self.github_repo,
            "branch": self.branch,
            "sources": sources,
        }

    def refresh_local(self) -> None:
        if not self._local_lock.acquire(blocking=False):
            return
        try:
            self._collect("registry", self._registry)
            self._collect("local_git", self._local_git)
            self._collect("coordination", self._coordination)
            self._collect("observation", self._observation)
            self._collect("service", self._service)
            self._collect("advisor", self._advisor)
        finally:
            self._local_lock.release()

    def refresh_github(self) -> None:
        if time.monotonic() < self._next_github or not self._github_lock.acquire(blocking=False):
            return
        try:
            refs_ok = self._collect("github_refs", self.github.refs)
            commands_ok = self._collect("commands", self.github.commands)
            work_items_ok = self._collect("work_items", self.github.work_items)
            self._github_failures = (
                0
                if refs_ok and commands_ok and work_items_ok
                else min(self._github_failures + 1, 4)
            )
            self._next_github = time.monotonic() + (
                min(300, 15 * 2**self._github_failures) if self._github_failures else 0
            )
        finally:
            self._github_lock.release()

    def _registry(self) -> tuple[dict[str, Any], bool]:
        path = self.repo / "config/workspaces.json"
        if not path.parent.resolve().is_relative_to(self.repo):
            raise ObservationError("Registry path escapes checkout")
        registry = parse_workspace_registry(
            read_json(path, 128 * 1024), project_root=self.repo.parent
        )
        if len(registry) > MAX_WORKSPACES:
            raise ObservationError("Dashboard workspace limit exceeded")
        self._workspaces = {
            name: {"repo": spec.repo, "github_repo": spec.github_repo, "branch": spec.branch}
            for name, spec in registry.items()
        }
        rows = [
            {"name": name, "github_repo": spec.github_repo, "branch": spec.branch}
            for name, spec in registry.items()
        ]
        return {"workspaces": rows}, False

    @staticmethod
    def _git(repo: Path, *args: str, timeout: float = 2, limit: int = 65536) -> str:
        return read_command(
            [
                "git",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.untrackedCache=false",
                "-c",
                "log.showSignature=false",
                *args,
            ],
            cwd=repo,
            timeout=timeout,
            limit=limit,
        )

    def _local_git(self) -> tuple[dict[str, Any], bool]:
        deadline = time.monotonic() + 10
        previous = self._previous_rows("local_git")
        names = list(self._workspaces)
        if not names:
            return {"workspaces": []}, False
        start = self._git_cursor % len(names)
        self._git_cursor = (start + 1) % len(names)
        rows = {}
        for name in names[start:] + names[:start]:
            attempted = time.time()
            spec = self._workspaces[name]
            try:
                rows[name] = {
                    "name": name,
                    **self._git_workspace(spec["repo"], deadline, spec["branch"]),
                    "state": "fresh",
                    "observed_at": time.time(),
                    "attempted_at": attempted,
                    "error": None,
                }
            except (ObservationError, AgentError, OSError, ValueError) as exc:
                rows[name] = {
                    "name": name,
                    "branch": spec["branch"],
                    "head": None,
                    "clean": None,
                    "changed_paths_count": None,
                    "commits": [],
                    "changing": False,
                    **self._failed_observation(previous.get(name), attempted, exc),
                }
        ordered = [rows[name] for name in names]
        return {"workspaces": ordered}, any(
            row["state"] != "fresh" or row["changing"] for row in ordered
        )

    def _previous_rows(self, source: str) -> dict[str, Any]:
        with self._lock:
            data = self._sources[source]["data"] or {}
            return {row["name"]: copy.deepcopy(row) for row in data.get("workspaces", [])}

    @staticmethod
    def _failed_observation(previous: Any, attempted: float, exc: Exception) -> dict[str, Any]:
        result = copy.deepcopy(previous) if isinstance(previous, dict) else {}
        result.update(
            state="stale" if result.get("observed_at") is not None else "unavailable",
            observed_at=result.get("observed_at"),
            attempted_at=attempted,
            error=safe_text(str(exc), 300),
        )
        return result

    def _git_workspace(self, repo: Path, deadline: float, expected_branch: str) -> dict[str, Any]:
        def git(*args: str) -> str:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ObservationError("Workspace observation deferred by refresh budget")
            return self._git(repo, *args, timeout=min(2, remaining))

        top = git("rev-parse", "--show-toplevel").strip()
        if Path(top).resolve() != repo.resolve():
            raise ObservationError("Workspace is not an exact Git root")
        before = head(git("rev-parse", "HEAD").strip())
        if before is None:
            raise ObservationError("Local HEAD is unavailable")
        branch = git("branch", "--show-current").strip()
        status = git("status", "--porcelain=v1", "-z", "--untracked-files=normal")
        log = git("log", "-20", "--format=%H%x00%ct%x00%s%x00")
        after = head(git("rev-parse", "HEAD").strip())
        if after is None:
            raise ObservationError("Local HEAD is unavailable")
        commits = []
        fields = log.split("\x00")
        for index in range(0, len(fields) - 2, 3):
            sha = head(fields[index].strip())
            if sha:
                commits.append(
                    {
                        "sha": sha,
                        "subject": safe_text(fields[index + 2], 300),
                        "committed_at": epoch(int(fields[index + 1])),
                    }
                )
        # Rename/copy porcelain entries have a second NUL field; count records, not names.
        paths, index, changed = status.split("\x00"), 0, 0
        while index < len(paths) and paths[index]:
            renamed = "R" in paths[index][:2] or "C" in paths[index][:2]
            changed += 1
            index += 2 if renamed else 1
        changing = before != after
        if not changing and branch != expected_branch:
            raise ObservationError("Workspace is not on its registered branch")
        return {
            "branch": safe_text(branch, 200),
            "head": after,
            "clean": None if changing else not bool(status),
            "changed_paths_count": None if changing else changed,
            "commits": [] if changing else commits,
            "changing": changing,
        }

    def _state_path(self, repo: Path, name: str) -> Path:
        directory = repo / ".git"
        if (
            directory.is_symlink()
            or not directory.is_dir()
            or not directory.resolve().is_relative_to(repo.resolve())
        ):
            raise ObservationError("Expected a regular workspace Git directory")
        return directory / name

    def _coordination(self) -> tuple[dict[str, Any], bool]:
        state = read_json(
            self._state_path(self.repo, "lbfast-coordination.json"), MAX_COORDINATION_STATE_BYTES
        )
        validate_coordination_state(state)
        registered = sorted(self._workspaces)
        historical = sorted(
            (set(state["leases"]) | {item["workspace"] for item in state["proposals"]})
            - set(registered)
        )
        omitted = max(0, len(registered) + len(historical) - 32)
        workspace_names = (registered + historical)[:32]
        previous = self._previous_rows("coordination")
        rows = []
        partial = bool(omitted)
        for name in workspace_names:
            stored = state["leases"].get(name)
            lease = None
            if stored:
                lease = {
                    field: stored[field]
                    for field in (
                        "worker",
                        "objective",
                        "head",
                        "acquired_at",
                        "expires_at",
                        "state",
                        "released_at",
                    )
                    if field in stored
                }
                lease["objective"] = safe_text(lease["objective"], 500)
            proposals = []
            for stored_proposal in state["proposals"]:
                if stored_proposal["workspace"] == name:
                    item = proposal_view(stored_proposal)
                    partial |= item.get("details_truncated", False)
                    projected = {
                        "proposal": item["proposal"],
                        "worker": item["worker"],
                        "workspace": name,
                        "objective": safe_text(item["objective"], 500),
                        "priority": item["priority"],
                        "created_at": item["created_at"],
                        "evidence": [safe_text(text, 300) for text in item["evidence"]],
                        "details_truncated": item.get("details_truncated", False),
                    }
                    if "issue" in item:
                        projected["issue"] = item["issue"]
                    proposals.append(projected)
            rows.append(
                {
                    "name": name,
                    "lease": lease,
                    "proposals": proposals,
                    "state": "fresh",
                    "observed_at": time.time(),
                    "error": None,
                }
            )
        receipts = [
            {"issue": int(number), "operation": item["operation"], "workspace": item["workspace"]}
            for number, item in state.get("pending_receipts", {}).items()
        ]
        writes = []
        for row in rows:
            name = row["name"]
            attempted = time.time()
            try:
                if name not in self._workspaces:
                    raise ObservationError("Workspace is not registered; active write is unknown")
                marker = self._active_write(name, self._workspaces[name])
                row["active_write"] = {
                    "data": marker,
                    "state": "fresh",
                    "observed_at": time.time(),
                    "attempted_at": attempted,
                    "error": None,
                }
            except (ObservationError, AgentError, OSError, ValueError) as exc:
                partial = True
                row["active_write"] = {
                    "data": None,
                    **self._failed_observation(
                        previous.get(name, {}).get("active_write"), attempted, exc
                    ),
                }
            if row["active_write"]["data"]:
                writes.append({"workspace": name, **row["active_write"]["data"]})
        return {
            "workspaces": rows,
            "pending_receipts": receipts,
            "active_writes": writes,
            "omitted_workspaces": omitted,
        }, partial

    def _active_write(self, name: str, spec: dict[str, Any]) -> dict[str, Any] | None:
        path = self._state_path(spec["repo"], "lbfast-active-write.json")
        try:
            path.lstat()
        except FileNotFoundError:
            return None
        marker = read_json(path, 4096)
        if (
            not isinstance(marker, dict)
            or type(marker.get("version")) is not int
            or marker["version"] != 1
            or type(marker.get("issue")) is not int
            or not 0 < marker["issue"] < 2**63
            or marker.get("workspace") != name
            or marker.get("github_repo") != spec["github_repo"]
            or marker.get("branch") != spec["branch"]
            or head(marker.get("before")) is None
        ):
            raise ObservationError("Invalid active-write observation")
        return {"issue": marker["issue"], "before": marker["before"]}

    def _observation(self) -> tuple[dict[str, Any], bool]:
        value = read_json(self._state_path(self.repo, "lbfast-observation.json"), 16 * 1024)
        return observation_view(value), False

    def _advisor(self) -> tuple[dict[str, Any], bool]:
        """Observe global budgets without invoking daemon methods or reading a key."""
        with self._lock:
            previous = copy.deepcopy(self._sources["advisor"]["data"] or {})
        result: dict[str, Any] = {
            "provider": "deepseek",
            "credential_present": None,
            "credential_note": "The separate dashboard cannot observe the daemon credential; consult its last advisor-status evidence.",
            "accounting_note": "Peak-rate estimates, not provider billing; unknown outcomes retain their reservation. A snapshot does not authorize another call.",
            "enabled": None,
            "profiles": None,
            "limits": None,
            "accounting_day": None,
            "current_day": None,
            "day_calls": None,
            "day_accounted_usd": None,
            "pending_outcomes": None,
            "accounting_clock_ok": None,
        }
        parts = {
            "config": ("enabled", "profiles", "limits"),
            "accounting": (
                "accounting_day",
                "current_day",
                "day_calls",
                "day_accounted_usd",
                "pending_outcomes",
                "accounting_clock_ok",
            ),
        }
        partial = False
        for part, fields in parts.items():
            try:
                if part == "config":
                    config = validate_advisor_config(
                        advisor_json(self.repo, "config", "advisors.json", 16 * 1024)
                    )
                    values = {
                        "enabled": config["enabled"],
                        "profiles": [
                            {"name": name, **profile}
                            for name, profile in sorted(config["profiles"].items())
                        ],
                        "limits": config["limits"],
                    }
                else:
                    today = dt.datetime.now(dt.UTC).date().isoformat()
                    state = advisor_json(
                        self.repo, ".git", ADVISOR_STATE_NAME, MAX_ADVISOR_STATE_BYTES
                    )
                    if state is _MISSING_ADVISOR_STATE:
                        state = {
                            "version": 1,
                            "day": today,
                            "calls": 0,
                            "accounted_usd": "0",
                            "runs": {},
                            "receipts": {},
                        }
                    validate_advisor_state(state)
                    clock_ok = today >= state["day"]
                    current = today == state["day"]
                    values = {
                        "accounting_day": state["day"],
                        "current_day": today,
                        "day_calls": (state["calls"] if current else 0) if clock_ok else None,
                        "day_accounted_usd": (state["accounted_usd"] if current else "0")
                        if clock_ok
                        else None,
                        "pending_outcomes": len(state["receipts"]),
                        "accounting_clock_ok": clock_ok,
                    }
                result.update(values)
                result.update(
                    {
                        f"{part}_state": "fresh",
                        f"{part}_observed_at": time.time(),
                        f"{part}_error": None,
                    }
                )
            except (ObservationError, AgentError, OSError, ValueError) as exc:
                partial = True
                result.update({field: previous.get(field) for field in fields})
                observed = previous.get(f"{part}_observed_at")
                result.update(
                    {
                        f"{part}_state": "stale" if observed is not None else "unavailable",
                        f"{part}_observed_at": observed,
                        f"{part}_error": safe_text(str(exc), 300),
                    }
                )
        return result, partial

    def _service(self) -> tuple[dict[str, Any], bool]:
        output = read_command(
            [
                "systemctl",
                "--user",
                "show",
                "local-bridge-fast-agent.service",
                "--no-pager",
                "--property=ActiveState,SubState,MainPID",
            ],
            cwd=self.repo,
            timeout=2,
            limit=4096,
        )
        values = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
        if set(values) != {"ActiveState", "SubState", "MainPID"} or not values["MainPID"].isdigit():
            raise ObservationError("Invalid user-service observation")
        return {
            "active_state": safe_text(values["ActiveState"], 64),
            "sub_state": safe_text(values["SubState"], 64),
            "pid": int(values["MainPID"]),
        }, False
