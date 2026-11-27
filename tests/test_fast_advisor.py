"""Offline provider fixtures and real-Git source-confinement checks."""

import json
import subprocess
from pathlib import Path

import pytest

from scripts import lbfast_advisor as advisor
from scripts.lbfast_base import AgentError
from tests.test_fast_agent import commit_file, init_repo

KEY = "sk-offline-fixture-00000000000000000000"
CONFIG = Path(__file__).resolve().parents[1] / "config" / "advisors.json"


@pytest.fixture
def configured():
    config = advisor.load_advisor_config(CONFIG)
    config["enabled"] = True
    return config


@pytest.fixture
def source(tmp_path):
    repo = init_repo(tmp_path)
    head = commit_file(repo, "example.py", "first = 1\nsecond = 2\n", "source")
    request = {
        "version": 3,
        "op": "consult",
        "workspace": "local-bridge-builder-a",
        "worker": "selfdev.builder-a",
        "run": "run-unique-1",
        "head": head,
        "profile": "pro",
        "objective": "Find a concrete bug in these exact lines.",
        "excerpts": [{"path": "example.py", "start_line": 1, "end_line": 2}],
    }
    return repo, request


def response(**updates):
    result = {
        "id": "fixture-123",
        "model": "deepseek-v4-pro",
        "choices": [
            {
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": "Check the boundary condition."},
            }
        ],
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": 20,
            "total_tokens": 120,
            "prompt_cache_hit_tokens": 80,
            "prompt_cache_miss_tokens": 20,
            "completion_tokens_details": {"reasoning_tokens": 10},
        },
    }
    result.update(updates)
    return result


def invoke(source, configured, document=None, transport=None):
    repo, request = source
    prepared = advisor.prepare_consultation(repo, request, configured)
    transport = transport or (lambda body, key: (200, json.dumps(document or response()).encode()))
    return advisor.consult(prepared, KEY, transport)


def test_checked_in_configuration_disables_paid_calls_by_default():
    config = advisor.load_advisor_config(CONFIG)
    assert config["enabled"] is False
    assert config["limits"] == {
        "max_calls_per_run": 3,
        "max_calls_per_day": 6,
        "max_call_usd": "0.20",
        "max_run_usd": "0.50",
        "max_day_usd": "1.00",
    }
    assert config["profiles"] == {
        "flash": {
            "model": "deepseek-v4-flash",
            "reasoning_effort": "high",
            "max_output_tokens": 65536,
            "input_usd_per_million": "0.44",
            "cached_input_usd_per_million": "0.014",
            "output_usd_per_million": "1.32",
        },
        "pro": {
            "model": "deepseek-v4-pro",
            "reasoning_effort": "high",
            "max_output_tokens": 16384,
            "input_usd_per_million": "1.32",
            "cached_input_usd_per_million": "0.044",
            "output_usd_per_million": "3.96",
        },
    }


@pytest.mark.parametrize("value", ["low", "medium", "high", "max"])
def test_configuration_accepts_only_supported_reasoning_efforts(configured, value):
    configured["profiles"]["flash"]["reasoning_effort"] = value
    advisor.validate_config(configured)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "MEDIUM",
        "Medium",
        " medium",
        "medium ",
        "none",
        "extreme",
        None,
        3,
        True,
        ["medium"],
        {"value": "medium"},
    ],
)
def test_configuration_refuses_other_reasoning_efforts_and_types(configured, value):
    configured["profiles"]["flash"]["reasoning_effort"] = value
    with pytest.raises(AgentError, match="reasoning effort"):
        advisor.validate_config(configured)


@pytest.mark.parametrize(
    "field,value",
    [
        ("version", True),
        ("enabled", "true"),
        ("endpoint", "https://example.invalid"),
        ("profiles", {}),
        ("limits", {}),
    ],
)
def test_configuration_refuses_unbounded_or_connection_fields(configured, field, value):
    configured[field] = value
    with pytest.raises(AgentError):
        advisor.validate_config(configured)


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-1", 1.5, "0", "1001", "1e3"])
def test_configuration_costs_are_finite_positive_decimal_strings(configured, value):
    configured["limits"]["max_day_usd"] = value
    with pytest.raises(AgentError):
        advisor.validate_config(configured)


def test_configuration_refuses_output_above_supported_ceiling(configured):
    configured["profiles"]["flash"]["max_output_tokens"] = 65537
    with pytest.raises(AgentError, match="maximum output"):
        advisor.validate_config(configured)


