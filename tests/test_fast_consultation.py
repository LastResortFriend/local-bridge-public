"""Paid-call accounting and original-Issue replay, entirely offline."""

import copy
import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import lbfast_advisor as provider
from scripts import lbfast_consultation as accounting
from scripts import lbfast_github as transport
from scripts.lbfast_advisor import consult as parse_provider_response
from scripts.lbfast_consultation import ConsultationStateError
from scripts.lbfast_github import is_final_result, result_body
from scripts.lbfast_runtime import Agent
from scripts.lbfast_workspaces import WorkspaceSpec


@pytest.fixture
def harness(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "config").mkdir()
    config = json.loads(
        (Path(__file__).parents[1] / "tests/fixtures/advisors-enabled.json").read_text()
    )
    config["enabled"] = True
    (repo / "config/advisors.json").write_text(json.dumps(config))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-private-advisor-key-do-not-persist")
    calls, comments, closed = [], [], []
    clock = ["2026-09-08"]
    prepared = {
        "head": "a" * 40,
        "profile": "flash",
        "context": [{"path": "README.md", "start_line": 1, "end_line": 2}],
        "estimated_max_usd": "0.10",
    }
    monkeypatch.setattr(provider, "prepare_consultation", lambda *_args: prepared)

    def consult(_prepared, _key):
        calls.append(_prepared)
        return {
            "ok": True,
            "advisory": True,
            "outcome": "completed",
            "text": "Check the exact candidate's failure boundary.",
            "usage": {"prompt_tokens": 100, "completion_tokens": 200, "total_tokens": 300},
            "usage_complete": True,
            "estimated_cost_usd": "0.03",
        }

    monkeypatch.setattr(provider, "consult", consult)

    class ImmediateJob:
        def __init__(self, prepared, api_key):
            self.result = provider.consult(prepared, api_key)

    monkeypatch.setattr(
        accounting,
        "dispatch_consultation",
        lambda prepared, api_key: ImmediateJob(prepared, api_key),
    )
    monkeypatch.setattr(accounting, "poll_consultation", lambda job: job.result)
    workspace = WorkspaceSpec("local-bridge", repo, "owner/repo", "test", frozenset())

    def restart():
        agent = Agent(repo, "owner/repo", "test", 5)
        monkeypatch.setattr(agent, "consultation_day", lambda: clock[0])
        monkeypatch.setattr(agent, "require_branch", lambda: None)
        monkeypatch.setattr(agent, "target_agent", lambda _request: (workspace, agent))
        monkeypatch.setattr(agent, "selected_workspace", lambda _request: workspace)
        monkeypatch.setattr(agent, "status", lambda: {"operation": "status", "head": "a" * 40})
        monkeypatch.setattr(
            agent, "completed", lambda n: any(i == n and is_final_result(b) for i, b in comments)
        )
        monkeypatch.setattr(
            agent,
            "consultation_reservation_seen",
            lambda n: any(i == n and '"outcome":"reserved"' in body for i, body in comments),
        )
        monkeypatch.setattr(
            agent, "comment", lambda n, result: comments.append((n, result_body(result)))
        )
        monkeypatch.setattr(agent, "comment_blocked", agent.comment)
        monkeypatch.setattr(agent, "close", closed.append)
        return agent

    return restart, repo, config, calls, comments, closed, clock


def issue(number=501, **changes):
    request = {
        "version": 3,
        "op": "consult",
        "workspace": "local-bridge",
        "worker": "selfdev.optimizer",
        "run": "optimizer-20260908-1",
        "head": "a" * 40,
        "profile": "flash",
        "objective": "Review this candidate",
        "excerpts": [{"path": "README.md", "start_line": 1, "end_line": 2}],
    }
    request.update(changes)
    return {"number": number, "body": json.dumps(request)}


def result(comments):
    return json.loads(comments[-1][1].split("```json\n")[1].split("\n```")[0])


