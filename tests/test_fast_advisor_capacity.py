"""Offline boundary checks for advisor context, transport and spending ceilings."""

import json
from decimal import ROUND_CEILING, Decimal

import pytest

from scripts import lbfast_advisor as advisor
from scripts.lbfast_base import AgentError
from tests.test_fast_advisor import KEY, response
from tests.test_fast_advisor import configured as configured  # noqa: PLC0414 -- pytest fixture
from tests.test_fast_advisor import source as source  # noqa: PLC0414 -- pytest fixture
from tests.test_fast_agent import commit_file


def test_full_expanded_context_respects_profile_cost_gates(source, configured):
    repo, request = source
    request["head"] = commit_file(
        repo, "example.py", "x" * advisor.MAX_CONTEXT_BYTES, "full context"
    )
    request["excerpts"][0]["end_line"] = 1
    for profile in ("flash", "pro"):
        request["profile"] = profile
        with pytest.raises(AgentError, match="estimated cost per call"):
            advisor.prepare_consultation(repo, request, configured)


def test_narrow_excerpt_can_use_expanded_blob_without_sending_whole_file(source, configured):
    repo, request = source
    first = "selected = 1\n"
    request["head"] = commit_file(
        repo,
        "example.py",
        first + "x" * (advisor.MAX_BLOB_BYTES - len(first)),
        "large source blob",
    )
    request["excerpts"][0]["end_line"] = 1
    prepared = advisor.prepare_consultation(repo, request, configured)
    selected = json.loads(prepared["payload"]["messages"][1]["content"])
    assert selected["excerpts"][0]["content"] == first
    assert prepared["input_bytes"] < 4096


def test_expanded_line_and_excerpt_counts_remain_bounded(source, configured):
    repo, request = source
    request["head"] = commit_file(
        repo, "example.py", "# x\n" * (advisor.MAX_EXCERPT_LINES + 1), "many lines"
    )
    request["excerpts"][0]["end_line"] = advisor.MAX_EXCERPT_LINES
    assert len(advisor.prepare_consultation(repo, request, configured)["context"]) == 1
    request["excerpts"][0]["end_line"] += 1
    with pytest.raises(AgentError, match="end line"):
        advisor.prepare_consultation(repo, request, configured)
    request["excerpts"] = [
        {"path": "example.py", "start_line": line, "end_line": line}
        for line in range(1, advisor.MAX_EXCERPTS + 1)
    ]
    assert len(advisor.prepare_consultation(repo, request, configured)["context"]) == 32
    request["excerpts"].append({"path": "example.py", "start_line": 33, "end_line": 33})
    with pytest.raises(AgentError, match="tracked excerpts"):
        advisor.prepare_consultation(repo, request, configured)


def test_expanded_objective_counts_utf8_bytes(source, configured):
    repo, request = source
    request["objective"] = "é" * (advisor.MAX_OBJECTIVE_BYTES // 2)
    assert advisor.prepare_consultation(repo, request, configured)["head"] == request["head"]
    request["objective"] += "x"
    with pytest.raises(AgentError, match="objective"):
        advisor.prepare_consultation(repo, request, configured)


def test_expanded_provider_body_discards_large_reasoning_at_exact_boundary(source, configured):
    repo, request = source
    prepared = advisor.prepare_consultation(repo, request, configured)
    document = response()
    message = document["choices"][0]["message"]
    message["reasoning_content"] = ""
    message["reasoning_content"] = "r" * (
        advisor.MAX_RESPONSE_BYTES - len(json.dumps(document).encode())
    )
    raw = json.dumps(document).encode()
    assert len(raw) == advisor.MAX_RESPONSE_BYTES
    answer = advisor.consult(prepared, KEY, lambda *_: (200, raw))
    assert answer["ok"] is True
    assert answer["usage"]["reasoning_tokens"] == 10
    assert "reasoning_content" not in answer
    assert len(json.dumps(answer)) < 4096
    failed = advisor.consult(prepared, KEY, lambda *_: (200, raw + b" "))
    assert failed["outcome"] == "unknown"
    assert failed["error_kind"] == "response_too_large"


@pytest.mark.parametrize("extra", [0, 1])
def test_expanded_final_text_boundary_marks_only_clipping_incomplete(source, configured, extra):
    repo, request = source
    prepared = advisor.prepare_consultation(repo, request, configured)
    document = response()
    document["choices"][0]["message"]["content"] = "x" * (advisor.MAX_TEXT_BYTES + extra)
    answer = advisor.consult(prepared, KEY, lambda *_: (200, json.dumps(document).encode()))
    assert len(answer["text"].encode()) == 32 * 1024
    assert answer["ok"] is (extra == 0)
    assert answer["outcome"] == ("completed" if extra == 0 else "incomplete")
    assert answer["text_truncated"] is bool(extra)


@pytest.mark.parametrize("cap", ["0.20", "0.20000001", "0.20000099"])
def test_reported_profile_input_ceiling_matches_rounded_reservation(configured, cap):
    configured["limits"]["max_call_usd"] = cap
    capacities = advisor.consultation_capacities(configured)
    assert capacities["profiles"]["pro"]["max_serialized_input_bytes"] == 98267
    assert capacities["profiles"]["flash"]["max_serialized_input_bytes"] == 253841
    for name, capacity in capacities["profiles"].items():
        profile = configured["profiles"][name]

        def reservation(size, profile=profile):
            return (
                (
                    Decimal(size + advisor.INPUT_FORMAT_ALLOWANCE_BYTES)
                    * Decimal(profile["input_usd_per_million"])
                    + Decimal(profile["max_output_tokens"])
                    * Decimal(profile["output_usd_per_million"])
                )
                / 1_000_000
            ).quantize(Decimal("0.000001"), rounding=ROUND_CEILING)

        ceiling = capacity["max_serialized_input_bytes"]
        assert reservation(ceiling) <= Decimal(cap)
        assert reservation(ceiling + 1) > Decimal(cap)


def test_capacity_observation_does_not_inflate_unaffordable_profile(configured):
    configured["limits"]["max_call_usd"] = "0.001"
    capacities = advisor.consultation_capacities(configured)
    assert capacities["profiles"]["pro"]["max_serialized_input_bytes"] == 0
    assert capacities["profiles"]["pro"]["max_output_tokens"] == 16384
