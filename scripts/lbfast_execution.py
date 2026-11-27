"""Bounded diagnostic subprocesses for fixed LBFAST verification commands."""

from __future__ import annotations

import os
import selectors
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from scripts.lbfast_base import AgentError

OUTPUT_LIMIT = 48 * 1024
CLEANUP_GRACE = 0.2
DRAIN_GRACE = 0.2


class VerificationError(AgentError):
    def __init__(self, message: str, payload: dict[str, Any]) -> None:
        super().__init__(message)
        self.payload = payload


def output_tail(value: str) -> str:
    return value.encode("utf-8")[-OUTPUT_LIMIT:].decode("utf-8", errors="ignore")


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    timed_out: bool
    output: str
    output_truncated: bool


def _stop_group(process: subprocess.Popen[bytes]) -> None:
    """Terminate the owned group, including children of an exited command."""
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=CLEANUP_GRACE)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait(timeout=1)


def run_diagnostic(argv: list[str], *, cwd: Path, timeout: float) -> CommandResult:
    """Retain a combined output tail without buffering complete subprocess output."""
    env = os.environ.copy()
    env.update(GIT_TERMINAL_PROMPT="0", GH_PAGER="cat", PAGER="cat", PYTHONDONTWRITEBYTECODE="1")
    deadline = time.monotonic() + timeout
    process = subprocess.Popen(
        argv,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=env,
        close_fds=True,
        start_new_session=True,
    )
    tail = bytearray()
    seen = 0
    timed_out = False
    stopped = False
    try:
        assert process.stdout is not None
        os.set_blocking(process.stdout.fileno(), False)
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            drain_deadline: float | None = None
            while True:
                now = time.monotonic()
                if drain_deadline is None and process.poll() is not None:
                    _stop_group(process)
                    stopped = True
                    drain_deadline = time.monotonic() + DRAIN_GRACE
                if drain_deadline is not None:
                    if not selector.get_map() or now >= drain_deadline:
                        break
                    remaining = drain_deadline - now
                else:
                    remaining = deadline - now
                    if remaining <= 0:
                        timed_out = True
                        break
                for key, _events in selector.select(min(remaining, 0.05)):
                    try:
                        chunk = os.read(key.fd, 8192)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    seen += len(chunk)
                    tail.extend(chunk)
                    del tail[:-OUTPUT_LIMIT]
    finally:
        if not stopped:
            _stop_group(process)
        if process.stdout is not None:
            process.stdout.close()
    return CommandResult(
        returncode=process.returncode,
        timed_out=timed_out,
        output=output_tail(tail.decode("utf-8", errors="replace")),
        output_truncated=seen > OUTPUT_LIMIT,
    )