@pytest.mark.parametrize("accepted", [False, True])
@pytest.mark.parametrize("edited_body", [None, "not JSON", '{"version":3,"op":"write"}'])
def test_lost_reply_replays_original_paid_outcome(harness, monkeypatch, accepted, edited_body):
    restart, repo, _, calls, comments, closed, _ = harness
    agent = restart()
    publish = agent.comment

    def fail(number, value):
        if accepted:
            publish(number, value)
        raise OSError("lost reply")

    monkeypatch.setattr(agent, "comment", fail)
    with pytest.raises(OSError, match="lost reply"):
        agent.process(issue())
    assert len(calls) == 1
    assert closed == []
    request = issue()
    if edited_body is not None:
        request["body"] = edited_body
    restarted = restart()
    assert restarted.process(request) is False
    assert len(calls) == 1
    assert len(comments) == 2
    assert closed == [501]
    assert result(comments)["operation"] == "consult"
    assert result(comments)["ok"] is True
    state = restarted.load_consultation_state()
    assert state["receipts"] == {}
    assert state["calls"] == 1
    assert state["accounted_usd"] == "0.03"
    assert "test-private-advisor-key" not in (repo / ".git/lbfast-advisor-state.json").read_text()
    assert restarted.load_coordination_state()["leases"] == {}
    assert not (repo / ".git/lbfast-active-write.json").exists()


@pytest.mark.parametrize("failure", ["acknowledge_consultation", "close"])
def test_publication_cleanup_failure_never_repeats_provider(harness, monkeypatch, failure):
    restart, _, _, calls, comments, closed, _ = harness
    agent = restart()

    def fail(_number):
        raise OSError("cleanup failed")

    monkeypatch.setattr(agent, failure, fail)
    with pytest.raises(OSError, match="cleanup failed"):
        agent.process(issue())
    restart().process(issue())
    assert len(calls) == 1
    assert len(comments) == 2
    assert closed == [501]


def test_background_consultation_does_not_block_unrelated_status(harness, monkeypatch):
    restart, _, _, calls, comments, closed, _ = harness
    job = object()
    monkeypatch.setattr(accounting, "dispatch_consultation", lambda *_args: job)
    monkeypatch.setattr(accounting, "poll_consultation", lambda _job: None)
    agent = restart()

    agent.process(issue())
    assert calls == []
    assert closed == []
    assert len(comments) == 1
    assert result(comments)["outcome"] == "reserved"

    status = {
        "number": 502,
        "body": json.dumps({"version": 3, "op": "status", "workspace": "local-bridge"}),
    }
    agent.process(status)
    assert closed == [502]
    assert result(comments)["operation"] == "status"

    before = list(comments)
    agent.process(issue())
    assert comments == before
    assert agent.consultation_job_active(501)


def test_background_consultation_settles_then_replays_original_issue(harness, monkeypatch):
    restart, _, _, calls, comments, closed, _ = harness
    job = object()
    completed = {
        "ok": True,
        "advisory": True,
        "outcome": "completed",
        "text": "bounded advice",
        "usage": {"prompt_tokens": 100, "completion_tokens": 200, "total_tokens": 300},
        "usage_complete": True,
        "estimated_cost_usd": "0.03",
    }
    polls = [None, completed]
    monkeypatch.setattr(accounting, "dispatch_consultation", lambda *_args: job)
    monkeypatch.setattr(accounting, "poll_consultation", lambda _job: polls.pop(0))
    agent = restart()

    agent.process(issue())
    agent.consultation_tick()
    assert agent.load_consultation_state()["receipts"]["501"]["phase"] == "finished"
    assert not agent.consultation_job_active(501)

    agent.process(issue())
    assert calls == []
    assert closed == [501]
    assert result(comments)["ok"] is True
    assert result(comments)["text"] == "bounded advice"
    assert agent.advisor_status()["day_accounted_usd"] == "0.03"


