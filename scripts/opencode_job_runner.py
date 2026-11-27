"""Container-only watchdog around upstream opencode run; not a model/tool loop."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import selectors
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

MODEL = "deepseek/deepseek-v4-pro"
AGENT = "bridge-build"
TERMINAL = {
    "finished",
    "failed",
    "stalled",
    "time_limit",
    "step_limit",
    "repeated_tool",
    "stopped",
    "blocked",
    "output_limit",
}
MAX_CAPTURE = 8 * 1024 * 1024


def validate(value: Any) -> dict[str, Any]:
    required = {
        "version",
        "id",
        "prompt",
        "edit_paths",
        "tests",
        "session",
        "steps",
        "wall_seconds",
        "stall_seconds",
    }
    if (
        not isinstance(value, dict)
        or set(value) != required
        or type(value["version"]) is not int
        or value["version"] != 1
    ):
        raise ValueError("Invalid job specification")
    if (
        not isinstance(value["id"], str)
        or re.fullmatch(r"[a-z][a-z0-9-]{0,63}", value["id"]) is None
    ):
        raise ValueError("Invalid job identity")
    if (
        not isinstance(value["prompt"], str)
        or not value["prompt"].strip()
        or len(value["prompt"].encode()) > 8000
    ):
        raise ValueError("Invalid job objective")
    for key in ("edit_paths", "tests"):
        paths = value[key]
        if (
            not isinstance(paths, list)
            or not 1 <= len(paths) <= 8
            or any(not isinstance(p, str) for p in paths)
            or len(set(paths)) != len(paths)
        ):
            raise ValueError("Invalid job paths")
        for name in paths:
            if re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_/.-]{0,239}\.py", name) is None:
                raise ValueError("Use explicit Python source/test paths")
            if any(part.startswith(".") or not part for part in name.split("/")):
                raise ValueError("Hidden or traversing job paths are forbidden")
            if key == "tests" and not name.startswith("tests/"):
                raise ValueError("Verification paths must be under tests")
    session = value["session"]
    if session is not None and (
        not isinstance(session, str) or re.fullmatch(r"ses_[A-Za-z0-9]{1,96}", session) is None
    ):
        raise ValueError("Invalid native session identity")
    for key, low, high in (
        ("steps", 1, 48),
        ("wall_seconds", 60, 3600),
        ("stall_seconds", 30, 600),
    ):
        if type(value[key]) is not int or not low <= value[key] <= high:
            raise ValueError("Invalid job activity limit")
    if value["stall_seconds"] > value["wall_seconds"]:
        raise ValueError("Stall limit exceeds wall limit")
    return value


def configuration(spec: dict[str, Any]) -> dict[str, Any]:
    edits = {"*": "deny"}
    for name in spec["edit_paths"]:
        edits[name] = edits["/workspace/" + name] = "allow"
    permission = {
        "*": "deny",
        "read": "allow",
        "glob": "allow",
        "grep": "allow",
        "list": "allow",
        "edit": edits,
        "bash": "allow",
        "todowrite": "allow",
        "todoread": "allow",
        "doom_loop": "deny",
        "external_directory": "deny",
        "question": "deny",
        "task": "deny",
        "plan_enter": "deny",
        "plan_exit": "deny",
    }
    return {
        "model": MODEL,
        "small_model": MODEL,
        "default_agent": AGENT,
        "autoupdate": False,
        "share": "disabled",
        "enabled_providers": ["deepseek"],
        "provider": {"deepseek": {"options": {"timeout": 180000}}},
        "agent": {
            AGENT: {
                "description": "Bounded container-local development",
                "mode": "primary",
                "model": MODEL,
                "steps": spec["steps"],
                "permission": permission,
                "prompt": "Work only in /workspace on the stated objective. Run tests and fix ordinary failures. Do not read credentials or administer services. No subagents, git push or host operations. Do not modify files outside the permitted task. If blocked, explain the concrete blocker. Stop with test evidence and a reviewable diff, not a request for routine permission.",
            }
        },
    }


def atomic(path: Path, value: Any) -> None:
    payload = json.dumps(value, ensure_ascii=True, allow_nan=False).encode()
    fd, temporary = tempfile.mkstemp(prefix=".pending-", dir=path.parent)
    with os.fdopen(fd, "wb") as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def redactor() -> Any:
    """Known credentials stay in-container and are scrubbed before result persistence."""
    secrets = [os.environ.get("OPENCODE_SERVER_PASSWORD", "")]
    path = Path.home() / ".local/share/opencode/auth.json"
    if path.exists():
        auth = json.loads(path.read_text())
        for item in auth.values():
            if isinstance(item, dict):
                secrets.extend(item.get(key, "") for key in ("key", "access", "refresh", "token"))
    secrets = [value for value in secrets if isinstance(value, str) and value]

    def clean(value: str) -> str:
        for secret in secrets:
            value = value.replace(secret, "[REDACTED]")
        return re.sub(r"(?i)(bearer\s+|api[_-]?key\s*[:=]\s*)[^\s\"']+", r"\1[REDACTED]", value)

    return clean


def captured(argv: list[str], cwd: Path, env: dict[str, str], timeout: int = 120) -> dict[str, Any]:
    """Fixed verification/inspection commands with owned group and returned tail."""
    with tempfile.TemporaryFile() as output:
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        expired = False
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            expired = True
        finally:
            terminate(proc)
        size = output.tell()
        output.seek(max(0, size - 16000))
        text = output.read(16000).decode("utf-8", errors="replace")
    return {
        "returncode": proc.returncode,
        "timed_out": expired,
        "output": text,
        "output_truncated": size > 16000,
    }


def terminate(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait(timeout=2)


def supervise(
    argv: list[str],
    spec: dict[str, Any],
    env: dict[str, str],
    cwd: Path,
    stop: Path,
    save: Any,
    clean: Any,
) -> dict[str, Any]:
    """Inspect telemetry and enforce stops; OpenCode owns all model/tool turns."""
    state = {
        "state": "running",
        "session": spec["session"],
        "steps_seen": 0,
        "tools_seen": 0,
        "events": [],
        "last_text": "",
        "provider_error": False,
    }
    begin = progress = heartbeat = time.monotonic()
    total = 0
    buffers: dict[int, bytes] = {}
    last_tool = None
    repeats = 0
    proc = subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    selector = selectors.DefaultSelector()
    try:
        proc.stdin.write(spec["prompt"].encode())
        proc.stdin.close()
        for stream in (proc.stdout, proc.stderr):
            os.set_blocking(stream.fileno(), False)
            selector.register(stream, selectors.EVENT_READ)
            buffers[stream.fileno()] = b""
        save(state)
        while True:
            now = time.monotonic()
            reason = (
                "stopped"
                if stop.exists()
                else "time_limit"
                if now - begin >= spec["wall_seconds"]
                else "stalled"
                if now - progress >= spec["stall_seconds"]
                else None
            )
            if reason:
                state["state"] = reason
                break
            if now - heartbeat >= 5:
                save(state)
                heartbeat = now
            for key, _mask in selector.select(timeout=0.2):
                stream = key.fileobj
                chunk = os.read(stream.fileno(), 65536)
                if not chunk:
                    selector.unregister(stream)
                    continue
                total += len(chunk)
                if total > MAX_CAPTURE:
                    state["state"] = "output_limit"
                    break
                if stream is proc.stderr:
                    continue
                data = buffers[stream.fileno()] + chunk
                if len(data) > 1024 * 1024:
                    state["state"] = "output_limit"
                    break
                lines = data.split(b"\n")
                buffers[stream.fileno()] = lines.pop()
                for line in lines:
                    try:
                        event = json.loads(line)
                    except (ValueError, UnicodeError):
                        continue
                    if not isinstance(event, dict):
                        continue
                    sid = event.get("sessionID")
                    if isinstance(sid, str) and re.fullmatch(r"ses_[A-Za-z0-9]{1,96}", sid):
                        state["session"] = sid
                    kind, part = event.get("type"), event.get("part", {})
                    if not isinstance(part, dict):
                        continue
                    if kind == "step_start":
                        state["steps_seen"] += 1
                        if state["steps_seen"] > spec["steps"]:
                            state["state"] = "step_limit"
                    elif kind == "tool_use":
                        detail = part.get("state", {})
                        if not isinstance(detail, dict):
                            continue
                        signature = hashlib.sha256(
                            json.dumps(
                                [part.get("tool"), detail.get("input")], sort_keys=True
                            ).encode()
                        ).hexdigest()
                        repeats = repeats + 1 if signature == last_tool else 1
                        last_tool = signature
                        state["tools_seen"] += 1
                        public = {
                            "tool": part.get("tool"),
                            "status": detail.get("status"),
                            "input": clean(json.dumps(detail.get("input"), ensure_ascii=True))[
                                :800
                            ],
                            "output": clean(str(detail.get("output", detail.get("error", ""))))[
                                -2000:
                            ],
                        }
                        state["events"] = (state["events"] + [public])[-4:]
                        if repeats >= 3:
                            state["state"] = "repeated_tool"
                        else:
                            progress = now
                    elif kind == "text":
                        text = part.get("text", "")
                        if isinstance(text, str) and text.strip():
                            safe = clean(text)[-4000:]
                            if safe != state["last_text"]:
                                progress = now
                            state["last_text"] = safe
                    elif kind == "error":
                        state["provider_error"] = True
                        state["state"] = "failed"
                    save(state)
            if state["state"] != "running":
                break
            if proc.poll() is not None:
                if selector.get_map():
                    continue
                state["state"] = (
                    "finished" if proc.returncode == 0 and not state["provider_error"] else "failed"
                )
                break
        state["elapsed_seconds"] = round(time.monotonic() - begin, 2)
    finally:
        terminate(proc)
        selector.close()
        for stream in (proc.stdout, proc.stderr):
            stream.close()
    state["returncode"] = proc.returncode
    return state


def run_job(directory: Path, spec: dict[str, Any]) -> dict[str, Any]:
    spec = validate(spec)
    cwd = Path("/workspace")
    clean = redactor()
    env = dict(os.environ)
    env.pop("OPENCODE_SERVER_PASSWORD", None)
    env.pop("OPENCODE_SERVER_USERNAME", None)
    env["OPENCODE_CONFIG_CONTENT"] = json.dumps(configuration(spec))
    env["OPENCODE_PURE"] = "true"
    env["PYTHONPATH"] = "/workspace/src:/workspace"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["PIP_NO_INPUT"] = "1"
    state_path = directory / "status.json"
    created = time.time()

    def save(state):
        atomic(
            state_path,
            {
                **state,
                "id": spec["id"],
                "updated_at": time.time(),
                "created_at": created,
                "limits": {key: spec[key] for key in ("steps", "wall_seconds", "stall_seconds")},
                "hard_budget_enforced": False,
                "automatic_restart": False,
            },
        )

    effective = captured(["opencode", "debug", "config"], cwd, env, timeout=30)
    if effective["returncode"] != 0 or effective["output_truncated"]:
        save(
            {
                "state": "blocked",
                "error": "Effective job config refused",
                "diagnostic": clean(effective["output"])[-2000:],
            }
        )
        return {"state": "blocked"}
    config = json.loads(effective["output"])
    agent = config.get("agent", {}).get(AGENT, {})
    if (
        agent.get("steps") != spec["steps"]
        or agent.get("permission", {}).get("doom_loop") != "deny"
    ):
        raise ValueError("Native loop safeguards were not loaded")
    baseline = captured(["git", "--no-optional-locks", "rev-parse", "HEAD"], cwd, env, 10)
    base = baseline["output"].strip()
    if baseline["returncode"] or re.fullmatch(r"[0-9a-f]{40}", base) is None:
        raise ValueError("Workspace baseline unavailable")
    initial = captured(["git", "--no-optional-locks", "status", "--porcelain"], cwd, env, 10)
    if spec["session"] is None and (initial["returncode"] or initial["output"].strip()):
        raise ValueError("Existing workspace changes require review or explicit continuation")
    argv = [
        "opencode",
        "run",
        "--format",
        "json",
        "--thinking=false",
        "--model",
        MODEL,
        "--agent",
        AGENT,
        "--title",
        "Bridge job " + spec["id"],
    ]
    if spec["session"] is not None:
        argv += ["--session", spec["session"]]
    state = supervise(argv, spec, env, cwd, directory / "stop", save, clean)
    state["baseline"] = base
    state["acceptance_passed"] = False
    if state["state"] == "finished":
        state["state"] = "verifying"
        save(state)
        checks = []
        for name, command in (
            ("pytest", ["python3", "-m", "pytest", "-q", *spec["tests"]]),
            ("ruff-check", ["ruff", "check", *spec["edit_paths"]]),
            ("ruff-format", ["ruff", "format", "--check", *spec["edit_paths"]]),
        ):
            result = captured(command, cwd, env, 120)
            result["output"] = clean(result["output"])[-3000:]
            checks.append({"check": name, **result})
        state["checks"] = checks
        state["acceptance_passed"] = all(
            item["returncode"] == 0 and not item["timed_out"] and not item["output_truncated"]
            for item in checks
        )
        state["state"] = "finished"
    diff = captured(
        [
            "git",
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            base,
            "--",
            *spec["edit_paths"],
        ],
        cwd,
        env,
        10,
    )
    state["diff"] = clean(diff["output"])[-12000:]
    state["diff_truncated"] = diff["output_truncated"] or len(diff["output"]) > 12000
    state["has_diff"] = bool(state["diff"].strip())
    changed = captured(
        [
            "git",
            "--no-optional-locks",
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            "--name-only",
            base,
        ],
        cwd,
        env,
        10,
    )
    untracked = captured(
        ["git", "--no-optional-locks", "ls-files", "--others", "--exclude-standard"], cwd, env, 10
    )
    names = sorted(set(changed["output"].splitlines() + untracked["output"].splitlines()))
    state["changed_paths"] = names[:32]
    state["scope_ok"] = (
        not changed["returncode"]
        and not untracked["returncode"]
        and not changed["output_truncated"]
        and not untracked["output_truncated"]
        and all(name in spec["edit_paths"] for name in names)
    )
    state["acceptance_passed"] = bool(state["acceptance_passed"] and state["scope_ok"])
    state["interpretation"] = (
        "Checks executed in-container. A finished process alone is not proof the objective is met. Review the diff; nothing was integrated into the host checkout."
    )
    save(state)
    return state


def main() -> None:
    os.umask(0o077)
    name = sys.argv[1]
    if re.fullmatch(r"[a-z][a-z0-9-]{0,63}", name) is None:
        raise SystemExit(2)
    root = Path.home() / ".local/state/opencode-bridge-jobs"
    directory = root / name
    fd = os.open(root / "active.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if (directory / "started").exists():
            return
        with (directory / "started").open("x") as stream:
            stream.write("one-attempt\n")
            stream.flush()
            os.fsync(stream.fileno())
        request = json.loads((directory / "request.json").read_text())
        try:
            run_job(directory, request)
        except Exception as exc:  # noqa: BLE001 - fixed error, no provider logs or secrets
            atomic(
                directory / "status.json",
                {
                    "id": name,
                    "state": "blocked",
                    "updated_at": time.time(),
                    "error": "Job setup or verification failed; preserve original state. No automatic retry.",
                    "error_type": type(exc).__name__,
                    "automatic_restart": False,
                    "acceptance_passed": False,
                },
            )
    except BlockingIOError:
        atomic(
            directory / "status.json",
            {"id": name, "state": "blocked", "error": "Another managed job owns this workspace"},
        )
    finally:
        os.close(fd)


if __name__ == "__main__":
    main()
