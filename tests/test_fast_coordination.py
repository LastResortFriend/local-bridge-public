import copy
import json
import subprocess
from pathlib import Path

import pytest

from scripts import lbfast_coordination
from scripts.lbfast_base import AgentError
from scripts.lbfast_coordination import (
    LEASE_SECONDS,
    MAX_COORDINATION_BYTES,
    MAX_EVIDENCE,
    MAX_EVIDENCE_TEXT,
    MAX_OBJECTIVE,
    MAX_PROPOSALS,
    CoordinationMixin,
    serialized_size,
)
from scripts.lbfast_repo import RepoMixin


class CoordinationAgent(CoordinationMixin, RepoMixin):
    pass


def run_git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def init_agent(tmp_path: Path) -> CoordinationAgent:
    repo = tmp_path / "control"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "control"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=repo, check=True)
    (repo / "tracked.txt").write_text("clean\n")
    run_git(repo, "add", "tracked.txt")
    run_git(repo, "commit", "-m", "base")
    return CoordinationAgent(repo, "owner/control", "control", 5)


def fixed_tokens(monkeypatch: pytest.MonkeyPatch, agent: CoordinationAgent, *tokens: str) -> None:
    values = iter(tokens)
    monkeypatch.setattr(agent, "coordination_token", lambda: next(values))


def test_claim_is_atomic_single_writer_and_keeps_source_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = init_agent(tmp_path)
    monkeypatch.setattr(agent, "coordination_now", lambda: 1000)
    fixed_tokens(monkeypatch, agent, "a" * 24)
    claim = agent.claim_workspace("local-bridge", "writer.one", "build leases", "a" * 40)
    assert claim["claim"] == "a" * 24
    assert claim["expires_at"] == 1000 + LEASE_SECONDS
    assert agent.coordination_path().stat().st_mode & 0o777 == 0o600
    assert run_git(agent.repo, "status", "--porcelain") == ""
    with pytest.raises(AgentError, match="already leased"):
        agent.claim_workspace("local-bridge", "writer.two", "race", "a" * 40)


def test_independent_workspaces_can_hold_independent_leases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = init_agent(tmp_path)
    monkeypatch.setattr(agent, "coordination_now", lambda: 2000)
    fixed_tokens(monkeypatch, agent, "a" * 24, "b" * 24)
    local = agent.claim_workspace("local-bridge", "writer.local", "local work", "c" * 40)
    sampleapp = agent.claim_workspace("sampleapp", "writer.sampleapp", "sampleapp work", "d" * 40)
    assert local["claim"] != sampleapp["claim"]
    assert agent.coordination_status("local-bridge")["lease"]["worker"] == "writer.local"
    assert agent.coordination_status("sampleapp")["lease"]["worker"] == "writer.sampleapp"


def test_expired_lease_can_be_reclaimed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    agent = init_agent(tmp_path)
    now = 3000
    monkeypatch.setattr(agent, "coordination_now", lambda: now)
    fixed_tokens(monkeypatch, agent, "a" * 24, "b" * 24)
    agent.claim_workspace("local-bridge", "writer.old", "old work", "a" * 40)
    now = 3000 + LEASE_SECONDS + 1
    replacement = agent.claim_workspace("local-bridge", "writer.new", "recovered work", "a" * 40)
    assert replacement["claim"] == "b" * 24
    assert replacement["worker"] == "writer.new"
    assert replacement["state"] == "active"


