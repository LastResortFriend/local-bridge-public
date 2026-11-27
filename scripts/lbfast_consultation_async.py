"""Bounded background execution for one-attempt DeepSeek consultations."""

from __future__ import annotations

import json
import multiprocessing
import time
from dataclasses import dataclass
from typing import Any

from scripts import lbfast_advisor as advisor

MAX_JOB_RESULT_BYTES = 48 * 1024
MAX_ACTIVE_JOBS = 3
JOB_GRACE_SECONDS = 5.0


def _unknown_result(kind: str = "worker_error") -> dict[str, Any]:
    return {
        "ok": False,
        "advisory": True,
        "outcome": "unknown",
        "text": "",
        "finish_reason": None,
        "usage": None,
        "usage_complete": False,
        "estimated_cost_usd": None,
        "error_kind": kind,
        "error": "DeepSeek background outcome is unknown; outcome may have incurred charges",
    }


def _encoded_result(result: dict[str, Any]) -> bytes:
    raw = json.dumps(result, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()
    return (
        raw
        if len(raw) <= MAX_JOB_RESULT_BYTES
        else json.dumps(
            _unknown_result("worker_result_too_large"),
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    )


def _consultation_worker(sender: Any, prepared: dict[str, Any], api_key: str) -> None:
    try:
        try:
            result = advisor.consult(prepared, api_key, advisor._https_request)
            frame = _encoded_result(result)
        except Exception:  # noqa: BLE001 -- child never returns exception or credential text
            frame = _encoded_result(_unknown_result())
        sender.send_bytes(frame)
    except (OSError, EOFError):
        pass
    finally:
        sender.close()


@dataclass
class ConsultationJob:
    receiver: Any
    process: Any
    started_at: float
    result: dict[str, Any] | None = None


def dispatch_consultation(prepared: dict[str, Any], api_key: str) -> ConsultationJob:
    """Start exactly one bounded provider attempt after the caller publishes its reservation."""
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    process = context.Process(
        target=_consultation_worker,
        args=(sender, prepared, api_key),
        daemon=True,
    )
    try:
        process.start()
        sender.close()
        return ConsultationJob(receiver, process, time.monotonic())
    except Exception:
        sender.close()
        receiver.close()
        if process.pid is not None:
            if process.is_alive():
                process.terminate()
            process.join(2)
            if process.is_alive():
                process.kill()
                process.join(2)
            process.close()
        raise


def _close_job(job: ConsultationJob, *, terminate: bool = False) -> None:
    job.receiver.close()
    process = job.process
    if process.pid is None:
        return
    if terminate and process.is_alive():
        process.terminate()
    process.join(2)
    if process.is_alive():
        process.kill()
        process.join(2)
    process.close()


def poll_consultation(job: ConsultationJob) -> dict[str, Any] | None:
    """Return one bounded child result, or None while its single attempt is still running."""
    if job.result is not None:
        return job.result
    try:
        if job.receiver.poll(0):
            frame = job.receiver.recv_bytes(MAX_JOB_RESULT_BYTES)
            value = json.loads(frame)
            if not isinstance(value, dict):
                raise ValueError
            job.result = value
            _close_job(job)
            return job.result
        if not job.process.is_alive():
            # The pipe can become readable immediately after the child exits.
            if job.receiver.poll(0):
                frame = job.receiver.recv_bytes(MAX_JOB_RESULT_BYTES)
                value = json.loads(frame)
                if not isinstance(value, dict):
                    raise ValueError
                job.result = value
            else:
                job.result = _unknown_result()
            _close_job(job)
            return job.result
        if time.monotonic() - job.started_at > advisor.TOTAL_SECONDS + JOB_GRACE_SECONDS:
            job.result = _unknown_result("network_deadline")
            _close_job(job, terminate=True)
            return job.result
    except (EOFError, OSError, ValueError, TypeError, json.JSONDecodeError):
        job.result = _unknown_result()
        _close_job(job, terminate=True)
        return job.result
    return None
