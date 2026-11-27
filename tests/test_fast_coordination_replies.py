"""Exercise durable coordination across Issue transport and restart failures."""

import json

import pytest

from scripts.lbfast_github import is_final_result, result_body
from scripts.lbfast_runtime import Agent


@pytest.fixture
def harness(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    comments, closed = [], []

    def restart():
        agent = Agent(repo, "owner/repo", "test", 5)
        monkeypatch.setattr(agent, "coordination_now", lambda: 1000)
        monkeypatch.setattr(agent, "status", lambda: {"head": "a" * 40})
        monkeypatch.setattr(
            agent, "completed", lambda n: any(i == n and is_final_result(b) for i, b in comments)
        )
        monkeypatch.setattr(agent, "comment", lambda n, r: comments.append((n, result_body(r))))
        monkeypatch.setattr(agent, "close", closed.append)
        return agent

    return restart, comments, closed


def request_for(agent, operation):
    request = {
        "version": 3,
        "op": operation,
        "worker": "test.writer",
        "objective": "Preserve original operation",
    }
    if operation in ("release", "resolve-proposal"):
        lease = agent.claim_workspace("local-bridge", "test.writer", "release me", "a" * 40)
        request["claim"] = lease["claim"]
    if operation == "resolve-proposal":
        target = agent.add_proposal("local-bridge", "reviewer", "resolve this", [], "normal")
        agent.add_proposal("local-bridge", "reviewer", "keep same workspace", [], "normal")
        agent.add_proposal("other", "reviewer", "keep other workspace", [], "normal")
        request["proposal"] = target["proposal"]
    return {"number": 501, "body": json.dumps(request)}


def payload(comments):
    return json.loads(comments[-1][1].split("```json\n", 1)[1].split("\n```", 1)[0])


def effects(agent):
    state = agent.load_coordination_state()
    return state["leases"], state["proposals"]


def check_resolution(agent, issue, result):
    request = json.loads(issue["body"])
    if request["op"] == "resolve-proposal":
        assert result["resolved_proposal"] == request["proposal"]
        assert [p["objective"] for p in agent.load_coordination_state()["proposals"]] == [
            "keep same workspace",
            "keep other workspace",
        ]


@pytest.mark.parametrize("operation", ["claim", "release", "proposal", "resolve-proposal"])
@pytest.mark.parametrize("accepted", [False, True])
def test_reply_loss_restarts_with_one_original_effect(harness, monkeypatch, operation, accepted):
    restart, comments, closed = harness
    agent = restart()
    issue = request_for(agent, operation)
    publish = agent.comment

    def lose_reply(number, result):
        if accepted:
            publish(number, result)
        raise OSError("reply connection lost")

    monkeypatch.setattr(agent, "comment", lose_reply)
    with pytest.raises(OSError, match="reply connection lost"):
        agent.process(issue)
    original = agent.load_coordination_state()["pending_receipts"]["501"]
    before = effects(agent)
    assert closed == []
    agent = restart()
    assert agent.process(issue) is False
    assert effects(agent) == before
    assert agent.load_coordination_state()["pending_receipts"] == {}
    assert closed == [501]
    assert len(comments) == 1
    result = payload(comments)
    assert result["ok"] is True
    for key, value in original.items():
        assert result[key] == value
    assert result.get("replayed", False) is (not accepted)
    check_resolution(agent, issue, result)


@pytest.mark.parametrize("operation", ["claim", "release", "proposal", "resolve-proposal"])
@pytest.mark.parametrize("failure", ["acknowledge", "close"])
def test_failure_after_publication_does_not_repeat_effect(harness, monkeypatch, operation, failure):
    restart, comments, closed = harness
    agent = restart()
    issue = request_for(agent, operation)

    def fail(_number):
        raise OSError("after publication")

    method = "acknowledge_coordination" if failure == "acknowledge" else "close"
    monkeypatch.setattr(agent, method, fail)
    with pytest.raises(OSError, match="after publication"):
        agent.process(issue)
    before = effects(agent)
    assert bool(agent.load_coordination_state()["pending_receipts"]) is (failure == "acknowledge")
    agent = restart()
    assert agent.process(issue) is False
    assert effects(agent) == before
    assert agent.load_coordination_state()["pending_receipts"] == {}
    assert len(comments) == 1
    assert closed == [501]
    check_resolution(agent, issue, payload(comments))


@pytest.mark.parametrize("operation", ["claim", "release", "proposal", "resolve-proposal"])
def test_save_error_after_replace_reports_established_success(harness, monkeypatch, operation):
    restart, comments, closed = harness
    agent = restart()
    issue = request_for(agent, operation)
    save = agent.save_coordination_state
    calls = 0

    def save_then_fail(state):
        nonlocal calls
        save(state)
        calls += 1
        if calls == 1:
            raise OSError("replacement succeeded, response lost")

    monkeypatch.setattr(agent, "save_coordination_state", save_then_fail)
    assert agent.process(issue) is False
    assert calls == 2
    assert payload(comments)["ok"] is True
    assert payload(comments)["replayed"] is True
    assert agent.load_coordination_state()["pending_receipts"] == {}
    assert closed == [501]
    check_resolution(agent, issue, payload(comments))


@pytest.mark.parametrize("body", ["invalid JSON", '{"version":3,"op":"write"}'])
def test_saved_outcome_precedes_edited_body_and_broken_registry(harness, monkeypatch, body):
    restart, comments, closed = harness
    agent = restart()
    issue = request_for(agent, "claim")
    original = agent.execute(json.loads(issue["body"]), 501)
    agent.release_workspace("local-bridge", original["lease"]["claim"])
    replacement = agent.claim_workspace("local-bridge", "next.writer", "next job", "a" * 40)
    agent = restart()

    def forbidden(*_args):
        pytest.fail("replay must not parse or execute a new request")

    monkeypatch.setattr(agent, "target_agent", forbidden)
    monkeypatch.setattr(agent, "execute", forbidden)
    assert agent.process({**issue, "body": body}) is False
    result = payload(comments)
    assert result["operation"] == "claim"
    assert result["lease"] == original["lease"]
    assert result["current_lease"] == replacement
    assert agent.coordination_status("local-bridge")["lease"] == replacement
    assert closed == [501]


def test_failed_new_request_has_no_success_receipt(harness):
    restart, comments, closed = harness
    agent = restart()
    agent.process({"number": 501, "body": '{"version":3,"op":"release","claim":"invalid"}'})
    assert payload(comments)["ok"] is False
    assert agent.pending_coordination_result(501) is None
    assert effects(agent) == ({}, [])
    assert closed == [501]
