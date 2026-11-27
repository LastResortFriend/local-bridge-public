import json
import subprocess
from pathlib import Path

import pytest

from scripts.lbfast_base import AgentError
from scripts.lbfast_coordination import LEASE_SECONDS
from scripts.lbfast_runtime import Agent
from tests.fast_remote_support import configure_remote


def run_git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def agent(tmp_path: Path) -> Agent:
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    repo = tmp_path / "repo"
    subprocess.run(["git", "clone", str(remote), str(repo)], check=True, capture_output=True)
    run_git(repo, "switch", "-c", "test")
    run_git(repo, "config", "user.name", "Test")
    run_git(repo, "config", "user.email", "test@example.invalid")
    (repo / "a.txt").write_text("one\n")
    run_git(repo, "add", "a.txt")
    run_git(repo, "commit", "-m", "base")
    run_git(repo, "push", "-u", "origin", "test")
    configure_remote(repo, remote, "owner/repo", "test")
    return Agent(repo, "owner/repo", "test", 5)


def process_write(agent: Agent, monkeypatch: pytest.MonkeyPatch, request: dict, number: int):
    results = []
    closed = []
    monkeypatch.setattr(agent, "completed", lambda _n: False)
    monkeypatch.setattr(agent, "comment", lambda _n, result: results.append(result))
    monkeypatch.setattr(agent, "close", closed.append)
    reload = agent.process({"number": number, "body": json.dumps(request)})
    assert closed == [number]
    return reload, results[0]


def claimed_write(agent: Agent, **overrides) -> dict:
    lease = agent.claim_workspace("local-bridge", "writer", "test completion", agent.head())
    return {
        "version": 3,
        "op": "write",
        "claim": lease["claim"],
        "base": agent.head(),
        "files": {"scripts/lbfast_runtime.py": "# changed runtime\n"},
        "verify": "none",
        **overrides,
    }


def test_expiring_write_preserves_success_and_reload(agent: Agent, monkeypatch) -> None:
    now = 1000
    monkeypatch.setattr(agent, "coordination_now", lambda: now)
    request = claimed_write(agent)

    def verify(_request):
        nonlocal now
        now += LEASE_SECONDS + 1
        return {"mode": "none", "ok": True}

    monkeypatch.setattr(agent, "verify", verify)
    reload, result = process_write(agent, monkeypatch, request, 401)
    assert result["ok"] is True
    assert reload is True
    assert result["head"] == agent.head() == agent.remote_head()
    assert not agent.active_marker.exists()
    lease = agent.coordination_status("local-bridge")["lease"]
    assert lease["head"] == result["head"]
    assert lease["state"] == "expired"
    with pytest.raises(AgentError, match="active workspace lease"):
        agent.require_write_claim("local-bridge", request["claim"], agent.head())


def test_claim_save_failure_after_push_preserves_committed_outcome(agent: Agent, monkeypatch):
    request = claimed_write(agent)

    def fail_save(_state):
        raise OSError("simulated coordination disk failure")

    monkeypatch.setattr(agent, "save_coordination_state", fail_save)
    reload, result = process_write(agent, monkeypatch, request, 402)
    assert result["ok"] is True
    assert reload is True
    assert "simulated coordination disk failure" in result["coordination_error"]
    assert result["head"] == agent.head() == agent.remote_head()
    assert agent.load_coordination_state()["leases"]["local-bridge"]["head"] == request["base"]


@pytest.mark.parametrize("base", [None, "", "bad", 123, "A" * 40])
def test_write_requires_exact_base(agent: Agent, monkeypatch, base):
    request = claimed_write(agent, base=base)
    before = agent.head()
    _reload, result = process_write(agent, monkeypatch, request, 403)
    assert result["ok"] is False
    assert "base must be an exact" in result["error"]
    assert agent.head() == before
    assert run_git(agent.repo, "status", "--porcelain") == ""
    assert not agent.active_marker.exists()


def test_missing_base_after_claim_advance_cannot_overwrite_previous_write(
    agent: Agent, monkeypatch
):
    request = claimed_write(agent, files={"a.txt": "two\n"})
    _reload, first = process_write(agent, monkeypatch, request, 404)
    assert first["ok"] is True
    request.pop("base")
    request["files"] = {"a.txt": "stale one\n"}
    _reload, second = process_write(agent, monkeypatch, request, 405)
    assert second["ok"] is False
    assert agent.head() == first["head"]
    assert (agent.repo / "a.txt").read_text() == "two\n"


@pytest.mark.parametrize("lease_state", ["active", "expired", "released", "replacement"])
def test_recovered_write_reconciles_only_matching_claim(agent: Agent, monkeypatch, lease_state):
    now = 1000
    monkeypatch.setattr(agent, "coordination_now", lambda: now)
    request = claimed_write(agent)
    payload = agent.write(request, 406)
    if lease_state == "expired":
        now += LEASE_SECONDS + 1
    elif lease_state in {"released", "replacement"}:
        agent.release_workspace("local-bridge", request["claim"])
        if lease_state == "replacement":
            agent.claim_workspace("local-bridge", "next.writer", "next objective", agent.head())
    before = agent.load_coordination_state()
    reload, result = process_write(agent, monkeypatch, request, 406)
    assert reload is True
    assert result["ok"] is True
    assert result["recovered"] is True
    assert agent.head() == payload["head"]
    after = agent.load_coordination_state()
    if lease_state in {"released", "replacement"}:
        assert after == before
    else:
        assert after["leases"]["local-bridge"]["head"] == payload["head"]