def test_background_capacity_refuses_before_reservation(harness, monkeypatch):
    restart, _, _, calls, comments, closed, _ = harness
    agent = restart()
    agent._consultation_jobs = {number: object() for number in range(accounting.MAX_ACTIVE_JOBS)}

    agent.process(issue())
    assert calls == []
    assert closed == [501]
    assert result(comments)["ok"] is False
    assert "capacity" in result(comments)["error"]
    assert agent.load_consultation_state()["calls"] == 0


def test_interrupted_reserved_call_is_unknown_and_not_retried(harness):
    restart, _, config, calls, comments, _, _ = harness
    agent = restart()
    request = json.loads(issue()["body"])
    identity = {key: request[key] for key in ("workspace", "worker", "run", "head", "profile")}
    identity.update(operation="consult", advisory=True, github_repo="owner/repo")
    agent._reserve_consultation(501, identity, "0.10", config["limits"])
    restart().process(issue())
    assert calls == []
    assert result(comments)["outcome"] == "unknown"
    assert result(comments)["accounted_usd"] == "0.10"
    assert agent.load_consultation_state()["calls"] == 1


def test_unknown_network_outcome_holds_full_reservation(harness, monkeypatch):
    restart, _, _, _, comments, _, _ = harness

    def fail(*_args):
        raise TimeoutError("possible provider execution")

    monkeypatch.setattr(provider, "consult", fail)
    agent = restart()
    agent.process(issue())
    assert result(comments)["outcome"] == "unknown"
    assert agent.advisor_status()["day_accounted_usd"] == "0.10"


@pytest.mark.parametrize("missing", ["disabled", "key"])
def test_disabled_or_uncredentialed_consult_has_no_reservation(harness, monkeypatch, missing):
    restart, repo, config, calls, comments, _, _ = harness
    if missing == "disabled":
        config["enabled"] = False
        (repo / "config/advisors.json").write_text(json.dumps(config))
    else:
        monkeypatch.delenv("DEEPSEEK_API_KEY")
    agent = restart()
    agent.process(issue())
    assert result(comments)["ok"] is False
    assert calls == []
    assert agent.load_consultation_state()["calls"] == 0
    assert not (repo / ".git/lbfast-advisor-state.json").exists()


def test_per_run_budget_survives_midnight_and_acknowledgment(harness):
    restart, _, _, calls, comments, _, clock = harness
    agent = restart()
    agent.process(issue(501))
    agent.process(issue(502))
    clock[0] = "2026-09-09"
    agent.process(issue(503))
    agent.process(issue(504))
    assert len(calls) == 3
    assert result(comments)["ok"] is False
    assert "budget" in result(comments)["error"]
    assert agent.advisor_status()["day_calls"] == 1


def test_daily_budget_is_shared_across_workers_and_runs(harness):
    restart, repo, config, calls, comments, _, _ = harness
    config["limits"]["max_calls_per_day"] = 2
    config["limits"]["max_calls_per_run"] = 2
    (repo / "config/advisors.json").write_text(json.dumps(config))
    agent = restart()
    agent.process(issue(501))
    agent.process(issue(502, worker="selfdev.builder-a", run="different"))
    agent.process(issue(503, worker="selfdev.builder-b", run="different"))
    assert len(calls) == 2
    assert result(comments)["ok"] is False
    assert agent.advisor_status()["day_calls"] == 2


