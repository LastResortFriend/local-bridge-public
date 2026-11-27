"""Larger result envelopes retain evidence without overstating advisory completion."""

import copy
import json

import pytest

from scripts.lbfast_github import MAX_RESULT_BYTES, is_final_result, result_body


def decode(result):
    body = result_body(result)
    assert len(body.encode("utf-8")) <= MAX_RESULT_BYTES
    return body, json.loads(body.split("```json\n", 1)[1].split("\n```", 1)[0])


def consultation(**changes):
    return {
        "ok": True,
        "issue": 951,
        "operation": "consult",
        "workspace": "local-bridge",
        "github_repo": "owner/repo",
        "head": "a" * 40,
        "worker": "selfdev.integrator",
        "run": "capacity-review-01",
        "profile": "pro",
        "requested_model": "deepseek-v4-pro",
        "returned_model": "deepseek-v4-pro",
        "provider_id": "chatcmpl-capacity-review-01",
        "advisory": True,
        "outcome": "completed",
        "finish_reason": "stop",
        "usage_complete": True,
        "usage": {
            "prompt_tokens": 200,
            "completion_tokens": 800,
            "total_tokens": 1000,
            "prompt_cache_hit_tokens": 150,
            "prompt_cache_miss_tokens": 50,
            "reasoning_tokens": 600,
        },
        "estimated_cost_usd": "0.003",
        "accounted_usd": "0.003",
        "text": "A complete advisory answer.",
        **changes,
    }


@pytest.mark.parametrize(
    "text", ["advisory " * 15000, "🦉" * 15000, "\x00" * 15000, "\ud800" * 15000]
)
def test_oversized_advice_preserves_paid_identity_and_marks_incomplete(text):
    result = consultation(text=text)
    original = copy.deepcopy(result)
    body, actual = decode(result)
    assert actual["ok"] is False
    assert actual["outcome"] == "incomplete"
    assert actual["result_truncated"] is True
    assert actual["text_truncated"] is True
    assert actual["text"] and text.startswith(actual["text"])
    assert len(actual["text"]) < len(text)
    for key in (
        "issue",
        "operation",
        "workspace",
        "github_repo",
        "head",
        "worker",
        "run",
        "profile",
        "requested_model",
        "returned_model",
        "provider_id",
        "advisory",
        "finish_reason",
        "usage_complete",
        "usage",
        "estimated_cost_usd",
        "accounted_usd",
    ):
        assert actual[key] == result[key]
    assert is_final_result(body)
    assert result == original


def test_clipped_extra_metadata_keeps_complete_advisory_text_complete():
    result = consultation(extra="x" * MAX_RESULT_BYTES)
    _body, actual = decode(result)
    assert actual["result_truncated"] is True
    assert actual["ok"] is True
    assert actual["outcome"] == "completed"
    assert actual["text"] == result["text"]
    assert not actual.get("text_truncated", False)


@pytest.mark.parametrize("pending", [False, True])
def test_oversized_unknown_or_reserved_call_keeps_uncertainty_and_cost(pending):
    result = consultation(
        ok=False,
        outcome="reserved" if pending else "unknown",
        usage=None,
        usage_complete=False,
        estimated_cost_usd=None,
        accounted_usd="0.132841",
        error_kind="whole_request_timeout",
        error="Whole-request deadline; password=example-secret; outcome may have incurred charges",
        replayed=True,
        extra="x" * MAX_RESULT_BYTES,
        text="",
        **({"consultation_pending": True} if pending else {}),
    )
    body, actual = decode(result)
    for key in (
        "ok",
        "outcome",
        "usage",
        "usage_complete",
        "estimated_cost_usd",
        "accounted_usd",
        "error_kind",
        "replayed",
    ):
        assert actual[key] == result[key]
    assert is_final_result(body) is not pending
    assert "example-secret" not in body
    assert "outcome may have incurred charges" in actual["error"]


def test_fallback_cannot_report_completed_advice_without_text():
    result = consultation(extra="x" * MAX_RESULT_BYTES)
    del result["text"]
    _body, actual = decode(result)
    assert actual["ok"] is False
    assert actual["outcome"] == "incomplete"
