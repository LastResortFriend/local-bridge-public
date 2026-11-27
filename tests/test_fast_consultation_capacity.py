"""Expanded advice survives durable receipts, replay and the result envelope."""

import copy
import json

import pytest

from scripts import lbfast_advisor as provider
from scripts import lbfast_consultation as accounting
from scripts.lbfast_github import MAX_RESULT_BYTES
from tests.test_fast_consultation import harness as harness  # noqa: PLC0414 -- pytest fixture
from tests.test_fast_consultation import issue, result


def test_expanded_answer_survives_publication_and_lost_reply_without_second_call(
    harness, monkeypatch
):
    restart, _, _, calls, comments, closed, _ = harness
    original = provider.consult
    answer = "x" * provider.MAX_TEXT_BYTES

    def large(*args):
        value = original(*args)
        value["text"] = answer
        return value

    monkeypatch.setattr(provider, "consult", large)
    agent = restart()
    publish = agent.comment

    def lose_once(number, value):
        if value.get("outcome") == "completed":
            raise OSError("fixture lost reply")
        publish(number, value)

    monkeypatch.setattr(agent, "comment", lose_once)
    with pytest.raises(OSError, match="fixture lost reply"):
        agent.process(issue())
    assert len(calls) == 1
    assert closed == []
    restart().process(issue())
    reply = result(comments)
    assert reply["text"] == answer
    assert reply["ok"] is True
    assert reply["outcome"] == "completed"
    assert reply["accounted_usd"] == "0.03"
    assert reply["usage_complete"] is True
    assert reply["replayed"] is True
    assert len(comments[-1][1].encode()) <= MAX_RESULT_BYTES
    assert len(calls) == 1
    assert closed == [501]


def test_maximum_expanded_receipts_and_retained_runs_fit_ledger_and_reload(harness):
    restart, repo, _, calls, _, _, _ = harness
    agent = restart()
    state = agent.load_consultation_state()
    run_key = "local-bridge/selfdev.optimizer/run-0"
    state["runs"] = {
        f"local-bridge/selfdev.optimizer/run-{number}": {
            "day": state["day"],
            "calls": 1,
            "accounted_usd": "0.03",
        }
        for number in range(accounting.MAX_RUNS)
    }
    reply = accounting._bounded_reply(
        {
            "operation": "consult",
            "advisory": True,
            "ok": True,
            "outcome": "completed",
            "head": "a" * 40,
            "text": "測" * 10000,
            "usage_complete": True,
            "usage": {"prompt_tokens": 100, "completion_tokens": 10000, "total_tokens": 10100},
            "accounted_usd": "0.03",
        }
    )
    assert accounting.MAX_REPLY_BYTES - 6 <= len(accounting._encoded(reply))
    assert reply["ok"] is False and reply["outcome"] == "incomplete"
    for number in range(501, 501 + accounting.MAX_RECEIPTS):
        state["receipts"][str(number)] = {
            "day": state["day"],
            "run_key": run_key,
            "reservation_usd": "0.10",
            "phase": "finished",
            "reply": copy.deepcopy(reply),
        }
    agent.save_consultation_state(state)
    size = (repo / ".git/lbfast-advisor-state.json").stat().st_size
    assert 4 * 1024 * 1024 < size < accounting.MAX_STATE_BYTES
    restored = restart()
    assert restored.load_consultation_state() == state
    saved = restored.pending_consultation_result(501)
    assert saved["text"] == reply["text"]
    assert saved["usage_complete"] is True
    assert saved["accounted_usd"] == "0.03"
    assert calls == []


def test_existing_small_v1_ledger_remains_readable_without_migration(harness):
    restart, repo, _, calls, _, _, _ = harness
    agent = restart()
    legacy = {
        "version": 1,
        "day": "2026-09-08",
        "calls": 1,
        "accounted_usd": "0.10",
        "runs": {},
        "receipts": {
            "501": {
                "day": "2026-09-08",
                "run_key": "local-bridge/selfdev.optimizer/legacy",
                "reservation_usd": "0.10",
                "phase": "reserved",
                "reply": {
                    "operation": "consult",
                    "advisory": True,
                    "ok": False,
                    "outcome": "unknown",
                    "accounted_usd": "0.10",
                    "text": "",
                },
            }
        },
    }
    path = repo / ".git/lbfast-advisor-state.json"
    path.write_text(json.dumps(legacy))
    assert agent.load_consultation_state() == legacy
    saved = agent.pending_consultation_result(501)
    assert saved["outcome"] == "unknown"
    assert saved["accounted_usd"] == "0.10"
    assert calls == []


def test_status_reports_effective_capacities_without_reserving_or_calling(harness):
    restart, _, config, calls, _, _, _ = harness
    agent = restart()
    status = agent.advisor_status()
    capacities = status["capacities"]
    assert capacities["max_context_bytes"] == 256 * 1024
    assert capacities["max_source_blob_bytes"] == 2 * 1024 * 1024
    assert capacities["max_excerpts"] == 32
    assert capacities["max_lines_per_excerpt"] == 4000
    assert capacities["max_objective_bytes"] == 8 * 1024
    assert capacities["max_response_bytes"] == 1024 * 1024
    assert capacities["max_advisory_text_bytes"] == 32 * 1024
    assert capacities["max_receipt_bytes"] == 48 * 1024
    assert capacities["max_ledger_bytes"] == 8 * 1024 * 1024
    assert capacities["profiles"]["pro"] == {
        "max_output_tokens": 16384,
        "max_serialized_input_bytes": 98267,
    }
    assert "remaining run/day budgets" in capacities["note"]
    assert status["limits"] == config["limits"]
    assert agent.load_consultation_state()["receipts"] == {}
    assert calls == []
