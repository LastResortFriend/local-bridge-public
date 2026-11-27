"""Fixed management recipes for upstream OpenCode's in-container runner."""

from __future__ import annotations

import fcntl
import json
import os
import time
from pathlib import Path
from typing import Any

from scripts.lbfast_base import AgentError, redact_diagnostic
from scripts.opencode_job_runner import TERMINAL, validate

RECIPES = frozenset({"opencode-job-start", "opencode-job-status", "opencode-job-stop"})
MUTATING = frozenset({"opencode-job-start", "opencode-job-stop"})


def specification(repo: Path) -> dict[str, Any]:
    path = repo / "config/opencode-job.json"
    if path.is_symlink() or path.stat().st_size > 20000:
        raise AgentError("Invalid OpenCode job specification file")
    try:
        value = validate(json.loads(path.read_text()))
    except (ValueError, TypeError, KeyError, UnicodeError):
        raise AgentError("Invalid OpenCode job specification") from None
    if redact_diagnostic(value["prompt"]) != value["prompt"]:
        raise AgentError("Remove credentials from the job objective")
    return value


def scrub(value: Any) -> Any:
    if isinstance(value, str):
        return redact_diagnostic(value)
    if isinstance(value, list):
        return [scrub(item) for item in value]
    if isinstance(value, dict):
        return {key: scrub(item) for key, item in value.items()}
    return value


def state(root: Path, spec: dict[str, Any]) -> dict[str, Any]:
    from scripts import lbfast_opencode as oc

    directory = root / spec["id"]
    if not directory.exists():
        return {"id": spec["id"], "state": "not_submitted", "automatic_restart": False}
    if directory.is_symlink():
        raise AgentError("Job directory identity differs")
    if oc.read_private(directory / "request.json", 20000) != oc.document(spec):
        raise AgentError("Job ID belongs to different input; preserve the original")
    value = json.loads(oc.read_private(directory / "status.json", 60000))
    if not isinstance(value, dict) or value.get("id") != spec["id"]:
        raise AgentError("Original job result identity differs")
    if value.get("state") not in TERMINAL:
        age = time.time() - float(value.get("updated_at", 0))
        if age > 60:
            value = {
                **value,
                "original_state": value.get("state"),
                "state": "unobserved",
                "warning": "Worker heartbeat is stale; preserve this job, do not resubmit",
            }
    return scrub(value)


def operate(target: Any, action: str) -> dict[str, Any]:
    from scripts import lbfast_opencode as oc
    from scripts.lbfast_opencode_deepseek import server_defaults

    if (
        action not in RECIPES
        or target.repo != oc.CONTROL
        or target.workspace_name != "local-bridge"
    ):
        raise AgentError("OpenCode jobs require the fixed control workspace")
    spec = specification(target.repo)
    root = oc.ROOT / "home/.local/state/opencode-bridge-jobs"
    if action == "opencode-job-status":
        return state(root, spec)
    target.require_clean()
    target.require_branch()
    oc.private_directory(root)
    directory = root / spec["id"]
    if action == "opencode-job-stop":
        original = state(root, spec)
        if original["state"] == "not_submitted" or original["state"] in TERMINAL:
            return original
        if not os.path.lexists(directory / "stop"):
            oc.create_file(directory / "stop", b"operator-stop\n")
        return {**original, "stop_requested": True, "automatic_restart": False}
    if directory.exists() or directory.is_symlink():
        return {**state(root, spec), "replayed": True}
    if len(list(root.iterdir())) > 300:
        raise AgentError("Archive job history before creating additional jobs")
    for previous in root.iterdir():
        if not previous.is_dir() or previous.is_symlink():
            continue
        prior = json.loads(oc.read_private(previous / "status.json", 60000))
        if prior.get("state") not in TERMINAL:
            raise AgentError("An original managed job is still active or unresolved")
    lock_path = root / "active.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise AgentError("The container workspace already has a managed worker") from None
    finally:
        os.close(fd)
    item = oc.container_state()
    if (
        item is None
        or item["state"] != "running"
        or not oc.inspect_policy(item, oc.ROOT, deepseek=True)
    ):
        raise AgentError("OpenCode container isolation or running state differs")
    expected = oc.read_private(oc.ROOT / "image-id", 100).decode().strip()
    if item["image"] != expected:
        raise AgentError("OpenCode image identity differs")
    observed = server_defaults()
    if not observed["sessions_idle"] or observed["model"] != "deepseek/deepseek-v4-pro":
        raise AgentError("OpenCode has active sessions or different defaults")
    source_path = target.repo / "scripts/opencode_job_runner.py"
    if source_path.is_symlink() or source_path.stat().st_size > 100000:
        raise AgentError("Invalid fixed container job runner")
    source = source_path.read_text()
    oc.private_directory(directory)
    oc.create_file(directory / "request.json", oc.document(spec))
    oc.create_file(
        directory / "status.json",
        oc.document(
            {
                "id": spec["id"],
                "state": "dispatching",
                "updated_at": time.time(),
                "automatic_restart": False,
                "acceptance_passed": False,
            }
        ),
    )
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        oc.docker(
            "exec",
            "--detach",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--workdir",
            "/workspace",
            oc.NAME,
            "python3",
            "-c",
            source,
            spec["id"],
            timeout=15,
        )
    except Exception:  # noqa: BLE001 - dispatch may have happened; never resend
        return {
            "id": spec["id"],
            "state": "submission_unknown",
            "automatic_restart": False,
            "warning": "Inspect this original job; do not repeat the launch",
        }
    return {
        "id": spec["id"],
        "state": "submitted",
        "automatic_restart": False,
        "model": "deepseek/deepseek-v4-pro",
        "container": oc.NAME,
        "limits": {key: spec[key] for key in ("steps", "wall_seconds", "stall_seconds")},
        "hard_budget_enforced": False,
        "host_checkout_modified": False,
    }
