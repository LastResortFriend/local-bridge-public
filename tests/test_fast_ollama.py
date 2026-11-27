"""Bounded loopback transport, model pinning and immutable worker evidence."""

import contextlib
import fcntl
import hashlib
import http.client
import io
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from scripts import lbfast_ollama as ollama
from scripts import lbfast_ollama_worker as worker
from scripts.lbfast_base import AgentError

DIGEST = "a" * 64
HEAD = "b" * 40


def model(**changes):
    result = {
        "model": "qwen2.5-coder:7b",
        "digest": DIGEST,
        "size": 4700000000,
        "details": {"format": "gguf", "parameter_size": "7.6B", "quantization_level": "Q4_K_M"},
    }
    result.update(changes)
    return result


def payload(**changes):
    result = {
        "model": "qwen2.5-coder:7b",
        "digest": DIGEST,
        "num_ctx": 8192,
        "num_predict": 2048,
        "objective": "Review this function for a concrete bug.",
        "head": HEAD,
        "excerpts": [
            {
                "path": "example.py",
                "start_line": 1,
                "end_line": 2,
                "content": "def add(a, b):\n    return a + b\n",
            }
        ],
    }
    result.update(changes)
    return result


def answer(**changes):
    result = {
        "model": "qwen2.5-coder:7b",
        "done": True,
        "done_reason": "stop",
        "message": {"role": "assistant", "content": "No defect found in the supplied function."},
        "total_duration": 42000000000,
        "load_duration": 5000000000,
        "prompt_eval_count": 123,
        "prompt_eval_duration": 2000000000,
        "eval_count": 10,
        "eval_duration": 35000000000,
    }
    result.update(changes)
    return result


def config(**changes):
    result = {
        "version": 1,
        "enabled": False,
        "model": None,
        "digest": None,
        "num_ctx": 8192,
        "num_predict": 2048,
    }
    result.update(changes)
    return result


def http_fixture(
    monkeypatch,
    documents,
    *,
    headers_delay=0,
    body_delay=0,
    connect_delay=0,
    send_delay=0,
    detached=True,
    chunked=True,
    status=200,
    headers=b"",
    raw_documents=False,
):
    """Exercise the real HTTPResponse parser, including detached sockets and trickles."""
    clock = {"now": 100.0}
    events = {"requests": [], "timeouts": [], "responses": [], "closed": 0}
    documents = iter(documents)
    monkeypatch.setattr(worker.time, "monotonic", lambda: clock["now"])

    class Connection:
        def __init__(self, host, port, timeout):
            assert (host, port) == ("127.0.0.1", 11434)
            document = next(documents)
            raw = document if raw_documents else json.dumps(document).encode()
            chunks = [b" \n", raw] if chunked else [raw]
            framing = (
                b"Transfer-Encoding: chunked\r\n"
                if chunked
                else f"Content-Length: {len(raw)}\r\n".encode()
            )
            wire_body = (
                (b"".join(f"{len(c):x}\r\n".encode() + c + b"\r\n" for c in chunks) + b"0\r\n\r\n")
                if chunked
                else raw
            )
            wire = (
                f"HTTP/1.1 {status} Result\r\n".encode()
                + framing
                + headers
                + (b"Connection: close\r\n" if detached else b"")
                + b"\r\n"
                + wire_body
            )
            owner = self

            def wait(seconds):
                if seconds > owner.socket.timeout:
                    clock["now"] += owner.socket.timeout
                    raise TimeoutError("PRIVATE OBJECTIVE SHOULD NEVER APPEAR")
                clock["now"] += seconds

            class SocketFile(io.BytesIO):
                first_line = True

                def readline(self, limit=-1):
                    if self.first_line:
                        self.first_line = False
                        wait(headers_delay)
                    return super().readline(limit)

                def read1(self, limit=-1):
                    wait(body_delay)
                    return super().read1(limit)

            class Socket:
                def __init__(self):
                    self.timeout = timeout

                def settimeout(self, seconds):
                    assert not owner.file.closed, "Never update a released HTTP response socket"
                    self.timeout = seconds
                    events["timeouts"].append(seconds)

                def makefile(self, mode):
                    assert mode == "rb"
                    return owner.file

            self.file = SocketFile(wire)
            self.socket = Socket()
            self.sock = self.socket
            self.wait = wait

        def connect(self):
            self.wait(connect_delay)

        def request(self, method, path, body=None, headers=None):
            assert headers["Accept-Encoding"] == "identity"
            events["requests"].append((method, path, body))
            self.wait(send_delay)

        def getresponse(self):
            response = http.client.HTTPResponse(self.sock)
            response.begin()
            events["responses"].append(response)
            if response.will_close:
                self.sock = None
            return response

        def close(self):
            events["closed"] += 1

    monkeypatch.setattr(worker.http.client, "HTTPConnection", Connection)
    return events, clock