def test_configuration_refuses_symlink_nonregular_and_oversized(tmp_path):
    link = tmp_path / "link"
    link.symlink_to(CONFIG)
    for path in (link, tmp_path):
        with pytest.raises(AgentError):
            advisor.load_advisor_config(path)
    large = tmp_path / "large"
    large.write_bytes(b" " * (16 * 1024 + 1))
    with pytest.raises(AgentError, match="size"):
        advisor.load_advisor_config(large)


def test_preparation_reads_immutable_blob_instead_of_uncommitted_worktree(source, configured):
    repo, request = source
    (repo / "example.py").write_text("PRIVATE WORKTREE CONTENT\n")
    prepared = advisor.prepare_consultation(repo, request, configured)
    payload = json.dumps(prepared["payload"])
    assert "first = 1" in payload and "PRIVATE WORKTREE" not in payload
    assert prepared["head"] == request["head"]
    assert prepared["estimated_max_usd"] != "0"
    assert "tools" not in prepared["payload"] and "tool_choice" not in prepared["payload"]
    assert prepared["payload"]["max_tokens"] == 16384


@pytest.mark.parametrize(
    "field,value",
    [
        ("head", "HEAD"),
        ("head", "f" * 40),
        ("profile", "arbitrary-model"),
        ("reasoning_effort", "max"),
        ("api_key", KEY),
        ("endpoint", "https://example.invalid"),
        ("run", ""),
        ("objective", "x" * (advisor.MAX_OBJECTIVE_BYTES + 1)),
        ("excerpts", []),
    ],
)
def test_requests_cannot_change_connection_or_unpin_context(source, configured, field, value):
    repo, request = source
    request[field] = value
    with pytest.raises(AgentError):
        advisor.prepare_consultation(repo, request, configured)


@pytest.mark.parametrize(
    "path",
    [
        "../key.py",
        "/tmp/key.py",
        ".git/config",
        ".env",
        "secrets/key.txt",
        "-flag.py",
        "missing.py",
        "example.py/child.txt",
    ],
)
def test_excerpts_reject_unsafe_or_untracked_paths(source, configured, path):
    repo, request = source
    request["excerpts"][0]["path"] = path
    with pytest.raises(AgentError):
        advisor.prepare_consultation(repo, request, configured)


def test_tracked_symlink_rejected_even_when_target_is_text(source, configured):
    repo, request = source
    (repo / "link.py").symlink_to("example.py")
    subprocess.run(["git", "add", "link.py"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "symlink"], cwd=repo, check=True, capture_output=True)
    request["head"] = advisor._git(repo, "rev-parse", "HEAD").decode().strip()
    request["excerpts"] = [{"path": "link.py", "start_line": 1, "end_line": 1}]
    with pytest.raises(AgentError, match="regular"):
        advisor.prepare_consultation(repo, request, configured)


@pytest.mark.parametrize(
    "content", ["binary\x00\n", "x" * (advisor.MAX_BLOB_BYTES + 1)], ids=["binary", "oversized"]
)
def test_binary_or_large_tracked_blob_never_becomes_context(source, configured, content):
    repo, request = source
    request["head"] = commit_file(repo, "example.py", content, "ineligible")
    request["excerpts"][0]["end_line"] = 1
    with pytest.raises(AgentError):
        advisor.prepare_consultation(repo, request, configured)


def test_context_line_and_combined_byte_limits(source, configured):
    repo, request = source
    request["excerpts"][0]["end_line"] = 3
    with pytest.raises(AgentError, match="line range"):
        advisor.prepare_consultation(repo, request, configured)
    request["head"] = commit_file(
        repo, "example.py", "x" * (advisor.MAX_CONTEXT_BYTES + 1), "large excerpt"
    )
    request["excerpts"][0]["end_line"] = 1
    with pytest.raises(AgentError, match="context exceeds"):
        advisor.prepare_consultation(repo, request, configured)


def test_known_secret_patterns_redacted_before_provider_transport(source, configured):
    repo, request = source
    request["head"] = commit_file(repo, "example.py", f"key = '{KEY}'\n", "fixture")
    request["excerpts"][0]["end_line"] = 1
    prepared = advisor.prepare_consultation(repo, request, configured)
    assert KEY not in json.dumps(prepared)
    assert prepared["context"][0]["redacted"] is True


@pytest.mark.parametrize("start,end", [(2, 2), (3, 3), (3, 4), (4, 4), (1, 5)])
def test_partial_private_key_ranges_rejected_using_complete_blob(source, configured, start, end):
    repo, request = source
    request["head"] = commit_file(
        repo,
        "example.py",
        "before = 1\n"
        'key = """-----BEGIN PRIVATE KEY-----\n'
        "MIIESyntheticPrivateKeyBodyNotARealCredential\n"
        '-----END PRIVATE KEY-----"""\n'
        "after = 2\n",
        "private key fixture",
    )
    request["excerpts"][0].update(start_line=start, end_line=end)
    with pytest.raises(AgentError, match="private-key block"):
        advisor.prepare_consultation(repo, request, configured)


