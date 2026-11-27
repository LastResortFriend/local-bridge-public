"""Deterministic slow HTTP responses without a provider call or wall-clock sleep."""

import http.client
import io
import json

import pytest

from scripts import lbfast_advisor as advisor
from tests.test_fast_advisor import KEY, response


def http_fixture(
    monkeypatch,
    *,
    connect_delay=2,
    send_delay=3,
    headers_delay=45,
    body_delays=(45, 45),
    chunks=None,
    detached=True,
    chunked=True,
    elapsed_after_read=0,
):
    """Use the actual HTTPResponse parser, with a clock-driven socket file."""
    chunks = [b"\n \r\n", json.dumps(response()).encode()] if chunks is None else chunks
    document = b"".join(chunks)
    if chunked:
        framing = b"Transfer-Encoding: chunked\r\n"
        wire_body = (
            b"".join(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n" for chunk in chunks)
            + b"0\r\n\r\n"
        )
    else:
        framing = f"Content-Length: {len(document)}\r\n".encode()
        wire_body = document
    wire = (
        b"HTTP/1.1 200 OK\r\n"
        + framing
        + (b"Connection: close\r\n" if detached else b"")
        + b"\r\n"
        + wire_body
    )
    clock = {"now": 100.0}
    events = {"timeouts": [], "requests": 0, "closed": False, "detached": False}
    monkeypatch.setattr(advisor.time, "monotonic", lambda: clock["now"])

    def wait(seconds):
        if seconds > network_socket.timeout:
            clock["now"] += network_socket.timeout
            raise TimeoutError(KEY + " private objective")
        clock["now"] += seconds

    class SocketFile(io.BytesIO):
        def __init__(self):
            super().__init__(wire)
            self.first_line = True
            self.delays = iter(body_delays)

        def readline(self, limit=-1):
            if self.first_line:
                self.first_line = False
                wait(headers_delay)
            return super().readline(limit)

        def read1(self, limit=-1):
            wait(next(self.delays, 0))
            data = super().read1(limit)
            # Account for scheduling/processing between the read and deadline check.
            clock["now"] += elapsed_after_read
            return data

    class Socket:
        timeout = advisor.CONNECT_SECONDS

        def settimeout(self, seconds):
            assert not socket_file.closed, "cannot update an already released response socket"
            self.timeout = seconds
            events["timeouts"].append(seconds)

        def makefile(self, mode):
            assert mode == "rb"
            return socket_file

    socket_file = SocketFile()
    network_socket = Socket()

    class Connection:
        def __init__(self, host, timeout):
            assert host == advisor.PROVIDER_HOST and timeout == 10
            self.sock = network_socket

        def connect(self):
            wait(connect_delay)

        def request(self, method, path, body, headers):
            events["requests"] += 1
            assert method == "POST" and path == "/chat/completions"
            assert headers["Accept-Encoding"] == "identity"
            wait(send_delay)

        def getresponse(self):
            result = http.client.HTTPResponse(self.sock)
            result.begin()
            if result.will_close:
                self.sock = None
                events["detached"] = True
            return result

        def close(self):
            events["closed"] = True

    monkeypatch.setattr(advisor.http.client, "HTTPSConnection", Connection)
    return events, clock, socket_file


@pytest.mark.parametrize("detached", [False, True])
def test_slow_headers_and_whitespace_chunked_body_share_one_deadline(monkeypatch, detached):
    events, clock, socket_file = http_fixture(monkeypatch, detached=detached)
    status, raw = advisor._https_request(b"{}", KEY)
    assert status == 200 and json.loads(raw) == response()
    assert raw.startswith(b"\n \r\n")
    assert clock["now"] == 240  # 140s elapsed: exceeds both former 30s/90s bounds.
    assert events["timeouts"] == [30, 295, 250, 205, 160]
    assert events["requests"] == 1 and events["closed"] and socket_file.closed
    assert events["detached"] is detached


def test_content_length_completion_does_not_reuse_detached_closed_socket(monkeypatch):
    events, _, socket_file = http_fixture(monkeypatch, chunked=False)
    status, raw = advisor._https_request(b"{}", KEY)
    assert status == 200 and json.loads(raw) == response()
    assert events["timeouts"] == [30, 295, 250]
    assert events["detached"] and events["closed"] and socket_file.closed


@pytest.mark.parametrize(
    "delays,kind",
    [
        ({"connect_delay": 11}, "network_connect_timeout"),
        ({"send_delay": 31}, "network_send_timeout"),
        ({"headers_delay": 296}, "network_headers_timeout"),
        ({"body_delays": (251,)}, "network_body_timeout"),
    ],
)
def test_socket_timeout_reports_only_allowlisted_phase_without_retry(monkeypatch, delays, kind):
    events, _, _ = http_fixture(monkeypatch, **delays)
    prepared = {"payload": {"model": "deepseek-v4-pro"}}
    result = advisor.consult(prepared, KEY, advisor._https_request)
    assert result["error_kind"] == kind and result["outcome"] == "unknown"
    assert result["estimated_cost_usd"] is None and not result["ok"]
    assert KEY not in json.dumps(result) and "private objective" not in json.dumps(result)
    assert events["requests"] == (0 if kind == "network_connect_timeout" else 1)
    assert events["closed"]


def test_whitespace_trickle_cannot_renew_total_deadline(monkeypatch):
    events, clock, socket_file = http_fixture(
        monkeypatch,
        headers_delay=0,
        chunks=[b"\n"] * 6,
        body_delays=(50,) * 5 + (45,),
    )
    with pytest.raises(advisor._AdvisorDeadline):
        advisor._https_request(b"{}", KEY)
    assert clock["now"] == 400
    assert events["timeouts"] == [30, 295, 295, 245, 195, 145, 95, 45]
    assert events["requests"] == 1 and events["closed"] and socket_file.closed


def test_last_complete_response_cannot_be_accepted_after_total_deadline(monkeypatch):
    events, _, socket_file = http_fixture(monkeypatch, chunked=False, elapsed_after_read=300)
    with pytest.raises(advisor._AdvisorDeadline):
        advisor._https_request(b"{}", KEY)
    assert events["requests"] == 1 and events["closed"] and socket_file.closed


def test_real_http_reader_enforces_existing_response_byte_cap(monkeypatch):
    monkeypatch.setattr(advisor, "MAX_RESPONSE_BYTES", 128)
    events, _, socket_file = http_fixture(monkeypatch)
    with pytest.raises(advisor._AdvisorFailure) as failure:
        advisor._https_request(b"{}", KEY)
    assert failure.value.kind == "response_too_large"
    assert events["requests"] == 1 and events["closed"] and socket_file.closed