@pytest.mark.parametrize("daily_limit", [200, 320, 400])
def test_maximum_daily_allowance_survives_two_day_run_retention(harness, monkeypatch, daily_limit):
    restart, repo, config, calls, comments, _, clock = harness
    config["limits"].update(max_calls_per_day=daily_limit, max_calls_per_run=1)
    (repo / "config/advisors.json").write_text(json.dumps(config))
    original = provider.consult

    def cheap(*args):
        reply = original(*args)
        reply["estimated_cost_usd"] = "0.001"
        return reply

    monkeypatch.setattr(provider, "consult", cheap)
    agent = restart()
    for day in range(2):
        clock[0] = f"2026-09-{8 + day:02d}"
        for invocation in range(daily_limit):
            agent.process(
                issue(501 + day * daily_limit + invocation, run=f"day-{day}-run-{invocation}")
            )
            assert result(comments)["ok"] is True
        assert agent.advisor_status()["day_calls"] == daily_limit
        agent = restart()
    assert len(calls) == 2 * daily_limit
    assert len(agent.load_consultation_state()["runs"]) == 2 * daily_limit
    agent.process(issue(501 + 2 * daily_limit, run="day-1-extra"))
    assert len(calls) == 2 * daily_limit
    assert result(comments)["ok"] is False
    assert agent.advisor_status()["day_calls"] == daily_limit
    clock[0] = "2026-09-10"
    agent.process(issue(502 + 2 * daily_limit, run="day-2-run-0"))
    assert result(comments)["ok"] is True
    assert len(calls) == 2 * daily_limit + 1
    assert len(agent.load_consultation_state()["runs"]) == daily_limit + 1


def test_actual_usage_above_reservation_is_charged_and_flagged(harness, monkeypatch):
    restart, _, _, _, comments, _, _ = harness
    monkeypatch.setattr(
        provider,
        "consult",
        lambda *_args: {
            "ok": True,
            "outcome": "completed",
            "usage_complete": True,
            "estimated_cost_usd": "0.15",
            "text": "Advisory only",
        },
    )
    agent = restart()
    agent.process(issue())
    assert result(comments)["reservation_exceeded"] is True
    assert agent.advisor_status()["day_accounted_usd"] == "0.15"


def test_failed_reservation_prevents_network(harness, monkeypatch):
    restart, _, _, calls, comments, closed, _ = harness
    agent = restart()

    def fail(_state):
        raise ConsultationStateError("cannot durably reserve")

    monkeypatch.setattr(agent, "save_consultation_state", fail)
    agent.process(issue())
    assert calls == []
    assert closed == []
    assert result(comments)["consultation_pending"] is True
    assert not is_final_result(comments[-1][1])


def test_visible_settlement_needs_directory_durability_before_publication(harness, monkeypatch):
    restart, _, _, calls, comments, closed, _ = harness
    agent = restart()
    fsync = os.fsync
    fault = [False]
    save = agent.save_consultation_state
    save_count = [0]

    def fail_settlement(state):
        save_count[0] += 1
        if save_count[0] == 2:
            fault[0] = True
        return save(state)

    def fail_directory(fd):
        if fault[0] and stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("directory durability fault")
        return fsync(fd)

    monkeypatch.setattr(agent, "save_consultation_state", fail_settlement)
    monkeypatch.setattr(os, "fsync", fail_directory)
    agent.process(issue())
    assert len(calls) == 1
    assert closed == []
    assert result(comments)["consultation_pending"] is True
    assert result(comments)["ok"] is False
    assert agent.recovery_blocker("local-bridge") is None
    fault[0] = False
    agent.consultation_tick()
    assert not agent.consultation_job_active(501)
    assert agent.advisor_status()["day_accounted_usd"] == "0.03"
    agent.process(issue())
    assert len(calls) == 1
    assert closed == [501]
    assert result(comments)["ok"] is True
    assert result(comments)["accounted_usd"] == "0.03"


@pytest.mark.parametrize(
    "kind", ["symlink", "fifo", "malformed", "oversized", "phase-list", "phase-object"]
)
def test_bad_advisor_state_blocks_only_consultations(harness, kind):
    restart, repo, _, calls, comments, closed, _ = harness
    path = repo / ".git/lbfast-advisor-state.json"
    agent = restart()
    if kind == "symlink":
        path.symlink_to(repo / "outside")
    elif kind == "fifo":
        os.mkfifo(path)
    elif kind == "malformed":
        path.write_text("{not json}")
    elif kind == "oversized":
        with path.open("wb") as handle:
            handle.truncate(accounting.MAX_STATE_BYTES + 1)
    else:
        state = agent.load_consultation_state()
        state["receipts"]["501"] = {
            "day": state["day"],
            "run_key": "local-bridge/selfdev.optimizer/run-1",
            "reservation_usd": "0.1",
            "phase": [] if kind == "phase-list" else {},
            "reply": {"operation": "consult", "advisory": True, "ok": False},
        }
        path.write_text(json.dumps(state))
    agent.process(issue())
    assert calls == []
    assert result(comments)["consultation_pending"] is True
    assert closed == []
    agent.process(issue(502, op="status"))
    assert result(comments)["ok"] is True
    assert closed == [502]
    assert agent.recovery_blocker("local-bridge") is None


