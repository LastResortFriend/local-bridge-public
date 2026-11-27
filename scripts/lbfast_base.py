"""Shared bounded primitives for the Local Bridge fast agent."""

from __future__ import annotations

import locale
import os
import re
import selectors
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

PREFIX = "LBFAST "
SAFE_PATH = re.compile(r"^[A-Za-z0-9_.\-/]+$")
PROTECTED_ROOTS = frozenset({".git", ".venv"})
MAX_FILES = 50
MAX_BYTES = 2 * 1024 * 1024
MAX_EDITS = 100
ACTIVE_MARKER = "lbfast-active-write.json"
# Preserve complete Git/gh output (including up to 200 Unicode Issue bodies), but
# fail explicitly if it exceeds a fixed memory budget. Diagnostic tails cannot
# replace structured output that callers parse or use for repository decisions.
COMMAND_OUTPUT_LIMIT = 64 * 1024 * 1024
COMMAND_CLEANUP_GRACE = 0.2
COMMAND_DRAIN_GRACE = 0.2
RUNTIME_PATHS = frozenset(
    {
        "scripts/local_bridge_fast_agent.py",
        "scripts/lbfast_base.py",
        "scripts/lbfast_repo.py",
        "scripts/lbfast_verify.py",
        "scripts/lbfast_github.py",
        "scripts/lbfast_recovery.py",
        "scripts/lbfast_write.py",
        "scripts/lbfast_runtime.py",
        "scripts/lbfast_edits.py",
        "scripts/lbfast_workspaces.py",
        "scripts/lbfast_workspace_bindings.py",
        "scripts/lbfast_coordination.py",
        "scripts/lbfast_recipes.py",
        "scripts/lbfast_opencode.py",
        "scripts/lbfast_opencode_jobs.py",
        "scripts/opencode_job_runner.py",
        "scripts/lbfast_opencode_deepseek.py",
        "scripts/lbfast_execution.py",
        "scripts/lbfast_observation.py",
        "scripts/lbfast_advisor.py",
        "scripts/lbfast_consultation.py",
        "scripts/lbfast_ollama.py",
        "scripts/lbfast_ollama_worker.py",
        "scripts/lbfast_local_jobs.py",
        "scripts/lbfast_ollama_commands.py",
    }
)


class AgentError(RuntimeError):
    pass


class CommandError(AgentError):
    """Subprocess identity and outcome without command arguments or input."""

    def __init__(self, message: str, command: dict[str, Any]) -> None:
        super().__init__(message)
        self.payload = {"command": command}


def redact_diagnostic(value: str) -> str:
    """Remove recognizable credentials, without claiming arbitrary secret detection."""
    value = re.sub(
        r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----.*?(?:-----END (?:[A-Z]+ )?PRIVATE KEY-----|$)",
        "[REDACTED PRIVATE KEY]",
        value,
        flags=re.DOTALL,
    )
    value = re.sub(r"(https?://)[^\s/@]+@", r"\1[REDACTED]@", value)
    value = re.sub(
        r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-(?:proj-)?[A-Za-z0-9_-]{20,})\b",
        "[REDACTED]",
        value,
    )
    value = re.sub(
        r"(?i)(\bauthorization[\"']?\s*[:=]\s*[\"']?(?:bearer|basic)\s+)[^\s\"',;]+",
        r"\1[REDACTED]",
        value,
    )
    value = re.sub(
        r"(?i)((?:\b(?:access_token|api[_-]?key|password|client_secret|secret|token)[\"']?\s*[:=]\s*"
        r"|--(?:access-token|api-key|password|client-secret|secret|token)(?:=|\s+)))"
        r"(?:\"[^\"]*\"|'[^']*'|[^\s&,;]+)",
        r"\1[REDACTED]",
        value,
    )
    return value


def _command_diagnostics(stdout: str | bytes | None, stderr: str | bytes | None) -> str:
    def safe(value: str | bytes | None) -> str:
        text = value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value or ""
        # Redact before clipping so a long credential cannot become an unrecognized tail.
        return redact_diagnostic(text)[-12000:]

    return f"stdout:\n{safe(stdout)}\nstderr:\n{safe(stderr)}"


class _CaptureError(RuntimeError):
    def __init__(self, reason: str, field: str) -> None:
        super().__init__(reason)
        self.field = field


def _command_exited(process: subprocess.Popen[bytes]) -> bool:
    # Leave the leader unreaped until group cleanup so its PID cannot be reused
    # as an unrelated process-group ID between exit detection and killpg.
    return os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None