def test_private_key_filter_preserves_nonintersecting_source_line_ranges(source, configured):
    repo, request = source
    request["head"] = commit_file(
        repo,
        "example.py",
        "before = 1\n"
        'key = """-----BEGIN RSA PRIVATE KEY-----\n'
        "MIIESyntheticPrivateKeyBodyNotARealCredential\n"
        '-----END RSA PRIVATE KEY-----"""\n'
        "after = 2\n",
        "private key fixture",
    )
    request["excerpts"] = [
        {"path": "example.py", "start_line": 1, "end_line": 1},
        {"path": "example.py", "start_line": 5, "end_line": 5},
    ]
    prepared = advisor.prepare_consultation(repo, request, configured)
    sources = json.loads(prepared["payload"]["messages"][1]["content"])["excerpts"]
    assert [(item["start_line"], item["content"]) for item in sources] == [
        (1, "before = 1\n"),
        (5, "after = 2\n"),
    ]
    assert "SyntheticPrivateKeyBody" not in json.dumps(prepared)


def test_unterminated_private_key_body_range_rejected(source, configured):
    repo, request = source
    request["head"] = commit_file(
        repo,
        "example.py",
        "-----BEGIN OPENSSH PRIVATE KEY-----\nSyntheticPrivateKeyBody\n",
        "truncated private key fixture",
    )
    request["excerpts"][0].update(start_line=2, end_line=2)
    with pytest.raises(AgentError, match="private-key block"):
        advisor.prepare_consultation(repo, request, configured)


def test_success_records_cache_reasoning_usage_and_conservative_cost(source, configured):
    result = invoke(source, configured)
    assert result["ok"] and result["outcome"] == "completed"
    assert result["advisory"] and result["usage_complete"]
    assert result["usage"]["reasoning_tokens"] == 10
    assert result["estimated_cost_usd"] == "0.000110"
    assert result["requested_model"] == "deepseek-v4-pro"


@pytest.mark.parametrize(
    ("profile", "expected_effort"),
    [("flash", "high"), ("pro", "high")],
)
def test_payload_uses_exact_configured_reasoning_effort(
    source, configured, profile, expected_effort
):
    repo, request = source
    request["profile"] = profile
    prepared = advisor.prepare_consultation(repo, request, configured)
    assert prepared["payload"]["reasoning_effort"] == expected_effort


def test_flash_profile_uses_64k_output_headroom(source, configured):
    repo, request = source
    request["profile"] = "flash"
    prepared = advisor.prepare_consultation(repo, request, configured)
    assert prepared["payload"]["model"] == "deepseek-v4-flash"
    assert prepared["payload"]["reasoning_effort"] == "high"
    assert prepared["payload"]["max_tokens"] == 65536
    assert prepared["max_output_tokens"] == 65536
    assert configured["limits"]["max_call_usd"] == "0.20"


def test_payload_uses_config_profile_and_never_sends_tools(source, configured):
    calls = []

    def transport(body, key):
        calls.append(json.loads(body))
        assert key == KEY
        return 200, json.dumps(response()).encode()

    invoke(source, configured, transport=transport)
    assert len(calls) == 1
    assert calls[0]["model"] == "deepseek-v4-pro"
    assert calls[0]["thinking"] == {"type": "enabled"}
    assert calls[0]["reasoning_effort"] == "high"
    assert not {"tools", "tool_choice", "api_key", "endpoint"} & calls[0].keys()


@pytest.mark.parametrize(
    "usage", [None, {}, {"prompt_tokens": 100}, {"prompt_tokens": True}, {"prompt_tokens": -1}]
)
def test_missing_or_bad_usage_is_unknown_never_false_zero(source, configured, usage):
    result = invoke(source, configured, response(usage=usage))
    assert result["ok"]
    assert not result["usage_complete"]
    assert result["estimated_cost_usd"] is None
    assert result["usage"]["completion_tokens"] is None


def test_inconsistent_usage_retained_without_claiming_reliable_cost(source, configured):
    document = response()
    document["usage"]["total_tokens"] = 999
    result = invoke(source, configured, document)
    assert result["usage"]["total_tokens"] == 999
    assert not result["usage_complete"] and result["estimated_cost_usd"] is None


@pytest.mark.parametrize("reason", ["length", "content_filter", "insufficient_system_resource"])
def test_nonstop_finish_does_not_claim_complete_answer(source, configured, reason):
    document = response()
    document["choices"][0]["finish_reason"] = reason
    result = invoke(source, configured, document)
    assert not result["ok"] and result["outcome"] == "incomplete"
    assert result["usage_complete"]


