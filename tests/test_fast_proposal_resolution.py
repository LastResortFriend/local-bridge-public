import json
from pathlib import Path

import pytest

from scripts.lbfast_base import AgentError
from scripts.lbfast_coordination import CoordinationMixin
from scripts.lbfast_runtime import Agent


class ResolutionAgent(CoordinationMixin):
    def __init__(self, repo: Path):
        self.repo = repo


@pytest.fixture
def agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ResolutionAgent:
    repo = tmp_path / "control"
    (repo / ".git").mkdir(parents=True)
    (repo / "tracked.txt").write_text("preserve\n")
    result = ResolutionAgent(repo)
    monkeypatch.setattr(result, "coordination_now", lambda: 1000)
    return result


def add(agent: ResolutionAgent, workspace: str = "local-bridge") -> dict:
    return agent.add_proposal(
        workspace, "reviewer", f"proposal for {workspace}", ["evidence"], "normal"
    )


def claim(agent: ResolutionAgent, workspace: str = "local-bridge") -> dict:
    return agent.claim_workspace(workspace, "writer", "resolve handoff", "a" * 40)


def resolve(
    agent: ResolutionAgent,
    number: int,
    proposal: str,
    claim_id: object,
    *,
    workspace: str = "local-bridge",
    head: str = "a" * 40,
) -> dict:
    return agent.coordination_command(
        number,
        workspace,
        "owner/control",
        {"op": "resolve-proposal", "proposal": proposal, "claim": claim_id},
        lambda: head,
    )


def test_resolution_requires_matching_live_claim_and_head(agent: ResolutionAgent) -> None:
    proposal = add(agent)
    lease = claim(agent)
    before = agent.load_coordination_state()["proposals"]
    with pytest.raises(AgentError, match="active workspace write claim"):
        resolve(agent, 1, proposal["proposal"], None)
    with pytest.raises(AgentError, match="not the active"):
        resolve(agent, 2, proposal["proposal"], "0" * 24)
    with pytest.raises(AgentError, match="head changed"):
        resolve(agent, 3, proposal["proposal"], lease["claim"], head="b" * 40)
    assert agent.load_coordination_state()["proposals"] == before


def test_resolution_removes_exactly_one_and_keeps_source_untouched(
    agent: ResolutionAgent,
) -> None:
    target = add(agent)
    keep = add(agent)
    other = add(agent, "sampleapp")
    lease = claim(agent)
    tracked = (agent.repo / "tracked.txt").read_bytes()
    payload = resolve(agent, 10, target["proposal"], lease["claim"])
    assert payload == {
        "operation": "resolve-proposal",
        "resolved_proposal": target["proposal"],
        "workspace": "local-bridge",
        "github_repo": "owner/control",
    }
    state = agent.load_coordination_state()
    assert [item["proposal"] for item in state["proposals"]] == [
        keep["proposal"],
        other["proposal"],
    ]
    assert state["pending_receipts"]["10"] == payload
    assert agent.coordination_status("local-bridge")["total"] == 1
    assert (agent.repo / "tracked.txt").read_bytes() == tracked


def test_resolution_rejects_wrong_id_or_workspace_without_removal(
    agent: ResolutionAgent,
) -> None:
    proposal = add(agent)
    lease = claim(agent)
    with pytest.raises(AgentError, match="not active"):
        resolve(agent, 20, "f" * 24, lease["claim"])
    with pytest.raises(AgentError, match="not the active"):
        resolve(
            agent,
            21,
            proposal["proposal"],
            lease["claim"],
            workspace="sampleapp",
        )
    assert agent.coordination_status("local-bridge")["total"] == 1


def test_pending_resolution_replays_without_removing_changed_retry(
    agent: ResolutionAgent,
) -> None:
    first = add(agent)
    second = add(agent)
    lease = claim(agent)
    original = resolve(agent, 30, first["proposal"], lease["claim"])
    before = agent.load_coordination_state()["proposals"]
    replayed = resolve(agent, 30, second["proposal"], lease["claim"])
    assert replayed["replayed"] is True
    assert {key: replayed[key] for key in original} == original
    assert agent.load_coordination_state()["proposals"] == before
    assert [item["proposal"] for item in before] == [second["proposal"]]


def test_lost_runtime_reply_replays_original_resolution_before_edited_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "runtime"
    (repo / ".git").mkdir(parents=True)
    published: list[dict] = []

    def make_agent() -> Agent:
        current = Agent(repo, "owner/control", "test", 5)
        monkeypatch.setattr(current, "coordination_now", lambda: 1000)
        monkeypatch.setattr(current, "status", lambda: {"head": "a" * 40})
        monkeypatch.setattr(current, "completed", lambda _number: False)
        monkeypatch.setattr(current, "close", lambda _number: None)
        return current

    current = make_agent()
    first = current.add_proposal("local-bridge", "reviewer", "first", [], "normal")
    second = current.add_proposal("local-bridge", "reviewer", "second", [], "normal")
    lease = current.claim_workspace("local-bridge", "writer", "resolve", "a" * 40)
    request = {
        "version": 3,
        "op": "resolve-proposal",
        "workspace": "local-bridge",
        "claim": lease["claim"],
        "proposal": first["proposal"],
    }

    def lose_reply(_number: int, _result: dict) -> None:
        raise OSError("reply connection lost")

    monkeypatch.setattr(current, "comment", lose_reply)
    with pytest.raises(OSError, match="reply connection lost"):
        current.process({"number": 601, "body": json.dumps(request)})
    assert [item["proposal"] for item in current.load_coordination_state()["proposals"]] == [
        second["proposal"]
    ]

    restarted = make_agent()
    monkeypatch.setattr(restarted, "comment", lambda _n, result: published.append(result))
    request["proposal"] = second["proposal"]
    assert restarted.process({"number": 601, "body": json.dumps(request)}) is False
    assert published[0]["replayed"] is True
    assert published[0]["resolved_proposal"] == first["proposal"]
    assert [item["proposal"] for item in restarted.load_coordination_state()["proposals"]] == [
        second["proposal"]
    ]