def test_clock_rollback_cannot_reset_spending(harness):
    restart, _, _, calls, comments, closed, clock = harness
    agent = restart()
    agent.process(issue())
    clock[0] = "2026-09-07"
    agent.process(issue(502, run="new-run"))
    assert len(calls) == 1
    assert result(comments)["consultation_pending"] is True
    assert closed == [501]
    assert agent.advisor_status()["accounting_clock_ok"] is False


def test_unicode_advice_preserves_cost_and_identity_under_result_limit(harness, monkeypatch):
    restart, _, _, _, comments, _, _ = harness
    original = provider.consult

    def large(*args):
        value = copy.deepcopy(original(*args))
        value["text"] = "\U0001f431" * 16000
        return value

    monkeypatch.setattr(provider, "consult", large)
    restart().process(issue())
    reply = result(comments)
    assert reply["text_truncated"] is True
    assert reply["head"] == "a" * 40
    assert reply["accounted_usd"] == "0.03"
    assert len(comments[-1][1].encode()) <= transport.MAX_RESULT_BYTES


def test_receipt_clipping_marks_valid_provider_answer_incomplete(harness, monkeypatch):
    restart, _, _, _, comments, _, _ = harness
    advice = "測試用文字與說明" * 1100
    assert len(advice.encode()) < provider.MAX_TEXT_BYTES
    prepared = {
        "head": "a" * 40,
        "profile": "pro",
        "context": [{"path": "README.md", "start_line": 1, "end_line": 2}],
        "estimated_max_usd": "0.10",
        "payload": {"model": "deepseek-v4-pro"},
        "pricing": {
            "input_usd_per_million": "1.32",
            "cached_input_usd_per_million": "0.044",
            "output_usd_per_million": "3.96",
        },
    }
    response = {
        "model": "deepseek-v4-pro",
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": 6000,
            "total_tokens": 6100,
            "prompt_cache_hit_tokens": 0,
            "prompt_cache_miss_tokens": 100,
        },
        "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": advice}}],
    }
    requests = []

    def offline_http(payload, _key):
        requests.append(payload)
        return 200, json.dumps(response, ensure_ascii=False).encode()

    monkeypatch.setattr(provider, "prepare_consultation", lambda *_args: prepared)
    monkeypatch.setattr(provider, "consult", parse_provider_response)
    monkeypatch.setattr(provider, "fixed_https_transport", offline_http)
    agent = restart()
    agent.process(issue(profile="pro"))
    reply = result(comments)
    assert reply["ok"] is False
    assert reply["outcome"] == "incomplete"
    assert reply["text_truncated"] is True
    assert reply["finish_reason"] == "stop"
    assert len(reply["text"]) < len(advice)
    assert reply["usage_complete"] is True
    assert reply["estimated_cost_usd"] == "0.023892"
    assert reply["accounted_usd"] == "0.023892"
    assert len(comments[-1][1].encode()) <= transport.MAX_RESULT_BYTES
    restart().process(issue(profile="pro"))
    assert len(requests) == 1
    assert agent.advisor_status()["day_accounted_usd"] == "0.023892"


