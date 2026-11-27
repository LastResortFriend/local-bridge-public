"""Operator prompt outbox. Only the existing LBFAST daemon calls DeepSeek.

No key read, code execution or automatic retry of an uncertain Issue POST.
The private durable outbox precedes effects; unknown submissions are searched
under the same identity. The native autonomous driver is a separate N1 gate.
"""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import sqlite3
import stat
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

WORKSPACES = (
    "local-bridge",
    "local-bridge-builder-a",
    "local-bridge-builder-b",
    "local-bridge-builder-c",
    "local-bridge-bottlenecks",
)
MAX_BODY = 32768
MAX_ROWS = 1000
MAX_PENDING = 8
IDENTITY = re.compile(r"[0-9a-f]{32}")
SHA = re.compile(r"[0-9a-f]{40}")
PATH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]{0,239}")


class ConsoleError(ValueError):
    """Fixed safe error, never raw upstream details."""


def invalid_json():
    raise ConsoleError("Invalid JSON number")


def strict_json(raw: str | bytes) -> Any:
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ConsoleError("Duplicate JSON fields are not allowed")
            result[key] = value
        return result

    def parse_float(text: str) -> float:
        number = float(text)
        if not math.isfinite(number):
            raise ConsoleError("Invalid JSON number")
        return number

    try:
        return json.loads(
            raw,
            object_pairs_hook=pairs,
            parse_constant=lambda _v: invalid_json(),
            parse_float=parse_float,
        )
    except (ValueError, UnicodeError, RecursionError):
        raise ConsoleError("Invalid JSON document") from None


def encoded(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def validate_submission(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != {
        "id",
        "workspace",
        "profile",
        "prompt",
        "excerpts",
    }:
        raise ConsoleError("Expected only id, workspace, profile, prompt and excerpts")
    if not isinstance(value["id"], str) or IDENTITY.fullmatch(value["id"]) is None:
        raise ConsoleError("Invalid request identity")
    if value["workspace"] not in WORKSPACES:
        raise ConsoleError("Select a registered Local Bridge workspace")
    if value["profile"] not in ("flash", "pro"):
        raise ConsoleError("Select Flash or Pro")
    prompt = value["prompt"]
    try:
        size = len(prompt.encode("utf-8")) if isinstance(prompt, str) else 0
    except UnicodeError:
        raise ConsoleError("Prompt contains invalid Unicode") from None
    if not isinstance(prompt, str) or not prompt.strip() or size > 8000:
        raise ConsoleError("Prompt must contain 1 to 8000 UTF-8 bytes")
    if any(ord(c) < 32 and c not in "\n\r\t" for c in prompt):
        raise ConsoleError("Prompt contains unsupported control characters")
    excerpts = value["excerpts"]
    if not isinstance(excerpts, list) or not 1 <= len(excerpts) <= 8:
        raise ConsoleError("Select 1 to 8 committed source excerpts")
    seen = set()
    for excerpt in excerpts:
        if not isinstance(excerpt, dict) or set(excerpt) != {"path", "start_line", "end_line"}:
            raise ConsoleError("Invalid source excerpt fields")
        path = excerpt["path"]
        if not isinstance(path, str) or PATH.fullmatch(path) is None:
            raise ConsoleError("Use a relative tracked source path")
        if any(part in ("", ".", "..") or part.startswith(".") for part in path.split("/")):
            raise ConsoleError("Hidden or traversing paths are not allowed")
        lo, hi = excerpt["start_line"], excerpt["end_line"]
        if (
            type(lo) is not int
            or type(hi) is not int
            or not 1 <= lo <= hi <= 100000
            or hi - lo >= 4000
        ):
            raise ConsoleError("Invalid excerpt line range")
        identity = (path, lo, hi)
        if identity in seen:
            raise ConsoleError("Duplicate excerpt")
        seen.add(identity)
    return strict_json(encoded(value))


def bounded_text(value: Any, limit: int = 32768) -> str:
    if not isinstance(value, str):
        return ""
    from scripts.lbfast_base import redact_diagnostic

    return redact_diagnostic(value).encode("utf-8")[:limit].decode("utf-8", errors="ignore")


def open_store(directory: Path) -> tuple[sqlite3.Connection, int]:
    """Private regular state files; one dashboard process owns the outbox."""
    if not directory.is_absolute():
        raise ConsoleError("Console state path must be absolute")
    for parent in reversed((directory, *directory.parents)):
        if not parent.exists():
            parent.mkdir(mode=0o700)
        if parent.is_symlink() or not parent.is_dir():
            raise ConsoleError("Console state requires ordinary directories")
    info = directory.stat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise ConsoleError("Console state directory must be private to its owner")
    lock = None
    try:
        for name in ("console.lock", "prompts.sqlite3"):
            fd = os.open(
                directory / name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600
            )
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600
            ):
                os.close(fd)
                raise ConsoleError("Console state file is not private and regular")
            if name.endswith("lock"):
                lock = fd
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                os.close(fd)
        for suffix in ("-journal", "-wal", "-shm"):
            path = directory / ("prompts.sqlite3" + suffix)
            if os.path.lexists(path):
                info = path.lstat()
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.getuid()
                    or info.st_nlink != 1
                    or stat.S_IMODE(info.st_mode) & 0o077
                ):
                    raise ConsoleError("Console database sidecar is unsafe")
        return sqlite3.connect(
            directory / "prompts.sqlite3", check_same_thread=False, isolation_level=None
        ), lock
    except BaseException:
        if lock is not None:
            os.close(lock)
        raise