@pytest.mark.parametrize(
    "changes",
    [
        {"enabled": 1},
        {"version": True},
        {"num_ctx": True},
        {"num_ctx": 32769},
        {"num_predict": 8193},
        {"num_ctx": 512, "num_predict": 512},
        {"model": "qwen:7b"},
        {"digest": DIGEST},
        {"model": "qwen:cloud", "digest": DIGEST},
        {"model": "https://example/model", "digest": DIGEST},
        {"model": "../model", "digest": DIGEST},
        {"model": "qwen:7b", "digest": "sha256:" + DIGEST},
        {"unexpected": True},
    ],
)
def test_config_rejects_invalid_authority_or_limits(changes):
    with pytest.raises(AgentError):
        ollama.validate_config(config(**changes))


def test_config_load_is_bounded_and_rejects_symlink(tmp_path):
    directory = tmp_path / "config"
    directory.mkdir()
    path = directory / "ollama.json"
    path.write_text(json.dumps(config(model="qwen:7b", digest=DIGEST)))
    assert ollama.load_config(tmp_path)["digest"] == DIGEST
    path.write_text(" " * 4097)
    with pytest.raises(AgentError, match="size"):
        ollama.load_config(tmp_path)
    path.unlink()
    path.symlink_to(tmp_path / "external")
    with pytest.raises(AgentError):
        ollama.load_config(tmp_path)


def test_inventory_fixed_endpoint_projection_and_capacity(monkeypatch):
    events, _ = http_fixture(
        monkeypatch,
        [
            {"version": "0.17.0", "private": "omit"},
            {"models": [model(private="omit")] * 40},
            {"models": [model(size_vram=4700000000, context_length=8192)]},
        ],
    )
    result = ollama.inventory()
    assert result["ok"] is True
    assert len(result["models"]) == 32 and result["models_truncated"] is True
    assert result["models"][0]["local"] is True
    assert result["running"][0]["size_vram"] == 4700000000
    assert "private" not in json.dumps(result)
    assert [entry[:2] for entry in events["requests"]] == [
        ("GET", "/api/version"),
        ("GET", "/api/tags"),
        ("GET", "/api/ps"),
    ]
    assert events["closed"] == 3


def test_inventory_uses_shared_five_second_deadline(monkeypatch):
    events, _ = http_fixture(
        monkeypatch, [{"version": "0.17"}, {"models": []}], headers_delay=3, chunked=False
    )
    result = ollama.inventory()
    assert result["ok"] is False and result["error_kind"] == "network_headers_timeout"
    assert len(events["requests"]) == 2


@pytest.mark.parametrize(
    "changes",
    [
        {"model": "qwen:cloud"},
        {"size": 0},
        {"remote_host": "https://ollama.com"},
        {"remote_model": "qwen"},
        {"details": {"format": "gguf", "remote_host": "remote"}},
        {"details": {"format": "safetensors"}},
        {"digest": "bad"},
    ],
)
def test_remote_or_unpinned_models_are_never_local(changes):
    assert worker.local_model(model(**changes)) is False


