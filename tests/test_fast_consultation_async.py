"""Background consultation process boundaries, without network or wall-clock delay."""

import json

import pytest

from scripts import lbfast_advisor as advisor
from scripts import lbfast_consultation_async as background


class FakeReceiver:
    def __init__(self, frame=None):
        self.frame = frame
        self.closed = False

    def poll(self, _seconds):
        return self.frame is not None

    def recv_bytes(self, limit):
        frame, self.frame = self.frame, None
        if frame is None:
            raise EOFError
        if len(frame) > limit:
            raise OSError("oversized frame")
        return frame

    def close(self):
        self.closed = True


class FakeProcess:
    def __init__(self, *, alive):
        self.pid = 100
        self.alive = alive
        self.terminated = False
        self.killed = False
        self.closed = False

    def is_alive(self):
        return self.alive

    def terminate(self):
        self.terminated = True
        self.alive = False

    def kill(self):
        self.killed = True
        self.alive = False

    def join(self, _seconds):
        pass

    def close(self):
        self.closed = True


class FakeSender:
    def __init__(self):
        self.frames = []
        self.closed = False

    def send_bytes(self, frame):
        self.frames.append(frame)

    def close(self):
        self.closed = True


def test_worker_returns_only_bounded_generic_failure(monkeypatch):
    key = "private-provider-key-never-report"

    def fail(*_args):
        raise RuntimeError(key)

    sender = FakeSender()
    monkeypatch.setattr(advisor, "consult", fail)
    background._consultation_worker(sender, {"payload": {}}, key)

    assert sender.closed
    assert len(sender.frames) == 1
    assert len(sender.frames[0]) <= background.MAX_JOB_RESULT_BYTES
    result = json.loads(sender.frames[0])
    assert result["outcome"] == "unknown"
    assert result["usage_complete"] is False
    assert key not in sender.frames[0].decode()


def test_pending_job_poll_is_nonblocking(monkeypatch):
    receiver = FakeReceiver()
    process = FakeProcess(alive=True)
    job = background.ConsultationJob(receiver, process, 100.0)
    monkeypatch.setattr(background.time, "monotonic", lambda: 101.0)

    assert background.poll_consultation(job) is None
    assert not receiver.closed
    assert not process.terminated


def test_completed_job_frame_is_bounded_and_closed():
    expected = {
        "ok": True,
        "outcome": "completed",
        "usage_complete": True,
        "estimated_cost_usd": "0.01",
    }
    receiver = FakeReceiver(json.dumps(expected).encode())
    process = FakeProcess(alive=False)
    job = background.ConsultationJob(receiver, process, 100.0)

    assert background.poll_consultation(job) == expected
    assert receiver.closed
    assert process.closed


def test_malformed_child_frame_becomes_credential_free_unknown():
    receiver = FakeReceiver(b"{broken")
    process = FakeProcess(alive=False)
    job = background.ConsultationJob(receiver, process, 100.0)

    result = background.poll_consultation(job)
    assert result["outcome"] == "unknown"
    assert result["error_kind"] == "worker_error"
    assert receiver.closed
    assert process.closed


def test_parent_watchdog_terminates_stuck_child(monkeypatch):
    receiver = FakeReceiver()
    process = FakeProcess(alive=True)
    job = background.ConsultationJob(receiver, process, 100.0)
    monkeypatch.setattr(
        background.time,
        "monotonic",
        lambda: 101.0 + advisor.TOTAL_SECONDS + background.JOB_GRACE_SECONDS,
    )

    result = background.poll_consultation(job)
    assert result["outcome"] == "unknown"
    assert result["error_kind"] == "network_deadline"
    assert process.terminated
    assert receiver.closed
    assert process.closed


@pytest.mark.parametrize("value", ["x" * 50000, {"nested": "x" * 50000}])
def test_oversized_worker_result_degrades_to_bounded_unknown(value):
    result = background._encoded_result({"ok": True, "text": value})
    decoded = json.loads(result)
    assert len(result) <= background.MAX_JOB_RESULT_BYTES
    assert decoded["ok"] is False
    assert decoded["outcome"] == "unknown"
    assert decoded["error_kind"] == "worker_result_too_large"
