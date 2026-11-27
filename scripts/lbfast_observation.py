"""Best-effort daemon observations; this file never grants execution authority."""

from __future__ import annotations

import hashlib
import json
import marshal
import math
import os
import re
import stat
import sys
import tempfile
import time
import types
import uuid
from pathlib import Path
from typing import Any

from scripts.lbfast_base import RUNTIME_PATHS, git, redact_diagnostic

OBSERVATION_FILE = "lbfast-observation.json"
MAX_OBSERVATION_BYTES = 16 * 1024
PHASES = frozenset(
    {"startup", "polling", "executing", "publishing", "blocked", "idle", "reloading", "error"}
)


def _timestamp(value: Any) -> bool:
    return type(value) in (int, float) and 0 <= value < 2**63 and math.isfinite(value)


def _text(value: Any, limit: int = 200) -> bool:
    return isinstance(value, str) and len(value) <= limit


def _bounded_text(
    value: str, limit: int = 200, byte_limit: int = 600, *, tail: bool = False
) -> str:
    text = value[-limit:] if tail else value[:limit]
    while len(json.dumps(text, ensure_ascii=True).encode()) > byte_limit:
        width = len(text) // 2
        text = text[-width:] if tail and width else text[:width]
    return text


def _issue(value: Any) -> bool:
    return type(value) is int and 0 < value < 2**63


def _sha(value: Any, width: int = 40) -> bool:
    return isinstance(value, str) and re.fullmatch(rf"[0-9a-f]{{{width}}}", value) is not None


def validate_observation(value: Any) -> dict[str, Any]:
    """Validate the bounded, public projection without reading or changing host state."""
    fields = {
        "version",
        "instance",
        "started_at",
        "observed_at",
        "source",
        "phase",
        "last_poll_start",
        "last_poll_end",
        "current_issue",
        "last_result",
        "last_error",
    }
    if (
        not isinstance(value, dict)
        or set(value) != fields
        or type(value["version"]) is not int
        or value["version"] != 1
        or not _sha(value["instance"], 32)
        or not all(_timestamp(value[key]) for key in ("started_at", "observed_at"))
        or not isinstance(value["phase"], str)
        or value["phase"] not in PHASES
        or not all(
            value[key] is None or _timestamp(value[key])
            for key in ("last_poll_start", "last_poll_end")
        )
    ):
        raise ValueError("invalid daemon observation header")
    source = value["source"]
    if (
        not isinstance(source, dict)
        or set(source)
        != {"startup_checkout_head", "loaded_head", "loaded_code_fingerprint", "fingerprint_kind"}
        or source["loaded_head"] is not None
        or source["fingerprint_kind"] != "python-code-v1"
        or not (source["startup_checkout_head"] is None or _sha(source["startup_checkout_head"]))
        or not (
            source["loaded_code_fingerprint"] is None or _sha(source["loaded_code_fingerprint"], 64)
        )
    ):
        raise ValueError("invalid daemon source observation")
    current = value["current_issue"]
    if current is not None and (
        not isinstance(current, dict)
        or set(current) != {"number", "operation", "workspace", "worker", "started_at"}
        or not _issue(current["number"])
        or not _timestamp(current["started_at"])
        or not all(
            current[key] is None or _text(current[key])
            for key in ("operation", "workspace", "worker")
        )
    ):
        raise ValueError("invalid current Issue observation")
    result = value["last_result"]
    if result is not None:
        required = {"issue", "publication", "observed_at"}
        optional = {
            "operation",
            "workspace",
            "ok",
            "head",
            "parent",
            "recovery_pending",
            "coordination_error",
        }
        if (
            not isinstance(result, dict)
            or not required <= set(result) <= required | optional
            or not _issue(result["issue"])
            or not isinstance(result["publication"], str)
            or result["publication"] not in {"pending", "published", "unknown"}
            or not _timestamp(result["observed_at"])
            or not all(_text(result[key]) for key in ("operation", "workspace") if key in result)
            or not all(
                type(result[key]) is bool for key in ("ok", "recovery_pending") if key in result
            )
            or not all(_sha(result[key]) for key in ("head", "parent") if key in result)
            or ("coordination_error" in result and not _text(result["coordination_error"], 1000))
        ):
            raise ValueError("invalid result observation")
    error = value["last_error"]
    if error is not None and (
        not isinstance(error, dict)
        or set(error) != {"stage", "issue", "type", "message", "observed_at"}
        or not all(_text(error[key]) for key in ("stage", "type"))
        or not _text(error["message"], 1000)
        or not (error["issue"] is None or _issue(error["issue"]))
        or not _timestamp(error["observed_at"])
    ):
        raise ValueError("invalid error observation")
    if len(json.dumps(value, ensure_ascii=True).encode()) > MAX_OBSERVATION_BYTES:
        raise ValueError("daemon observation is too large")
    return value


def read_observation(repo: Path) -> dict[str, Any] | None:
    """Read one atomic snapshot; missing is unknown, malformed/unreadable raises."""
    path = repo / ".git" / OBSERVATION_FILE
    if not stat.S_ISDIR(path.parent.lstat().st_mode):
        raise ValueError("observation directory must be a regular directory")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("daemon observation must be a regular file")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(MAX_OBSERVATION_BYTES + 1)
        if len(raw) > MAX_OBSERVATION_BYTES:
            raise ValueError("daemon observation is too large")
        return validate_observation(json.loads(raw))
    finally:
        os.close(fd)