def test_prepare_body_uses_fixed_prompt_no_tools_and_exact_evidence():
    raw = worker.prepare_body(payload(workspace="local-bridge", arbitrary_metadata="not a tool"))
    document = json.loads(raw)
    assert document["stream"] is False and document["think"] is False
    assert document["options"] == {"num_ctx": 8192, "num_predict": 2048, "temperature": 0}
    assert "tools" not in document and "arbitrary_metadata" not in document
    assert HEAD in document["messages"][1]["content"]
    with pytest.raises(worker.OllamaFailure, match="context_too_large"):
        worker.prepare_body(payload(objective="x" * 6000))


@pytest.mark.parametrize("chunked,detached", [(True, True), (False, True), (False, False)])
def test_chat_accepts_slow_complete_response_and_closes_detached_socket(
    monkeypatch, chunked, detached
):
    events, _ = http_fixture(
        monkeypatch,
        [{"models": [model()]}, answer(), {"models": [model()]}],
        headers_delay=20,
        body_delay=10,
        chunked=chunked,
        detached=detached,
    )
    result = worker.execute(payload())
    assert result["ok"] is True and result["certainty"] == "complete"
    assert result["digest"] == DIGEST and result["metrics"]["eval_count"] == 10
    assert result["content_sha256"] == hashlib.sha256(result["content"].encode()).hexdigest()
    assert [entry[:2] for entry in events["requests"]] == [
        ("GET", "/api/tags"),
        ("POST", "/api/chat"),
        ("GET", "/api/tags"),
    ]
    assert result["digest_checked_before_and_after"] is True
    assert events["closed"] == 3 and all(response.isclosed() for response in events["responses"])


@pytest.mark.parametrize(
    "tag,kind",
    [
        (model(digest="c" * 64), "model_digest_changed"),
        (model(remote_host="https://ollama.com"), "model_not_local"),
        (model(model="another:7b"), "model_unavailable"),
    ],
)
def test_pin_and_local_checks_happen_before_generation(monkeypatch, tag, kind):
    events, _ = http_fixture(monkeypatch, [{"models": [tag]}])
    result = worker.execute(payload())
    assert result["certainty"] == "not_dispatched" and result["error_kind"] == kind
    assert len(events["requests"]) == 1


@pytest.mark.parametrize(
    "changes,kind",
    [
        ({"done": False}, "response_invalid"),
        ({"message": {"role": "assistant", "content": ""}}, "proposal_invalid"),
        ({"done_reason": "length"}, "proposal_invalid"),
        (
            {"message": {"role": "assistant", "content": "a" * (worker.MAX_TEXT_BYTES + 1)}},
            "proposal_too_large",
        ),
        (
            {"message": {"role": "assistant", "content": "x", "tool_calls": [{"x": "y"}]}},
            "proposal_invalid",
        ),
        ({"model": "different:7b"}, "proposal_invalid"),
    ],
)
def test_response_completion_and_proposal_quality_are_separate(monkeypatch, changes, kind):
    http_fixture(monkeypatch, [{"models": [model()]}, answer(**changes)])
    result = worker.execute(payload())
    assert result["ok"] is False and result["error_kind"] == kind
    assert result["certainty"] == ("unknown" if changes.get("done") is False else "complete")
    assert "content" not in result


def test_failure_after_dispatch_is_unknown_and_safe(monkeypatch):
    events, _ = http_fixture(
        monkeypatch, [{"models": [model()]}, answer()], headers_delay=95, chunked=False
    )
    result = worker.execute(payload())
    assert result["certainty"] == "unknown" and result["error_kind"] == "network_headers_timeout"
    assert "PRIVATE" not in json.dumps(result)
    assert len(events["requests"]) == 2


