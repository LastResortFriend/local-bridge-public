import copy
import json
from pathlib import Path

import pytest

from scripts.lbfast_base import AgentError
from scripts.lbfast_coordination import (
    LEASE_SECONDS,
    MAX_EVIDENCE,
    MAX_EVIDENCE_TEXT,
    MAX_OBJECTIVE,
    MAX_PENDING_RECEIPTS,
    MAX_PROPOSALS,
    MAX_RECEIPT_BYTES,
    CoordinationMixin,
    serialized_size,
)
from scripts.lbfast_github import MAX_RESULT_BYTES, result_body


class ReceiptAgent(CoordinationMixin):
    def __init__(self, repo: Path):
        self.repo = repo


@pytest.fixture
def agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ReceiptAgent:
    repo = tmp_path / "control"
    (repo / ".git").mkdir(parents=True)
    result = ReceiptAgent(repo)
    monkeypatch.setattr(result, "coordination_now", lambda: 1000)
    return result


def command(agent: ReceiptAgent, number: int, operation: str, **values: object) -> dict:
    request = {"op": operation, "worker": "writer", "objective": "bounded work", **values}
    return agent.coordination_command(
        number, "local-bridge", "owner/control", request, lambda: "a" * 40
    )


@pytest.mark.parametrize("operation", ["claim", "release", "proposal"])
def test_effect_and_receipt_use_one_save_and_replay_after_restart(
    agent: ReceiptAgent, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    values = {}
    if operation == "release":
        lease = agent.claim_workspace("local-bridge", "writer", "old work", "a" * 40)
        values["claim"] = lease["claim"]
    original_save = agent.save_coordination_state
    saves = []

    def save(state: dict) -> None:
        saves.append(copy.deepcopy(state))
        original_save(state)

    monkeypatch.setattr(agent, "save_coordination_state", save)
    payload = command(agent, 1, operation, **values)
    assert len(saves) == 1
    assert saves[0]["pending_receipts"]["1"] == payload
    original_bytes = agent.coordination_path().read_bytes()
    restarted = ReceiptAgent(agent.repo)
    monkeypatch.setattr(restarted, "coordination_now", lambda: 1000)

    def no_status() -> str:
        pytest.fail("a recorded command must not need current workspace status")

    replayed = restarted.coordination_command(
        1, "changed-workspace", "different/repository", {"op": "write"}, no_status
    )
    assert replayed["replayed"] is True
    assert {key: replayed[key] for key in payload} == payload
    assert restarted.coordination_path().read_bytes() == original_bytes
    if operation == "proposal":
        assert len(restarted.load_coordination_state()["proposals"]) == 1
    else:
        assert replayed["current_lease"] == payload["lease"]


@pytest.mark.parametrize("later", ["expired", "released", "replaced"])
def test_claim_replay_does_not_restore_or_renew_authority(
    agent: ReceiptAgent, monkeypatch: pytest.MonkeyPatch, later: str
) -> None:
    original = command(agent, 1, "claim")
    claim = original["lease"]["claim"]
    if later == "expired":
        monkeypatch.setattr(agent, "coordination_now", lambda: 1000 + LEASE_SECONDS)
    else:
        agent.release_workspace("local-bridge", claim)
        if later == "replaced":
            agent.claim_workspace("local-bridge", "new.writer", "new work", "b" * 40)
    original_bytes = agent.coordination_path().read_bytes()
    replayed = agent.pending_coordination_result(1)
    assert replayed["lease"] == original["lease"]
    assert replayed["lease"]["expires_at"] == 1000 + LEASE_SECONDS
    current = replayed["current_lease"]
    if later == "replaced":
        assert current["claim"] != claim
        assert current["head"] == "b" * 40
    else:
        assert current["state"] == later
    assert agent.coordination_path().read_bytes() == original_bytes
    with pytest.raises(AgentError, match="not the active"):
        agent.require_write_claim("local-bridge", claim, "a" * 40)


def test_release_replay_cannot_release_replacement(agent: ReceiptAgent) -> None:
    original = agent.claim_workspace("local-bridge", "writer", "old work", "a" * 40)
    released = command(agent, 1, "release", claim=original["claim"])
    replacement = agent.claim_workspace("local-bridge", "new.writer", "new work", "b" * 40)
    before = agent.coordination_path().read_bytes()
    replayed = command(agent, 1, "release", claim=replacement["claim"])
    assert replayed["lease"] == released["lease"]
    assert replayed["current_lease"] == replacement
    assert agent.coordination_path().read_bytes() == before


def test_claim_receipt_keeps_original_head_after_write_reconciliation(agent: ReceiptAgent) -> None:
    original = command(agent, 1, "claim")
    agent.reconcile_write_claim("local-bridge", original["lease"]["claim"], "a" * 40, "b" * 40)
    before = agent.coordination_path().read_bytes()
    replayed = agent.pending_coordination_result(1)
    assert replayed["lease"] == original["lease"]
    assert replayed["current_lease"]["head"] == "b" * 40
    assert replayed["current_lease"]["expires_at"] == original["lease"]["expires_at"]
    assert agent.coordination_path().read_bytes() == before


def test_evicted_proposal_replays_original_without_reinsertion(agent: ReceiptAgent) -> None:
    original = command(agent, 1, "proposal")
    for number in range(2, MAX_PROPOSALS + 3):
        command(agent, number, "proposal", objective=f"later proposal {number}")
        agent.acknowledge_coordination(number)
    assert all(
        item["proposal"] != original["proposal"]["proposal"]
        for item in agent.load_coordination_state()["proposals"]
    )
    before = agent.coordination_path().read_bytes()
    replayed = command(agent, 1, "proposal", objective="edited request")
    assert replayed["proposal"] == original["proposal"]
    assert replayed["proposal"]["evicted"] == 0
    assert agent.coordination_path().read_bytes() == before


def test_acknowledgement_removes_only_receipt_and_is_idempotent(agent: ReceiptAgent) -> None:
    command(agent, 1, "claim")
    command(agent, 2, "proposal")
    before = agent.load_coordination_state()
    agent.acknowledge_coordination(1)
    after = agent.load_coordination_state()
    expected = copy.deepcopy(before)
    del expected["pending_receipts"]["1"]
    assert after == expected
    before_bytes = agent.coordination_path().read_bytes()
    agent.acknowledge_coordination(1)
    assert agent.coordination_path().read_bytes() == before_bytes
    assert agent.pending_coordination_result(1) is None
    assert agent.pending_coordination_result(2)["replayed"] is True


@pytest.mark.parametrize("operation", ["claim", "release", "proposal"])
def test_pending_limit_refuses_new_effect_but_allows_replay_and_ack(
    agent: ReceiptAgent, operation: str
) -> None:
    payload = command(agent, 1, "claim")
    state = agent.load_coordination_state()
    state["pending_receipts"] = {
        str(number): copy.deepcopy(payload) for number in range(1, MAX_PENDING_RECEIPTS + 1)
    }
    agent.save_coordination_state(state)
    before = agent.coordination_path().read_bytes()

    def no_status() -> str:
        pytest.fail("receipt capacity must be checked before claim status")

    with pytest.raises(AgentError, match="receipt limit"):
        agent.coordination_command(
            MAX_PENDING_RECEIPTS + 1,
            "local-bridge",
            "owner/control",
            {
                "op": operation,
                "worker": "new",
                "objective": "new",
                "claim": payload["lease"]["claim"],
            },
            no_status,
        )
    assert agent.coordination_path().read_bytes() == before
    assert agent.pending_coordination_result(1)["lease"] == payload["lease"]
    agent.acknowledge_coordination(1)
    command(agent, MAX_PENDING_RECEIPTS + 1, "proposal")
    assert len(agent.load_coordination_state()["pending_receipts"]) == MAX_PENDING_RECEIPTS


@pytest.mark.parametrize("after_replace", [False, True])
def test_interrupted_save_records_both_effect_and_receipt_or_neither(
    agent: ReceiptAgent, monkeypatch: pytest.MonkeyPatch, after_replace: bool
) -> None:
    original_save = agent.save_coordination_state

    def interrupted(state: dict) -> None:
        if after_replace:
            original_save(state)
        raise OSError("lost save acknowledgement")

    monkeypatch.setattr(agent, "save_coordination_state", interrupted)
    with pytest.raises(OSError, match="acknowledgement"):
        command(agent, 1, "proposal")
    state = agent.load_coordination_state()
    if after_replace:
        replayed = agent.pending_coordination_result(1)
        assert len(state["proposals"]) == 1
        assert replayed["proposal"]["proposal"] == state["proposals"][0]["proposal"]
    else:
        assert state["proposals"] == []
        assert agent.pending_coordination_result(1) is None


def test_receipts_load_legacy_state_and_preserve_old_records(agent: ReceiptAgent) -> None:
    agent.add_proposal("local-bridge", "reviewer", "legacy proposal", [], "normal")
    legacy = agent.load_coordination_state()
    assert "pending_receipts" not in legacy
    assert agent.pending_coordination_result(1) is None
    command(agent, 1, "claim")
    assert agent.load_coordination_state()["proposals"] == legacy["proposals"]


@pytest.mark.parametrize("operation", ["claim", "proposal"])
def test_maximum_unicode_receipts_and_replay_fit_transport(
    agent: ReceiptAgent, operation: str
) -> None:
    original = command(
        agent,
        1,
        operation,
        objective="\U0001f642" * MAX_OBJECTIVE,
        evidence=["\U0001f642" * MAX_EVIDENCE_TEXT] * MAX_EVIDENCE,
    )
    assert serialized_size(original) <= MAX_RECEIPT_BYTES
    replayed = agent.pending_coordination_result(1)
    assert {key: replayed[key] for key in original} == original
    assert len(result_body({"ok": True, "issue": 1, **replayed}).encode()) <= MAX_RESULT_BYTES


@pytest.mark.parametrize(
    "mutation",
    [
        lambda state: state.update(pending_receipts=[]),
        lambda state: state["pending_receipts"].update({"01": state["pending_receipts"]["1"]}),
        lambda state: state["pending_receipts"]["1"].update(operation="write"),
        lambda state: state["pending_receipts"]["1"].update(operation=[]),
        lambda state: state["pending_receipts"]["1"].update(github_repo="bad"),
        lambda state: state["pending_receipts"]["1"].update(workspace="other"),
        lambda state: state["pending_receipts"]["1"].update(replayed=True),
        lambda state: state["pending_receipts"]["1"]["lease"].update(claim="invalid"),
        lambda state: state["pending_receipts"]["1"]["lease"].update(state="expired"),
    ],
)
def test_malformed_receipt_is_rejected_without_rewrite(agent: ReceiptAgent, mutation) -> None:
    command(agent, 1, "claim")
    state = agent.load_coordination_state()
    mutation(state)
    agent.coordination_path().write_text(json.dumps(state))
    before = agent.coordination_path().read_bytes()
    with pytest.raises(AgentError):
        agent.pending_coordination_result(1)
    assert agent.coordination_path().read_bytes() == before


@pytest.mark.parametrize("number", [0, -1, True, "1", 2**63])
def test_invalid_issue_identity_cannot_create_receipt(agent: ReceiptAgent, number: object) -> None:
    with pytest.raises(AgentError, match="positive integer"):
        command(agent, number, "proposal")
    assert not agent.coordination_path().exists()