def _stop_command_group(process: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    deadline = time.monotonic() + COMMAND_CLEANUP_GRACE
    while not _command_exited(process) and time.monotonic() < deadline:
        time.sleep(0.01)
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait(timeout=1)


def _capture_command(
    argv: list[str],
    *,
    cwd: Path | None,
    input: str | None,
    timeout: float,
    env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    """Capture complete separate streams with a total deadline and owned cleanup."""
    encoding = locale.getpreferredencoding(False)
    pending = memoryview(input.encode(encoding) if input is not None else b"")
    deadline = time.monotonic() + timeout
    process = subprocess.Popen(
        argv,
        cwd=cwd,
        stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        close_fds=True,
        start_new_session=True,
        bufsize=0,
    )
    streams = {"stdout": bytearray(), "stderr": bytearray()}
    seen = 0
    stopped = False
    try:
        with selectors.DefaultSelector() as selector:
            for name in streams:
                stream = getattr(process, name)
                os.set_blocking(stream.fileno(), False)
                selector.register(stream, selectors.EVENT_READ, name)
            if process.stdin is not None:
                if pending:
                    os.set_blocking(process.stdin.fileno(), False)
                    selector.register(process.stdin, selectors.EVENT_WRITE, "stdin")
                else:
                    process.stdin.close()
            drain_deadline = None
            while True:
                now = time.monotonic()
                if drain_deadline is None and _command_exited(process):
                    _stop_command_group(process)
                    stopped = True
                    drain_deadline = time.monotonic() + COMMAND_DRAIN_GRACE
                    if process.stdin is not None and not process.stdin.closed:
                        selector.unregister(process.stdin)
                        process.stdin.close()
                if drain_deadline is not None:
                    if not selector.get_map():
                        break
                    remaining = drain_deadline - now
                    if remaining <= 0:
                        raise _CaptureError(
                            "command output remained open after exit", "output_incomplete"
                        )
                else:
                    remaining = deadline - now
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(
                            argv, timeout, bytes(streams["stdout"]), bytes(streams["stderr"])
                        )
                for key, _events in selector.select(min(remaining, 0.05)):
                    if key.data == "stdin":
                        try:
                            pending = pending[os.write(key.fd, pending[:8192]) :]
                        except BlockingIOError:
                            continue
                        except BrokenPipeError:
                            pending = pending[:0]
                        if not pending:
                            selector.unregister(key.fileobj)
                            key.fileobj.close()
                        continue
                    try:
                        chunk = os.read(key.fd, 8192)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    seen += len(chunk)
                    if seen > COMMAND_OUTPUT_LIMIT:
                        raise _CaptureError(
                            "command output exceeded capture limit", "output_limit_exceeded"
                        )
                    streams[key.data].extend(chunk)
    finally:
        try:
            if not stopped:
                _stop_command_group(process)
        finally:
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None:
                    stream.close()

    def decode(value: bytearray) -> str:
        # Match subprocess.run(text=True), including universal newline decoding.
        return value.decode(encoding).replace("\r\n", "\n").replace("\r", "\n")

    return subprocess.CompletedProcess(
        argv, process.returncode, decode(streams["stdout"]), decode(streams["stderr"])
    )


def run(
    argv: list[str],
    *,
    cwd: Path | None = None,
    input_text: str | None = None,
    timeout: float = 900,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.update(
        {
            "GIT_TERMINAL_PROMPT": "0",
            "GH_PAGER": "cat",
            "PAGER": "cat",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    executable = redact_diagnostic(Path(argv[0]).name)[:80] if argv else "unknown"
    command: dict[str, Any] = {
        "executable": executable,
        "returncode": None,
        "timed_out": False,
        "launch_error": False,
    }
    try:
        p = _capture_command(
            argv,
            cwd=cwd,
            input=input_text,
            timeout=timeout,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        command["timed_out"] = True
        raise CommandError(
            f"command timed out after {timeout}s: {executable}\n"
            + _command_diagnostics(exc.stdout, exc.stderr),
            command,
        ) from None
    except _CaptureError as exc:
        command[exc.field] = True
        raise CommandError(f"{exc}: {executable}", command) from None
    except OSError as exc:
        command["launch_error"] = True
        raise CommandError(
            f"cannot start command: {executable} "
            f"(OS error {exc.errno}: {redact_diagnostic(str(exc.strerror))})",
            command,
        ) from None
    if check and p.returncode:
        command["returncode"] = p.returncode
        raise CommandError(
            f"command failed ({p.returncode}): {executable}\n"
            + _command_diagnostics(p.stdout, p.stderr),
            command,
        )
    return p


def git(repo: Path, *args: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
    return run(["git", *args], cwd=repo, **kwargs)


def valid_path(value: Any) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value in {".", "./"}
        or value.startswith(("/", "-"))
    ):
        raise AgentError(f"invalid path: {value!r}")
    path = Path(value)
    if (
        not path.parts
        or ".." in path.parts
        or path.parts[0] in PROTECTED_ROOTS
        or SAFE_PATH.fullmatch(value) is None
    ):
        raise AgentError(f"invalid path: {value!r}")
    return value


def issue_trailer(number: int) -> str:
    if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
        raise AgentError("issue number must be a positive integer")
    return f"LBFAST-Issue: {number}"