def test_connect_failure_is_not_dispatched(monkeypatch):
    http_fixture(monkeypatch, [{"models": [model()]}], connect_delay=4)
    result = worker.execute(payload())
    assert result["certainty"] == "not_dispatched"
    assert result["error_kind"] == "network_connect_timeout"


def test_partial_request_send_is_unknown(monkeypatch):
    original = worker.request_json

    def send(method, path, body, deadline, state=None):
        if method == "GET":
            return {"models": [model()]}
        return original(method, path, body, deadline, state)

    http_fixture(monkeypatch, [answer()], send_delay=4)
    monkeypatch.setattr(worker, "request_json", send)
    result = worker.execute(payload())
    assert result["certainty"] == "unknown" and result["error_kind"] == "network_send_timeout"


def test_response_size_encoding_status_and_json_are_bounded(monkeypatch):
    for extra_headers, document, status, expected in [
        (b"Content-Encoding: gzip\r\n", b"{}", 200, "response_encoding"),
        (b"", b"x" * (worker.MAX_RESPONSE_BYTES + 1), 200, "response_too_large"),
        (b"", b"secret server error", 500, "http_error"),
        (b"", b"{not json}", 200, "response_invalid"),
    ]:
        http_fixture(
            monkeypatch,
            [document],
            headers=extra_headers,
            raw_documents=True,
            status=status,
            chunked=False,
        )
        with pytest.raises(worker.OllamaFailure) as caught:
            worker.request_json("GET", "/api/tags", None, 110)
        assert caught.value.kind == expected and "secret" not in str(caught.value)


def test_trickle_over_whole_deadline_cannot_extend_job(monkeypatch):
    http_fixture(monkeypatch, [{"models": [model()]}, answer()], headers_delay=40, body_delay=25)
    result = worker.execute(payload())
    assert not result["ok"] and result["certainty"] == "unknown"
    assert result["error_kind"] in {"network_body_timeout", "network_deadline"}


def test_alarm_bounds_work_without_socket_timeout_and_restores_handler():
    handler = signal.getsignal(signal.SIGALRM)
    started = time.monotonic()
    with (
        pytest.raises(worker.OllamaFailure, match="network_deadline"),
        worker.deadline_alarm(0.02),
    ):
        while True:
            pass
    assert time.monotonic() - started < 1
    assert signal.getsignal(signal.SIGALRM) == handler
    assert signal.getitimer(signal.ITIMER_REAL)[0] == 0


@pytest.mark.parametrize(
    "changes",
    [
        {"num_ctx": 1},
        {"num_ctx": 32769},
        {"think": "xhigh"},
        {"timeout_seconds": 601},
        {"num_ctx": 32768, "num_predict": 8193},
    ],
)
def test_immutable_cli_hashes_result_and_never_imports_live_repo(tmp_path, changes):
    snapshot = tmp_path / "worker.py"
    snapshot.write_bytes(Path(worker.__file__).read_bytes())
    input_payload = payload(**changes)  # preflight failure; no live network call
    envelope = {
        "version": 1,
        "job_id": "job-1",
        "attempt_id": "attempt-1",
        "payload": input_payload,
        "input_sha256": hashlib.sha256(worker.canonical(input_payload)).hexdigest(),
        "worker_sha256": hashlib.sha256(snapshot.read_bytes()).hexdigest(),
    }
    input_path, output_path = tmp_path / "input.json", tmp_path / "result.json"
    input_path.write_bytes(worker.canonical(envelope))
    lock = os.open(tmp_path / "worker.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                str(snapshot),
                "--input",
                str(input_path),
                "--output",
                str(output_path),
                "--lock-fd",
                str(lock),
            ],
            env={"PATH": "/usr/bin:/bin"},
            pass_fds=(lock,),
            capture_output=True,
            timeout=5,
            check=False,
        )
        assert result.returncode == 0 and result.stdout == b"" and result.stderr == b""
        document = json.loads(output_path.read_bytes())
        assert document["outcome"] == "failed" and document["certainty"] == "not_dispatched"
        assert document["input_sha256"] == envelope["input_sha256"]
        assert document["worker_sha256"] == envelope["worker_sha256"]
        assert document["response"]["error_kind"] == "input_invalid"
        assert json.loads((tmp_path / "ready.json").read_bytes())["job_id"] == "job-1"
    finally:
        os.close(lock)