def test_tool_call_rejected_and_reasoning_trace_not_retained(source, configured):
    document = response()
    message = document["choices"][0]["message"]
    message["tool_calls"] = [{"function": {"name": "danger", "arguments": "DO NOT EXECUTE"}}]
    message["reasoning_content"] = "private intermediate reasoning"
    result = invoke(source, configured, document)
    assert not result["ok"] and result["outcome"] == "rejected"
    assert "DO NOT EXECUTE" not in json.dumps(result)
    assert "private intermediate" not in json.dumps(result)


def test_output_secret_redacted_before_clipping_and_clipped_answer_incomplete(source, configured):
    document = response()
    document["choices"][0]["message"]["content"] = KEY + "x" * (advisor.MAX_TEXT_BYTES + 1)
    result = invoke(source, configured, document)
    assert KEY not in result["text"]
    assert result["text_truncated"] and not result["ok"]
    assert len(result["text"].encode()) <= advisor.MAX_TEXT_BYTES


@pytest.mark.parametrize("status", [301, 302, 400, 401, 402, 429, 500, 503])
def test_http_errors_are_one_ambiguous_attempt_without_body_echo(source, configured, status):
    calls = []

    def transport(body, key):
        calls.append(body)
        return status, f"secret={KEY}".encode()

    result = invoke(source, configured, transport=transport)
    assert len(calls) == 1 and result["outcome"] == "unknown"
    assert result["http_status"] == status and KEY not in json.dumps(result)
    assert result["estimated_cost_usd"] is None


@pytest.mark.parametrize(
    "payload",
    [b"not-json", b"[]", b"{}", b"x" * (advisor.MAX_RESPONSE_BYTES + 1)],
    ids=["nonjson", "array", "empty", "oversized"],
)
def test_malformed_or_oversized_reply_retains_ambiguous_accounting(source, configured, payload):
    result = invoke(source, configured, transport=lambda *_: (200, payload))
    assert result["outcome"] == "unknown" and not result["ok"]


def test_timeout_is_not_retried_and_exception_message_is_not_exposed(source, configured):
    calls = []

    def transport(*_):
        calls.append(1)
        raise TimeoutError(KEY)

    result = invoke(source, configured, transport=transport)
    assert calls == [1] and result["outcome"] == "unknown"
    assert KEY not in json.dumps(result)


def test_api_key_uses_only_fixed_environment_name(monkeypatch):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setenv("OTHER_API_KEY", KEY)
    with pytest.raises(AgentError, match="absent"):
        advisor.load_api_key()
    monkeypatch.setenv("DEEPSEEK_API_KEY", KEY)
    assert advisor.load_api_key() == KEY
    monkeypatch.setenv("DEEPSEEK_API_KEY", "bad\nheader")
    with pytest.raises(AgentError):
        advisor.load_api_key()


def test_https_transport_fixed_endpoint_refuses_redirect_and_closes(monkeypatch):
    calls = []

    class Connection:
        sock = None

        def __init__(self, host, timeout):
            calls.append((host, timeout))
            self.sock = self

        def connect(self):
            pass

        def settimeout(self, value):
            pass

        def request(self, method, path, body, headers):
            calls.append((method, path, headers))

        def getresponse(self):
            return type("Response", (), {"status": 302, "close": lambda self: None})()

        def close(self):
            calls.append("closed")

    monkeypatch.setattr(advisor.http.client, "HTTPSConnection", Connection)
    assert advisor._https_request(b"{}", KEY) == (302, b"")
    assert calls[0] == ("api.deepseek.com", 10)
    assert calls[1][0:2] == ("POST", "/chat/completions")
    assert calls[-1] == "closed"


def test_total_deadline_terminates_worker_even_before_dns_returns(monkeypatch):
    events = []

    class Endpoint:
        def poll(self, timeout):
            events.append(("poll", timeout))
            return False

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

        def kill(self):
            events.append("kill")

        def join(self, timeout):
            events.append(("join", timeout))

        def close(self):
            events.append("close")

    class Context:
        def Pipe(self, duplex):
            assert duplex is False
            return Endpoint(), Endpoint()

        def Process(self, target, args, daemon):
            assert target is advisor._network_worker and daemon is True
            return Process()

    monkeypatch.setattr(advisor.multiprocessing, "get_context", lambda method: Context())
    with pytest.raises(TimeoutError):
        advisor.fixed_https_transport(b"{}", KEY)
    assert ("poll", 300) in events
    assert "terminate" in events and "kill" in events and events[-1] == "close"