class PromptConsole:
    """Durable bounded outbox. HTTP never waits for GitHub or a provider."""

    def __init__(self, db: sqlite3.Connection, adapter: Any):
        self.db, self.adapter = db, adapter
        self.lock = threading.RLock()
        self.token = secrets.token_urlsafe(32)
        self.stop = threading.Event()
        self.thread = None
        self.worker_error = None
        self.options: dict[str, Any] = {
            "available": False,
            "error": "Waiting for local configuration",
        }
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA busy_timeout=1000")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS prompts (id TEXT PRIMARY KEY, digest TEXT NOT NULL, input TEXT NOT NULL, command TEXT, state TEXT NOT NULL, issue INTEGER, result TEXT, created REAL NOT NULL, checked REAL NOT NULL DEFAULT 0)"
        )
        self.db.execute("UPDATE prompts SET state='submission_unknown' WHERE state='sending'")
        self.db.execute("UPDATE prompts SET state='queued' WHERE state='preparing'")

    def _set(self, key: str, **fields: Any) -> None:
        if not set(fields) <= {"command", "state", "issue", "result", "checked"}:
            raise ConsoleError("Invalid outbox state update")
        with self.lock:
            self.db.execute(
                "UPDATE prompts SET " + ",".join(f"{field}=?" for field in fields) + " WHERE id=?",
                (*fields.values(), key),
            )

    def submit(self, value: Any) -> dict[str, Any]:
        value = validate_submission(value)
        self.adapter.validate_prompt(value["prompt"])
        raw = encoded(value)
        digest = hashlib.sha256(raw.encode()).hexdigest()
        with self.lock:
            row = self.db.execute("SELECT * FROM prompts WHERE id=?", (value["id"],)).fetchone()
            if row:
                if row["digest"] != digest:
                    raise ConsoleError("Request identity was already used for different input")
                return {"id": row["id"], "state": row["state"], "duplicate": True}
            if self.db.execute("SELECT count(*) FROM prompts").fetchone()[0] >= MAX_ROWS:
                raise ConsoleError(
                    "Console history is full; preserve and archive it before more submissions"
                )
            pending = self.db.execute(
                "SELECT count(*) FROM prompts WHERE state NOT IN ('completed','incomplete','refused','unknown')"
            ).fetchone()[0]
            if pending >= MAX_PENDING:
                raise ConsoleError("Console queue is full; reconcile existing requests first")
            self.db.execute(
                "INSERT INTO prompts(id,digest,input,state,created) VALUES(?,?,?,'queued',?)",
                (value["id"], digest, raw, time.time()),
            )
        return {"id": value["id"], "state": "queued", "duplicate": False}

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            records = []
            for row in self.db.execute("SELECT * FROM prompts ORDER BY created DESC LIMIT 20"):
                value = strict_json(row["input"])
                records.append(
                    {
                        **value,
                        "state": row["state"],
                        "created": row["created"],
                        "issue": row["issue"],
                        "head": strict_json(row["command"])["head"] if row["command"] else None,
                        "result": strict_json(row["result"]) if row["result"] else None,
                    }
                )
            total = len(records)
            while records and len(encoded(records).encode()) > 900000:
                records.pop()
            return {
                "csrf": self.token,
                "mode": "consultation-only",
                "native_execution": False,
                "options": self.options.copy(),
                "requests": records,
                "manual_gpt": True,
                "history_omitted": total - len(records),
                "worker_error": self.worker_error,
            }

    def tick(self) -> None:
        try:
            options = self.adapter.describe()
        except Exception:  # noqa: BLE001 - observation failure cannot expose upstream details
            options = {"available": False, "error": "Local configuration is unavailable"}
        with self.lock:
            self.options = options
            row = self.db.execute(
                "SELECT * FROM prompts WHERE state IN ('queued','submitted','submission_unknown') AND checked<=? ORDER BY checked,created LIMIT 1",
                (time.time() - 10,),
            ).fetchone()
            if row is None:
                return
            row = dict(row)
            self._set(row["id"], checked=time.time())
        key = row["id"]
        if row["state"] == "queued":
            self._set(key, state="preparing")
            try:
                command = self.adapter.prepare(strict_json(row["input"]))
            except Exception:  # noqa: BLE001 - no submission occurred; fixed preflight refusal
                self._set(
                    key,
                    state="refused",
                    result=encoded(
                        {
                            "error": "Preflight refused: check enabled profile, clean workspace, source paths/ranges and per-call capacity. No Issue was submitted."
                        }
                    ),
                )
                return
            if self.stop.is_set():
                self._set(key, state="queued")
                return
            self._set(key, state="sending", command=encoded(command))
            try:
                number = self.adapter.create(key, command)
                if type(number) is not int or not 1 <= number < 2**63:
                    raise ConsoleError("Invalid Issue receipt")
            except Exception:  # noqa: BLE001 - possible remote effect must remain unknown
                self._set(
                    key,
                    state="submission_unknown",
                    result=encoded(
                        {
                            "error": "Issue submission outcome unknown. Searching for the original; do not resend."
                        }
                    ),
                )
                return
            self._set(key, state="submitted", issue=number)
            return
        command = strict_json(row["command"])
        if row["state"] == "submission_unknown":
            number = self.adapter.find(key, command)
            if number is not None:
                self._set(key, issue=number, state="submitted", result=None)
            return
        result = self.adapter.result(row["issue"], command)
        if result is not None:
            self._set(key, state=result.pop("state"), result=encoded(result))

    def _run(self) -> None:
        while not self.stop.is_set():
            try:
                self.tick()
                self.worker_error = None
            except Exception:  # noqa: BLE001 - worker boundary retains original durable identities
                self.worker_error = (
                    "Mailbox observation or local state unavailable; original requests retained"
                )
            self.stop.wait(2)

    def start(self) -> None:
        self.thread = threading.Thread(target=self._run, name="prompt-outbox", daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.stop.set()
        if self.thread is not None:
            self.thread.join(timeout=25)


class BridgePromptAdapter:
    """Fixed mailbox adapter, never a second paid client or a code executor."""

    title_prefix = "LBFAST dashboard prompt "

    def __init__(self, repo: Path, mailbox: str):
        self.repo = repo
        self.mailbox = mailbox

    def validate_prompt(self, prompt: str) -> None:
        from scripts.lbfast_base import redact_diagnostic

        if redact_diagnostic(prompt) != prompt:
            raise ConsoleError("Remove recognized credentials before sending or saving this prompt")

    def describe(self) -> dict[str, Any]:
        from scripts.lbfast_advisor import load_advisor_config
        from scripts.lbfast_workspaces import load_workspace_registry

        config = load_advisor_config(self.repo / "config/advisors.json")
        registry = load_workspace_registry(
            self.repo / "config/workspaces.json", project_root=self.repo.parent
        )
        return {
            "available": config["enabled"],
            "github_repo": self.mailbox,
            "branch": registry["local-bridge"].branch,
            "profiles": [p for p in ("flash", "pro") if p in config["profiles"]],
            "workspaces": [
                name
                for name in WORKSPACES
                if name in registry and registry[name].github_repo == self.mailbox
            ],
            "limits": config["limits"],
            "error": None
            if config["enabled"]
            else "DeepSeek is disabled in the control configuration",
        }

    def prepare(self, value: dict[str, Any]) -> dict[str, Any]:
        from scripts.lbfast_advisor import load_advisor_config, prepare_consultation
        from scripts.lbfast_dashboard_github import read_command
        from scripts.lbfast_workspaces import load_workspace_registry

        self.validate_prompt(value["prompt"])
        registry = load_workspace_registry(
            self.repo / "config/workspaces.json", project_root=self.repo.parent
        )
        spec = registry[value["workspace"]]
        if spec.github_repo != self.mailbox or spec.repo.is_symlink():
            raise ConsoleError("Workspace is not in the fixed command mailbox")
        config = load_advisor_config(self.repo / "config/advisors.json")
        if not config["enabled"]:
            raise ConsoleError("Advisor is disabled")

        def git(*args):
            return read_command(
                [
                    "git",
                    "--no-optional-locks",
                    "-c",
                    "core.fsmonitor=false",
                    "-c",
                    "core.untrackedCache=false",
                    *args,
                ],
                cwd=spec.repo,
                timeout=3,
                limit=65536,
            ).strip()

        head = git("rev-parse", "HEAD")
        if (
            SHA.fullmatch(head) is None
            or git("branch", "--show-current") != spec.branch
            or git("status", "--porcelain")
        ):
            raise ConsoleError("Workspace identity is not clean and current")
        command = {
            "version": 3,
            "op": "consult",
            "workspace": spec.name,
            "worker": "operator.dashboard",
            "run": "dashboard-" + value["id"],
            "head": head,
            "profile": value["profile"],
            "objective": value["prompt"],
            "excerpts": value["excerpts"],
        }
        prepare_consultation(spec.repo, command, config)
        if git("rev-parse", "HEAD") != head:
            raise ConsoleError("Workspace changed during prompt preparation")
        return command

    def _api(self, endpoint: str, *, data: Any = None, projection: str | None = None) -> Any:
        from scripts.lbfast_base import run

        args = [
            "gh",
            "api",
            "--hostname",
            "github.com",
            "--method",
            "POST" if data is not None else "GET",
            endpoint,
        ]
        if data is not None:
            args += ["--input", "-"]
        if projection is not None:
            args += ["--jq", projection]
        raw = run(
            args, cwd=self.repo, input_text=encoded(data) if data is not None else None, timeout=20
        ).stdout
        if len(raw.encode()) > 1024 * 1024:
            raise ConsoleError("Mailbox response exceeded its bound")
        return strict_json(raw)

    def create(self, key: str, command: dict[str, Any]) -> int:
        value = self._api(
            f"repos/{self.mailbox}/issues",
            data={"title": self.title_prefix + key, "body": encoded(command)},
        )
        return value["number"]

    def find(self, key: str, command: dict[str, Any]) -> int | None:
        query = urlencode({"q": f"repo:{self.mailbox} is:issue in:title {key}", "per_page": 10})
        result = self._api("search/issues?" + query)
        items = result.get("items", [])
        if result.get("total_count") != 1 or len(items) != 1:
            return None
        item = items[0]
        if (
            item.get("title") != self.title_prefix + key
            or strict_json(item.get("body", "")) != command
        ):
            return None
        number = item.get("number")
        return number if type(number) is int and 1 <= number < 2**63 else None

    def result(self, number: int, command: dict[str, Any]) -> dict[str, Any] | None:
        metadata = self._api(
            f"repos/{self.mailbox}/issues/{number}", projection="{comments:.comments}"
        )
        count = metadata.get("comments")
        if type(count) is not int or not 0 < count <= 10000:
            return None
        page = (count + 99) // 100
        comments = self._api(
            f"repos/{self.mailbox}/issues/{number}/comments?per_page=100&page={page}",
            projection=(
                "[.[] | select((.user.login | ascii_downcase) == "
                + json.dumps(self.mailbox.split("/")[0].lower())
                + ' and (.body | startswith("LBFAST RESULT")))] | .[-1:] | map({body:.body})'
            ),
        )
        if not comments:
            return None
        return project_result(comments[-1].get("body"), number, command)


def project_result(body: Any, number: int, command: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(body, str) or len(body.encode()) > 60000:
        return None
    match = re.fullmatch(r"LBFAST RESULT\s*```json\n(.*)\n```\s*", body, re.DOTALL)
    if not match:
        return None
    result = strict_json(match[1])
    if (
        not isinstance(result, dict)
        or type(result.get("issue")) is not int
        or result.get("issue") != number
        or result.get("operation") != "consult"
        or result.get("workspace") != command["workspace"]
        or type(result.get("ok")) is not bool
    ):
        return None
    if result.get("consultation_pending") or result.get("result_truncated"):
        return None
    outcome = result.get("outcome", "refused")
    if outcome not in {"completed", "incomplete", "unknown", "refused"}:
        return None
    if outcome == "refused" and result["ok"] is True:
        return None
    if outcome != "refused" and (
        result.get("advisory") is not True
        or any(result.get(key) != command[key] for key in ("head", "worker", "run", "profile"))
    ):
        return None
    if outcome == "completed" and (
        result["ok"] is not True or result.get("text_truncated") is True
    ):
        outcome = "incomplete"
    text = bounded_text(result.get("text"))
    if outcome == "completed" and not text.strip():
        outcome = "incomplete"
    money = result.get("accounted_usd")
    if not isinstance(money, str) or re.fullmatch(r"[0-9]{1,7}(?:\.[0-9]{1,8})?", money) is None:
        money = None
    return {
        "state": outcome,
        "outcome": outcome,
        "text": text,
        "error": bounded_text(result.get("error"), 600),
        "accounted_usd": money,
        "usage_complete": result.get("usage_complete") is True,
        "advisory_only": True,
    }


def console_get(handler: Any) -> None:
    console = getattr(
        handler.server, "inspection" if handler.path == "/api/inspections" else "console", None
    )
    if console is None:
        handler.error_response(503, "Prompt console unavailable; check its local state and restart")
        return
    handler.respond(200, encoded(console.snapshot()).encode(), "application/json; charset=utf-8")


def console_post(handler: Any) -> None:
    console = getattr(
        handler.server, "inspection" if handler.path == "/api/inspections" else "console", None
    )
    if console is None:
        handler.error_response(503, "Prompt console unavailable")
        return
    origins = handler.headers.get_all("Origin", [])
    tokens = handler.headers.get_all("X-Local-Bridge-CSRF", [])
    host = handler.headers.get("Host", "").lower()
    if (
        origins != ["http://" + host]
        or len(tokens) != 1
        or re.fullmatch(r"[A-Za-z0-9_-]{43}", tokens[0]) is None
        or not hmac.compare_digest(tokens[0], console.token)
    ):
        handler.error_response(403, "Prompt submission requires the local console session")
        return
    lengths = handler.headers.get_all("Content-Length", [])
    types = handler.headers.get_all("Content-Type", [])
    if (
        handler.headers.get_all("Transfer-Encoding")
        or handler.headers.get_all("Content-Encoding")
        or types != ["application/json"]
        or len(lengths) != 1
        or re.fullmatch(r"[0-9]{1,6}", lengths[0]) is None
    ):
        handler.error_response(400, "Use one bounded application/json body")
        return
    length = int(lengths[0])
    if not 1 <= length <= MAX_BODY:
        handler.error_response(413, "Prompt request is too large")
        return
    try:
        raw = handler.rfile.read(length)
        if len(raw) != length:
            raise ConsoleError("Incomplete request body")
        response = console.submit(strict_json(raw))
    except ConsoleError as exc:
        handler.error_response(400, str(exc))
        return
    except Exception:  # noqa: BLE001 - fixed HTTP failure preserves ambiguous local receipt
        handler.error_response(
            503, "Submission receipt unavailable; keep the same request identity"
        )
        return
    handler.respond(202, encoded(response).encode(), "application/json; charset=utf-8")