@pytest.mark.parametrize(
    "final_tags,error_kind",
    [
        ({"models": [model(digest="c" * 64)]}, "model_digest_changed"),
        ({"models": [model(remote_host="https://ollama.com")]}, "model_unavailable"),
        ({"models": []}, "model_unavailable"),
        ({"models": "invalid"}, "response_invalid"),
    ],
)
def test_postcompletion_model_change_rejects_proposal_without_losing_completion(
    monkeypatch, final_tags, error_kind
):
    http_fixture(monkeypatch, [{"models": [model()]}, answer(), final_tags])
    result = worker.execute(payload())
    assert result["ok"] is False and result["certainty"] == "complete"
    assert result["error_kind"] == error_kind
    assert result["digest_checked_before_and_after"] is False
    assert "content" not in result


def test_postcompletion_inventory_timeout_still_frees_local_slot(monkeypatch):
    events, _ = http_fixture(
        monkeypatch,
        [{"models": [model()]}, answer(), {"models": [model()]}],
        headers_delay=65,
        chunked=False,
    )
    result = worker.execute(payload())
    assert result["ok"] is False and result["certainty"] == "complete"
    assert result["error_kind"] == "network_headers_timeout"
    assert len(events["requests"]) == 3


def test_invalid_control_text_cannot_overflow_serialized_result(monkeypatch):
    http_fixture(
        monkeypatch,
        [
            {"models": [model()]},
            answer(message={"role": "assistant", "content": "\0" * worker.MAX_TEXT_BYTES}),
        ],
    )
    result = worker.execute(payload())
    assert result["certainty"] == "complete" and result["error_kind"] == "proposal_invalid"
    assert len(worker.canonical(result)) < worker.MAX_RESULT_BYTES


SAMPLING = {
    "temperature": 0.7,
    "top_p": 0.8,
    "top_k": 20,
    "min_p": 0,
    "repeat_penalty": 1.0,
    "seed": 42,
}


@pytest.mark.parametrize(
    "settings",
    [
        None,
        [],
        {"top_p": 0},
        {"top_p": 1.01},
        {"temperature": -0.1},
        {"temperature": 2.01},
        {"temperature": True},
        {"temperature": "0.7"},
        {"temperature": float("nan")},
        {"temperature": float("inf")},
        {"temperature": -float("inf")},
        {"top_k": 0},
        {"top_k": 101},
        {"top_k": 20.0},
        {"seed": True},
        {"seed": -1},
        {"seed": 2**31},
        {"seed": 42.0},
        {"min_p": -0.1},
        {"min_p": 1.1},
        {"repeat_penalty": -0.1},
        {"repeat_penalty": 2.1},
        {"num_ctx": 32768},
        {"think": True},
        {"presence_penalty": 1.5},
    ],
)
def test_sampling_invalid_at_config_and_isolated_worker(monkeypatch, settings):
    with pytest.raises(AgentError, match="sampling"):
        ollama.validate_config(config(sampling=settings))
    monkeypatch.setattr(
        worker, "request_json", lambda *_a, **_k: pytest.fail("invalid input must not dispatch")
    )
    result = worker.execute(payload(sampling=settings))
    assert result["error_kind"] == "input_invalid"
    assert result["certainty"] == "not_dispatched"


def test_sampling_is_optional_bounded_and_independently_copied():
    original = config()
    assert ollama.validate_config(original) == original
    for temperature in (0, 2):
        settings = {
            "temperature": temperature,
            "top_p": 1,
            "top_k": 100,
            "min_p": 1,
            "repeat_penalty": 2,
            "seed": 2**31 - 1,
        }
        assert worker.sampling_options(settings) == settings
    source = {"top_p": 0.8}
    validated = ollama.validate_config(config(sampling=source))
    source["top_p"] = 0.2
    assert validated["sampling"] == {"temperature": 0, "top_p": 0.8}