def test_release_ends_live_lease(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    agent = init_agent(tmp_path)
    monkeypatch.setattr(agent, "coordination_now", lambda: 4000)
    fixed_tokens(monkeypatch, agent, "a" * 24)
    lease = agent.claim_workspace("local-bridge", "writer.one", "release me", "a" * 40)
    released = agent.release_workspace("local-bridge", lease["claim"])
    assert released["state"] == "released"
    assert released["released_at"] == 4000
    assert agent.coordination_status("local-bridge")["lease"]["state"] == "released"


def test_write_claim_detects_stale_head_and_can_advance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = init_agent(tmp_path)
    monkeypatch.setattr(agent, "coordination_now", lambda: 5000)
    fixed_tokens(monkeypatch, agent, "a" * 24)
    lease = agent.claim_workspace("local-bridge", "writer.one", "serial writes", "a" * 40)
    agent.require_write_claim("local-bridge", lease["claim"], "a" * 40)
    with pytest.raises(AgentError, match="head changed"):
        agent.require_write_claim("local-bridge", lease["claim"], "b" * 40)
    agent.advance_write_claim("local-bridge", lease["claim"], "b" * 40)
    refreshed = agent.require_write_claim("local-bridge", lease["claim"], "b" * 40)
    assert refreshed["head"] == "b" * 40


def test_proposals_are_bounded_workspace_handoffs_without_source_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = init_agent(tmp_path)
    monkeypatch.setattr(agent, "coordination_now", lambda: 6000)
    fixed_tokens(monkeypatch, agent, "c" * 24)
    proposal = agent.add_proposal(
        "sampleapp",
        "reviewer.one",
        "Add a regression test",
        ["tests/test_example.py: missing stale-state case"],
        "high",
    )
    assert proposal["priority"] == "high"
    assert proposal.pop("evicted") == 0
    assert "issue" not in proposal
    assert agent.coordination_status("sampleapp")["proposals"] == [proposal]
    assert agent.coordination_status("local-bridge")["proposals"] == []
    assert run_git(agent.repo, "status", "--porcelain") == ""


def test_proposal_command_persists_originating_issue_number(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = init_agent(tmp_path)
    monkeypatch.setattr(agent, "coordination_now", lambda: 6500)
    fixed_tokens(monkeypatch, agent, "d" * 24)
    result = agent.coordination_command(
        42,
        "sampleapp",
        "owner/control",
        {
            "op": "proposal",
            "worker": "reviewer.one",
            "objective": "Durable origin",
            "evidence": ["reviewed commit: " + "a" * 40],
            "priority": "normal",
        },
        lambda: "a" * 40,
    )
    proposal = result["proposal"]
    assert proposal["issue"] == 42
    assert agent.load_coordination_state()["proposals"][0]["issue"] == 42
    assert agent.coordination_status("sampleapp")["proposals"][0]["issue"] == 42


def test_coordination_rejects_invalid_worker_priority_and_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = init_agent(tmp_path)
    monkeypatch.setattr(agent, "coordination_now", lambda: 7000)
    with pytest.raises(AgentError, match="worker"):
        agent.claim_workspace("local-bridge", "bad worker", "work", "a" * 40)
    with pytest.raises(AgentError, match="priority"):
        agent.add_proposal("local-bridge", "reviewer", "work", [], "urgent")
    with pytest.raises(AgentError, match="active workspace write claim"):
        agent.require_write_claim("local-bridge", None, "a" * 40)


def test_coordination_temp_symlink_cannot_modify_target(tmp_path: Path) -> None:
    agent = init_agent(tmp_path)
    unrelated = tmp_path / "unrelated.txt"
    unrelated.write_text("preserve me\n")
    legacy_tmp = agent.coordination_path().with_suffix(".json.tmp")
    legacy_tmp.symlink_to(unrelated)
    agent.claim_workspace("local-bridge", "writer", "work", "a" * 40)
    assert unrelated.read_text() == "preserve me\n"
    assert legacy_tmp.is_symlink()
    assert agent.coordination_path().stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("stage", ["fsync", "replace"])
def test_interrupted_state_save_preserves_old_state_and_removes_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    agent = init_agent(tmp_path)
    agent.claim_workspace("local-bridge", "writer", "work", "a" * 40)
    path = agent.coordination_path()
    old_bytes = path.read_bytes()
    state = agent.load_coordination_state()
    state["leases"]["local-bridge"]["head"] = "b" * 40

    def interrupted(*args: object) -> None:
        raise OSError("simulated save interruption")

    monkeypatch.setattr(lbfast_coordination.os, stage, interrupted)
    with pytest.raises(OSError, match="interruption"):
        agent.save_coordination_state(state)
    assert path.read_bytes() == old_bytes
    assert list(path.parent.glob(path.name + ".*.tmp")) == []


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("claim", "invalid"),
        ("worker", []),
        ("workspace", "another-workspace"),
        ("head", "head-a"),
        ("acquired_at", True),
        ("expires_at", None),
        ("expires_at", 0),
        ("state", "missing"),
        ("state", []),
        ("state", "released"),
        ("released_at", "wrong"),
        ("objective", "short" + " " * 10000),
    ],
)
def test_malformed_lease_rejected_without_rewrite(
    tmp_path: Path, field: str, value: object
) -> None:
    agent = init_agent(tmp_path)
    agent.claim_workspace("local-bridge", "writer", "work", "a" * 40)
    state = agent.load_coordination_state()
    state["leases"]["local-bridge"][field] = value
    path = agent.coordination_path()
    path.write_text(json.dumps(state))
    old_bytes = path.read_bytes()
    with pytest.raises(AgentError):
        agent.claim_workspace("local-bridge", "replacement", "new work", "a" * 40)
    assert path.read_bytes() == old_bytes


@pytest.mark.parametrize("lease", [None, [], {}, {"expires_at": 0}])
def test_missing_nested_lease_fields_do_not_authorize_reclaim(
    tmp_path: Path, lease: object
) -> None:
    agent = init_agent(tmp_path)
    path = agent.coordination_path()
    path.write_text(json.dumps({"version": 1, "leases": {"local-bridge": lease}, "proposals": []}))
    old_bytes = path.read_bytes()
    with pytest.raises(AgentError, match="invalid coordination lease"):
        agent.claim_workspace("local-bridge", "replacement", "new work", "a" * 40)
    assert path.read_bytes() == old_bytes