@pytest.mark.parametrize(
    "edited", ["not JSON", '{"version":3,"op":"status"}', '{"version":3,"op":"write"}']
)
@pytest.mark.parametrize("damage", ["malformed", "missing", "missing-receipt"])
def test_unreadable_paid_receipt_and_edited_body_preserve_original_issue(
    harness, monkeypatch, edited, damage
):
    restart, repo, _, calls, comments, closed, _ = harness
    agent = restart()

    def lose_terminal(_number, _value):
        raise OSError("terminal reply lost")

    monkeypatch.setattr(agent, "comment", lose_terminal)
    with pytest.raises(OSError, match="terminal reply lost"):
        agent.process(issue())
    assert len(calls) == 1
    assert len(comments) == 1  # Confirmed nonterminal reservation precedes the paid call.
    path = repo / ".git/lbfast-advisor-state.json"
    original = path.read_bytes()
    if damage == "missing":
        path.unlink()
    elif damage == "missing-receipt":
        state = json.loads(original)
        state["receipts"] = {}
        path.write_text(json.dumps(state))
    else:
        path.write_text("unreadable accounting")
    restarted = restart()
    monkeypatch.setattr(
        transport,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(
            stdout=json.dumps(
                {"comments": [{"viewerDidAuthor": True, "body": body} for _, body in comments]}
            )
        ),
    )
    monkeypatch.setattr(
        restarted, "completed", lambda n: transport.GitHubMixin.completed(restarted, n)
    )
    monkeypatch.setattr(
        restarted,
        "consultation_reservation_seen",
        lambda n: transport.GitHubMixin.consultation_reservation_seen(restarted, n),
    )
    restarted.process({"number": 501, "body": edited})
    assert len(calls) == 1
    assert closed == []
    assert result(comments)["operation"] == "consult"
    assert result(comments)["consultation_pending"] is True
    path.write_bytes(original)
    restart().process({"number": 501, "body": edited})
    assert len(calls) == 1
    assert closed == [501]
    assert result(comments)["ok"] is True
    assert result(comments)["operation"] == "consult"


@pytest.mark.parametrize("accepted", [False, True])
def test_unconfirmed_reservation_publication_makes_no_paid_call(harness, monkeypatch, accepted):
    restart, _, _, calls, comments, _, _ = harness
    agent = restart()
    publish = agent.comment_blocked

    def fail(number, value):
        if accepted:
            publish(number, value)
        raise OSError("reservation publication unknown")

    monkeypatch.setattr(agent, "comment_blocked", fail)
    agent.process(issue())
    assert calls == []
    assert result(comments)["outcome"] == "unknown"
    assert agent.advisor_status()["day_accounted_usd"] == "0.10"


def test_truncated_consultation_pending_stays_nonterminal():
    body = result_body(
        {
            "ok": False,
            "issue": 501,
            "operation": "consult",
            "consultation_pending": True,
            "error": "storage unavailable " * 20000,
        }
    )
    assert len(body.encode()) <= transport.MAX_RESULT_BYTES
    assert not is_final_result(body)
    assert '"consultation_pending":true' in body


def test_configuration_parent_cannot_escape_control_checkout(harness):
    restart, repo, _, calls, comments, _, _ = harness
    outside = repo.parent / "external-config"
    (repo / "config").rename(outside)
    (repo / "config").symlink_to(outside, target_is_directory=True)
    restart().process(issue())
    assert calls == []
    assert result(comments)["ok"] is False
    assert "escapes control checkout" in result(comments)["error"]


@pytest.mark.parametrize("budget", ["call", "run", "day"])
def test_dollar_caps_reserve_before_spending(harness, budget):
    restart, repo, config, calls, comments, _, _ = harness
    if budget == "call":
        config["limits"]["max_call_usd"] = "0.05"
    else:
        config["limits"].update(max_call_usd="0.11", max_run_usd="0.11")
        if budget == "day":
            config["limits"]["max_day_usd"] = "0.11"
    (repo / "config/advisors.json").write_text(json.dumps(config))
    agent = restart()
    agent.process(issue(501))
    if budget != "call":
        agent.process(issue(502, run="other" if budget == "day" else "optimizer-20260908-1"))
    assert len(calls) == (0 if budget == "call" else 1)
    assert result(comments)["ok"] is False
    assert "budget" in result(comments)["error"]
