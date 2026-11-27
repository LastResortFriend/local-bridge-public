"""Offline regressions for safe, bounded DeepSeek failure provenance."""

import http.client
import json

import pytest

from scripts import lbfast_advisor as advisor
from tests.test_fast_advisor import KEY, response


@pytest.fixture
def prepared():
    return {
        "payload": {"model": "deepseek-v4-pro"},
        "pricing": {
            "input_usd_per_million": "1.32",
            "cached_input_usd_per_million": "0.044",
            "output_usd_per_million": "3.96",
        },
    }


class Sender:
    def __init__(self):
        self.messages = []
        self.closed = False

    def send_bytes(self, message):
        self.messages.append(message)

    def close(self):
        self.closed = True


def transport_context(monkeypatch, frame, ready=True):
    """Exercise production parent framing/cleanup without spawning a paid network call."""
    events = []

    class Endpoint:
        def poll(self, seconds):
            events.append(("poll", seconds))
            return ready

        def recv_bytes(self, maxlength):
            events.append(("recv_bytes", maxlength))
            if isinstance(frame, Exception):
                raise frame
            if isinstance(frame, bytes) and len(frame) > maxlength:
                raise OSError("bad message length")
            return frame

        def close(self):
            pass

    class Process:
        pid = 1

        def start(self):
            events.append("start")

        def is_alive(self):
            return True

        def terminate(self):
            events.append("terminate")

        def join(self, seconds):
            pass

        def kill(self):
            events.append("kill")

        def close(self):
            events.append("close")

    class Context:
        def Pipe(self, duplex):
            assert duplex is False
            return Endpoint(), Endpoint()

        def Process(self, target, args, daemon):
            assert target is advisor._network_worker and daemon is True
            return Process()

    monkeypatch.setattr(advisor.multiprocessing, "get_context", lambda _: Context())
    return events


@pytest.mark.parametrize(
    "failure,kind",
    [
        (TimeoutError(KEY), "network_timeout"),
        (advisor._AdvisorFailure("network_connect_timeout"), "network_connect_timeout"),
        (advisor._AdvisorFailure("network_send_timeout"), "network_send_timeout"),
        (advisor._AdvisorFailure("network_headers_timeout"), "network_headers_timeout"),
        (advisor._AdvisorFailure("network_body_timeout"), "network_body_timeout"),
        (OSError(KEY), "network_error"),
        (http.client.BadStatusLine(KEY), "response_protocol"),
        (advisor._AdvisorFailure("response_encoding"), "response_encoding"),
        (advisor._AdvisorFailure("response_too_large"), "response_too_large"),
        (RuntimeError(KEY), "worker_error"),
    ],
)
def test_worker_failure_keeps_only_safe_kind_through_parent(monkeypatch, prepared, failure, kind):
    calls = []

    def request(*_):
        calls.append(1)
        raise failure

    monkeypatch.setattr(advisor, "_https_request", request)
    sender = Sender()
    advisor._network_worker(sender, b"private objective", KEY)
    assert sender.closed and sender.messages == [b"E" + kind.encode()]
    events = transport_context(monkeypatch, sender.messages[0])
    result = advisor.consult(prepared, KEY)
    assert result["error_kind"] == kind
    assert result["outcome"] == "unknown" and result["estimated_cost_usd"] is None
    assert not result["ok"] and calls == [1]
    assert KEY not in json.dumps(result) and "private objective" not in json.dumps(result)
    assert ("recv_bytes", advisor.MAX_RESPONSE_BYTES + 4) in events
    assert events.count("start") == 1 and events[-1] == "close"


def test_parent_deadline_is_distinct_from_socket_timeout(monkeypatch, prepared):
    events = transport_context(monkeypatch, None, ready=False)
    result = advisor.consult(prepared, KEY)
    assert result["error_kind"] == "network_deadline"
    assert result["outcome"] == "unknown" and not result["ok"]
    assert ("poll", 300) in events and "terminate" in events and "kill" in events
    assert events.count("start") == 1


@pytest.mark.parametrize(
    "frame",
    [
        b"",
        (True, (200, b"{}")),
        b"E" + KEY.encode(),
        b"E\xff",
        b"R200" + b"x" * (advisor.MAX_RESPONSE_BYTES + 1),
        b"R99",
        b"R099{}",
        b"R600{}",
        b"Rabc{}",
        b"X200{}",
        EOFError(KEY),
    ],
)
def test_invalid_child_frame_is_bounded_and_never_exposed(monkeypatch, prepared, frame):
    transport_context(monkeypatch, frame)
    result = advisor.consult(prepared, KEY)
    assert result["error_kind"] == "worker_error" and result["outcome"] == "unknown"
    assert KEY not in json.dumps(result)


def test_successful_child_frame_preserves_response_and_usage(monkeypatch, prepared):
    raw = json.dumps(response()).encode()
    monkeypatch.setattr(advisor, "_https_request", lambda *_: (200, raw))
    sender = Sender()
    advisor._network_worker(sender, b"{}", KEY)
    assert sender.messages == [b"R200" + raw]
    transport_context(monkeypatch, sender.messages[0])
    result = advisor.consult(prepared, KEY)
    assert result["ok"] and result["usage_complete"]
    assert result["outcome"] == "completed" and "error_kind" not in result


@pytest.mark.parametrize(
    "status,raw,kind",
    [
        (200, b"not-json", "response_invalid"),
        (200, b"[]", "response_invalid"),
        (200, b"{}", "response_invalid"),
        (200, b"x" * (advisor.MAX_RESPONSE_BYTES + 1), "response_too_large"),
        (200, None, "response_invalid"),
        (KEY, b"", "worker_error"),
        (True, b"", "worker_error"),
        (429, KEY.encode(), "http_error"),
    ],
)
def test_failure_categories_do_not_echo_http_or_json_bodies(prepared, status, raw, kind):
    calls = []

    def transport(*_):
        calls.append(1)
        return status, raw

    result = advisor.consult(prepared, KEY, transport)
    assert result["error_kind"] == kind and result["outcome"] == "unknown"
    assert not result["ok"] and calls == [1]
    assert KEY not in json.dumps(result)


def test_invalid_advice_schema_retains_observed_usage(prepared):
    document = response(choices=[])
    result = advisor.consult(prepared, KEY, lambda *_: (200, json.dumps(document).encode()))
    assert result["error_kind"] == "response_invalid" and result["outcome"] == "unknown"
    assert result["usage_complete"] and result["usage"]["total_tokens"] == 120
    assert result["estimated_cost_usd"] is not None


def test_child_explicit_total_deadline_keeps_deadline_kind(monkeypatch):
    moments = iter((0, advisor.TOTAL_SECONDS + 1))
    monkeypatch.setattr(advisor.time, "monotonic", lambda: next(moments))
    closed = []

    class Connection:
        status = 200

        def __init__(self, *_args, **_kwargs):
            self.sock = self

        def connect(self):
            pass

        def settimeout(self, _seconds):
            pass

        def request(self, *_args, **_kwargs):
            pass

        def getresponse(self):
            return self

        def getheader(self, _name, _default):
            return "identity"

        def read1(self, _limit):
            pytest.fail("An elapsed deadline must stop before reading the body")

        def close(self):
            closed.append(True)

    monkeypatch.setattr(advisor.http.client, "HTTPSConnection", Connection)
    sender = Sender()
    advisor._network_worker(sender, b"{}", KEY)
    assert sender.messages == [b"Enetwork_deadline"]
    assert sender.closed and closed == [True]