def test_sampling_options_reach_http_and_response_provenance(monkeypatch):
    events, _ = http_fixture(monkeypatch, [{"models": [model()]}, answer(), {"models": [model()]}])
    result = worker.execute(payload(sampling=SAMPLING))
    assert result["ok"] is True
    body = json.loads(events["requests"][1][2])
    expected = {"num_ctx": 8192, "num_predict": 2048, **SAMPLING}
    assert body["options"] == expected
    assert result["request_options"] == expected
    assert body["think"] is False and body["stream"] is False
    assert body["keep_alive"] == "5m"


@pytest.mark.parametrize("num_ctx", [8193, 16384, 32768])
def test_expanded_context_is_allowed_by_config_and_worker(num_ctx):
    assert ollama.validate_config(config(num_ctx=num_ctx))["num_ctx"] == num_ctx
    body = json.loads(worker.prepare_body(payload(num_ctx=num_ctx)))
    assert body["options"]["num_ctx"] == num_ctx
    assert body["options"]["num_predict"] == 2048
    assert body["stream"] is False and body["think"] is False


def test_expanded_context_admits_more_source_but_keeps_prompt_limit():
    request = payload(num_ctx=32768)
    request["excerpts"][0]["content"] = "x" * 12000
    body = worker.prepare_body(request)
    assert "x" * 12000 in json.loads(body)["messages"][1]["content"]
    request["num_ctx"] = 8192
    with pytest.raises(worker.OllamaFailure, match="context_too_large"):
        worker.prepare_body(request)
    request["num_ctx"] = 32768
    request["excerpts"][0]["content"] = "x" * 32000
    with pytest.raises(worker.OllamaFailure, match="context_too_large"):
        worker.prepare_body(request)


@pytest.mark.parametrize(
    "changes",
    [
        {"think": None},
        {"think": 1},
        {"think": 0},
        {"think": "true"},
        {"think": "xhigh"},
        {"think": "LOW"},
        {"think": []},
        {"think": {}},
        {"timeout_seconds": None},
        {"timeout_seconds": True},
        {"timeout_seconds": 30.0},
        {"timeout_seconds": "600"},
        {"timeout_seconds": 29},
        {"timeout_seconds": 601},
    ],
)
def test_thinking_controls_rejected_by_config_and_standalone_worker(monkeypatch, changes):
    with pytest.raises(AgentError, match="thinking or timeout"):
        ollama.validate_config(config(**changes))
    monkeypatch.setattr(
        worker, "request_json", lambda *_a, **_k: pytest.fail("invalid controls must not dispatch")
    )
    result = worker.execute(payload(**changes))
    assert result["certainty"] == "not_dispatched"
    assert result["error_kind"] == "input_invalid"


@pytest.mark.parametrize("think", [False, True, "low", "medium", "high", "max"])
@pytest.mark.parametrize("timeout", [30, 600])
def test_thinking_modes_and_deadline_bounds_survive_config_and_body(think, timeout):
    settings = config(think=think, timeout_seconds=timeout, num_ctx=32768, num_predict=8192)
    assert ollama.validate_config(settings) == settings
    document = json.loads(
        worker.prepare_body(
            payload(
                **{
                    key: settings[key]
                    for key in ("think", "timeout_seconds", "num_ctx", "num_predict")
                }
            )
        )
    )
    assert document["think"] == think
    assert type(document["think"]) is type(think)
    assert document["options"]["num_predict"] == 8192
    assert "timeout_seconds" not in document and "timeout_seconds" not in document["options"]