def _loaded_code_fingerprint() -> str | None:
    digest = hashlib.sha256()
    found = False
    for relative in sorted(RUNTIME_PATHS):
        module = sys.modules.get(relative.removesuffix(".py").replace("/", "."))
        if module is None:
            continue
        for name, item in sorted(vars(module).items()):
            candidates = {name: item}
            if isinstance(item, type) and item.__module__ == module.__name__:
                candidates = {f"{name}.{key}": value for key, value in vars(item).items()}
            for key, candidate in sorted(candidates.items()):
                if isinstance(candidate, (staticmethod, classmethod)):
                    candidate = candidate.__func__
                if (
                    isinstance(candidate, types.FunctionType)
                    and candidate.__module__ == module.__name__
                ):
                    digest.update(f"{module.__name__}.{key}\0".encode())
                    digest.update(marshal.dumps(candidate.__code__))
                    found = True
    return digest.hexdigest() if found else None


def observation_warning(exc: Exception) -> None:
    """Even an unavailable logging sink must not break command execution."""
    try:
        print(
            json.dumps(
                {
                    "event": "LBFAST_OBSERVATION_ERROR",
                    "type": type(exc).__name__,
                    "error": redact_diagnostic(str(exc))[-1000:],
                }
            ),
            file=sys.stderr,
            flush=True,
        )
    except Exception:  # noqa: BLE001, S110
        pass


class Observation:
    def __init__(self, repo: Path) -> None:
        self.path = repo / ".git" / OBSERVATION_FILE
        started = time.time()
        try:
            head = git(
                repo, "--no-optional-locks", "rev-parse", "--verify", "HEAD", timeout=5
            ).stdout.strip()
            head = head if _sha(head) else None
        except Exception:  # noqa: BLE001
            head = None
        try:
            fingerprint = _loaded_code_fingerprint()
        except Exception:  # noqa: BLE001
            fingerprint = None
        self.state: dict[str, Any] = {
            "version": 1,
            "instance": uuid.uuid4().hex,
            "started_at": started,
            "observed_at": started,
            "source": {
                "startup_checkout_head": head,
                "loaded_head": None,
                "loaded_code_fingerprint": fingerprint,
                "fingerprint_kind": "python-code-v1",
            },
            "phase": "startup",
            "last_poll_start": None,
            "last_poll_end": None,
            "current_issue": None,
            "last_result": None,
            "last_error": None,
        }
        self.update()

    def update(self, **changes: Any) -> None:
        try:
            self.state.update(changes, observed_at=time.time())
            self._save()
        except Exception as exc:  # noqa: BLE001
            observation_warning(exc)

    def _save(self) -> None:
        value = validate_observation(self.state)
        if not stat.S_ISDIR(self.path.parent.lstat().st_mode):
            raise ValueError("observation directory must be a regular directory")
        try:
            existing = self.path.lstat()
        except FileNotFoundError:
            existing = None
        if existing is not None and not stat.S_ISREG(existing.st_mode):
            raise ValueError("daemon observation must be a regular file")
        fd, temporary = tempfile.mkstemp(prefix="lbfast-observation-", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w") as stream:
                stream.write(json.dumps(value, ensure_ascii=True, separators=(",", ":")) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            Path(temporary).unlink(missing_ok=True)

    def poll(self, starting: bool) -> None:
        phase = self.state["phase"]
        if starting and phase in {"startup", "idle"}:
            phase = "polling"
        elif not starting and phase == "polling":
            phase = "idle"
        self.update(
            phase=phase, **{"last_poll_start" if starting else "last_poll_end": time.time()}
        )

    def begin_issue(self, number: int) -> None:
        self.update(
            phase="executing",
            current_issue={
                "number": number,
                "operation": None,
                "workspace": None,
                "worker": None,
                "started_at": time.time(),
            },
        )

    def request(self, request: dict[str, Any]) -> None:
        if self.state["current_issue"] is None:
            return
        current = dict(self.state["current_issue"])
        for key, default in (("operation", None), ("workspace", "local-bridge"), ("worker", None)):
            value = request.get("op" if key == "operation" else key, default)
            current[key] = _bounded_text(value) if isinstance(value, str) else None
        self.update(current_issue=current)

    def result(self, number: int, result: dict[str, Any], publication: str) -> None:
        projected: dict[str, Any] = {
            "issue": number,
            "publication": publication,
            "observed_at": time.time(),
        }
        current = self.state["current_issue"] or {}
        for key in ("operation", "workspace"):
            value = result.get(key, current.get(key))
            if isinstance(value, str):
                projected[key] = _bounded_text(value)
        for key in ("ok", "recovery_pending"):
            if type(result.get(key)) is bool:
                projected[key] = result[key]
        for key in ("head", "parent"):
            if _sha(result.get(key)):
                projected[key] = result[key]
        if isinstance(result.get("coordination_error"), str):
            projected["coordination_error"] = _bounded_text(
                redact_diagnostic(result["coordination_error"]), 600, 2000, tail=True
            )
        details: dict[str, Any] = {}
        if isinstance(result.get("error"), str):
            details["last_error"] = {
                "stage": "command",
                "issue": number,
                "type": "CommandFailure",
                "message": _bounded_text(redact_diagnostic(result["error"]), 600, 2000, tail=True),
                "observed_at": time.time(),
            }
        if current:
            current = dict(current)
            for key in ("operation", "workspace"):
                if key in projected:
                    current[key] = projected[key]
            details["current_issue"] = current
        self.update(
            **details,
            last_result=projected,
            phase="blocked" if result.get("recovery_pending") is True else "publishing",
        )

    def error(self, stage: str, exc: Exception) -> None:
        current = self.state["current_issue"] or {}
        self.update(
            phase="error",
            last_error={
                "stage": stage[:200],
                "issue": current.get("number"),
                "type": type(exc).__name__[:200],
                "message": _bounded_text(redact_diagnostic(str(exc)), 600, 2000, tail=True),
                "observed_at": time.time(),
            },
        )