def test_expired_completion_reconciles_without_renewal_and_stale_worker_stays_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = init_agent(tmp_path)
    now = 1000
    monkeypatch.setattr(agent, "coordination_now", lambda: now)
    original = agent.claim_workspace("local-bridge", "old", "work", "a" * 40)
    now = original["expires_at"]
    agent.reconcile_write_claim("local-bridge", original["claim"], "a" * 40, "b" * 40)
    expired = agent.coordination_status("local-bridge")["lease"]
    assert expired["state"] == "expired"
    assert expired["head"] == "b" * 40
    assert expired["expires_at"] == original["expires_at"]
    with pytest.raises(AgentError, match="not the active"):
        agent.require_write_claim("local-bridge", original["claim"], "b" * 40)
    replacement = agent.claim_workspace("local-bridge", "new", "new work", "b" * 40)
    agent.reconcile_write_claim("local-bridge", original["claim"], "b" * 40, "c" * 40)
    with pytest.raises(AgentError, match="not the active"):
        agent.require_write_claim("local-bridge", original["claim"], "b" * 40)
    assert agent.coordination_status("local-bridge")["lease"] == replacement


def test_unicode_full_backlog_pages_are_bounded_and_preserve_durable_evidence(
    tmp_path: Path,
) -> None:
    agent = init_agent(tmp_path)
    agent.claim_workspace("local-bridge", "writer", "\U0001f642" * MAX_OBJECTIVE, "a" * 40)
    response = agent.add_proposal(
        "local-bridge",
        "reviewer",
        "\U0001f642" * MAX_OBJECTIVE,
        ["\U0001f680" * MAX_EVIDENCE_TEXT] * MAX_EVIDENCE,
        "normal",
    )
    assert response["details_truncated"] is True
    assert serialized_size(response) < MAX_COORDINATION_BYTES
    state = agent.load_coordination_state()
    original = state["proposals"][0]
    assert original["objective"] == "\U0001f642" * MAX_OBJECTIVE
    assert original["evidence"] == ["\U0001f680" * MAX_EVIDENCE_TEXT] * MAX_EVIDENCE
    state["proposals"] = [
        dict(copy.deepcopy(original), proposal=f"{index:024x}") for index in range(MAX_PROPOSALS)
    ]
    agent.save_coordination_state(state)
    old_bytes = agent.coordination_path().read_bytes()
    seen = []
    offset = 0
    while True:
        page = agent.coordination_status("local-bridge", offset)
        assert serialized_size(page) <= MAX_COORDINATION_BYTES
        assert page["total"] == MAX_PROPOSALS
        assert page["offset"] == offset
        assert page["proposals"]
        assert page["omitted"] == MAX_PROPOSALS - len(page["proposals"])
        assert all(item["details_truncated"] for item in page["proposals"])
        seen.extend(item["proposal"] for item in page["proposals"])
        if page["next_offset"] is None:
            break
        assert offset < page["next_offset"] <= MAX_PROPOSALS
        offset = page["next_offset"]
    assert seen == [f"{index:024x}" for index in range(MAX_PROPOSALS)]
    assert agent.coordination_path().read_bytes() == old_bytes


def test_global_proposal_eviction_is_reported_and_offsets_filter_workspace(tmp_path: Path) -> None:
    agent = init_agent(tmp_path)
    agent.add_proposal("sampleapp", "reviewer", "first", ["reviewed commit: " + "a" * 40], "high")
    state = agent.load_coordination_state()
    original = state["proposals"][0]
    state["proposals"] = [
        {
            **original,
            "proposal": f"{index:024x}",
            "workspace": "sampleapp" if index % 2 == 0 else "local-bridge",
        }
        for index in range(MAX_PROPOSALS)
    ]
    agent.save_coordination_state(state)
    response = agent.add_proposal("local-bridge", "reviewer", "new", [], "low")
    assert response["evicted"] == 1
    stored = agent.load_coordination_state()["proposals"]
    assert len(stored) == MAX_PROPOSALS
    assert stored[0]["proposal"] == f"{1:024x}"
    page = agent.coordination_status("sampleapp", 1)
    assert page["total"] == 49
    assert page["proposals"][0]["proposal"] == f"{4:024x}"
    assert all(item["workspace"] == "sampleapp" for item in page["proposals"])
    end = agent.coordination_status("sampleapp", MAX_PROPOSALS)
    assert end["proposals"] == []
    assert end["next_offset"] is None


@pytest.mark.parametrize("offset", [True, -1, 101, None, "1", 0.5])
def test_coordination_rejects_invalid_offsets(tmp_path: Path, offset: object) -> None:
    agent = init_agent(tmp_path)
    with pytest.raises(AgentError, match="offset"):
        agent.coordination_status("local-bridge", offset)