def test_extended_frozen_deadline_bounds_alarm_and_all_http_and_retains_counts(monkeypatch):
    response = answer(message={"role": "assistant", "content": "界é", "thinking": "🙂abc"})
    events, clock = http_fixture(
        monkeypatch,
        [{"models": [model()]}, response, {"models": [model()]}],
        headers_delay=70,
        chunked=False,
    )
    alarms = []
    original = worker.deadline_alarm

    @contextlib.contextmanager
    def record(seconds):
        alarms.append(seconds)
        with original(seconds):
            yield

    monkeypatch.setattr(worker, "deadline_alarm", record)
    result = worker.execute(
        payload(think="high", timeout_seconds=600, num_ctx=32768, num_predict=8192)
    )
    assert result["ok"] is True
    assert alarms == [600] and clock["now"] == 310
    assert max(events["timeouts"]) == 600
    assert json.loads(events["requests"][1][2])["think"] == "high"
    assert result["request_controls"] == {"think": "high", "timeout_seconds": 600}
    assert result["request_options"]["num_predict"] == 8192
    assert result["response_lengths"] == {
        "thinking_characters": 4,
        "thinking_bytes": 7,
        "answer_characters": 2,
        "answer_bytes": 5,
    }
    assert "🙂abc" not in json.dumps(result, ensure_ascii=False)
    assert result["metrics"]["eval_count"] == response["eval_count"]


@pytest.mark.parametrize("settings,timeout", [({}, 180), ({"timeout_seconds": 30}, 30)])
def test_default_and_shorter_whole_job_deadlines_leave_uncertain_dispatch(
    monkeypatch, settings, timeout
):
    events, clock = http_fixture(
        monkeypatch, [{"models": [model()]}, answer()], headers_delay=timeout * 0.6, chunked=False
    )
    result = worker.execute(payload(**settings))
    assert result["certainty"] == "unknown"
    assert result["error_kind"] == "network_headers_timeout"
    assert clock["now"] == 100 + timeout
    assert len(events["requests"]) == 2
    assert result["request_controls"] == {"think": False, "timeout_seconds": timeout}


@pytest.mark.parametrize("reason,content", [("length", ""), ("stop", ""), ("length", "unfinished")])
def test_exhausted_reasoning_records_lengths_and_metrics_without_retaining_thoughts(
    monkeypatch, reason, content
):
    thoughts = "Private reasoning 界" * 3000
    response = answer(
        done_reason=reason,
        message={"role": "assistant", "content": content, "thinking": thoughts},
        eval_count=8192,
    )
    http_fixture(monkeypatch, [{"models": [model()]}, response])
    result = worker.execute(payload(think=True, num_ctx=32768, num_predict=8192))
    assert result["ok"] is False and result["certainty"] == "complete"
    assert result["error_kind"] == "proposal_invalid"
    assert result["done_reason"] == reason
    assert result["metrics"]["eval_count"] == 8192
    assert result["response_lengths"] == {
        "thinking_characters": len(thoughts),
        "thinking_bytes": len(thoughts.encode()),
        "answer_characters": len(content),
        "answer_bytes": len(content.encode()),
    }
    assert "Private reasoning" not in json.dumps(result)
    assert "content" not in result
    assert len(worker.canonical(result)) < worker.MAX_RESULT_BYTES


@pytest.mark.parametrize("thinking", [None, 3, [], {}, "\ud800"])
def test_malformed_thinking_is_bounded_known_failure(monkeypatch, thinking):
    http_fixture(
        monkeypatch,
        [
            {"models": [model()]},
            answer(message={"role": "assistant", "content": "answer", "thinking": thinking}),
        ],
    )
    result = worker.execute(payload(think=True))
    assert result["certainty"] == "complete" and result["error_kind"] == "proposal_invalid"
    assert result["response_lengths"]["thinking_bytes"] is None
    assert result["response_lengths"]["answer_bytes"] == 6
    assert result["metrics"]["eval_count"] == 10
    assert len(worker.canonical(result)) < worker.MAX_RESULT_BYTES
