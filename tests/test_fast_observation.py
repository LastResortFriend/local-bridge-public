import json
import os
import subprocess

import pytest

import scripts.lbfast_observation as observation_module
import scripts.lbfast_runtime as runtime_module
from scripts.lbfast_base import RUNTIME_PATHS, AgentError
from scripts.lbfast_observation import (
    MAX_OBSERVATION_BYTES,
    OBSERVATION_FILE,
    Observation,
    read_observation,
    validate_observation,
)
from scripts.lbfast_runtime import Agent


@pytest.fixture
def observed_agent(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    commands = []

    def read_head(root, *args, **kwargs):
        commands.append((root, args, kwargs))
        return subprocess.CompletedProcess([], 0, "a" * 40 + "\n", "")

    monkeypatch.setattr(observation_module, "git", read_head)
    agent = Agent(repo, "owner/repo", "test", 5)
    agent.observation = Observation(repo)
    agent.observation_commands = commands
    monkeypatch.setattr(agent, "completed", lambda number: False)
    monkeypatch.setattr(agent, "comment", lambda number, result: None)
    monkeypatch.setattr(agent, "close", lambda number: None)
    monkeypatch.setattr(agent, "status", lambda: {"operation": "status", "head": "a" * 40})
    return agent


def request(number=501, **fields):
    return {"number": number, "body": json.dumps({"version": 3, "op": "status", **fields})}


def test_startup_identity_is_separate_from_loaded_commit(observed_agent):
    snapshot = read_observation(observed_agent.repo)
    assert snapshot["source"]["startup_checkout_head"] == "a" * 40
    assert snapshot["source"]["loaded_head"] is None
    assert len(snapshot["source"]["loaded_code_fingerprint"]) == 64
    assert snapshot["phase"] == "startup"
    assert snapshot["current_issue"] is None
    assert observed_agent.observation_commands == [
        (
            observed_agent.repo,
            ("--no-optional-locks", "rev-parse", "--verify", "HEAD"),
            {"timeout": 5},
        )
    ]
    assert "scripts/lbfast_observation.py" in RUNTIME_PATHS


def test_running_verification_retains_start_and_old_poll_end(observed_agent, monkeypatch):
    observer = observed_agent.observation
    observer.update(last_poll_start=100, last_poll_end=90)

    def execute(payload, number):
        snapshot = read_observation(observed_agent.repo)
        assert snapshot["phase"] == "executing"
        assert snapshot["last_poll_end"] == 90
        assert snapshot["current_issue"] == {
            "number": number,
            "operation": "test",
            "workspace": "local-bridge",
            "worker": "reviewer",
            "started_at": observer.state["current_issue"]["started_at"],
        }
        assert "claim" not in json.dumps(snapshot)
        return {"operation": "test", "head": "b" * 40}

    monkeypatch.setattr(observed_agent, "execute", execute)
    observed_agent.process(request(op="test", worker="reviewer", claim="private-claim"))
    snapshot = read_observation(observed_agent.repo)
    assert snapshot["phase"] == "idle"
    assert snapshot["current_issue"] is None
    assert snapshot["last_result"]["publication"] == "published"
    assert snapshot["last_result"]["head"] == "b" * 40
    assert snapshot["source"]["startup_checkout_head"] == "a" * 40


@pytest.mark.parametrize("accepted", [False, True])
def test_publication_failure_preserves_established_result_and_issue(
    observed_agent, monkeypatch, accepted
):
    published = []

    def fail(number, result):
        if accepted:
            published.append(result)
        raise AgentError("transport unavailable")

    monkeypatch.setattr(observed_agent, "comment", fail)
    with pytest.raises(AgentError, match="transport unavailable"):
        observed_agent.process(request())
    snapshot = read_observation(observed_agent.repo)
    assert snapshot["phase"] == "error"
    assert snapshot["current_issue"]["number"] == 501
    assert snapshot["last_result"]["publication"] == "unknown"
    assert snapshot["last_result"]["ok"] is True
    assert snapshot["last_result"]["head"] == "a" * 40
    assert snapshot["last_error"]["stage"] == "process"
    assert len(published) == int(accepted)


def test_close_failure_does_not_show_idle(observed_agent, monkeypatch):
    def fail(number):
        raise AgentError("close unavailable")

    monkeypatch.setattr(observed_agent, "close", fail)
    with pytest.raises(AgentError, match="close unavailable"):
        observed_agent.process(request())
    snapshot = read_observation(observed_agent.repo)
    assert snapshot["current_issue"]["number"] == 501
    assert snapshot["last_result"]["publication"] == "published"
    assert snapshot["phase"] == "error"


def test_recovery_blocker_retains_context_across_poll_boundaries(observed_agent, monkeypatch):
    def fail(number):
        raise AgentError("manual work preserved")

    monkeypatch.setattr(observed_agent, "recover_write", fail)
    monkeypatch.setattr(observed_agent, "comment_blocked", lambda number, result: None)
    assert observed_agent.process(request(op="write")) is False
    observed_agent.observe("poll", False)
    observed_agent.observe("poll", True)
    snapshot = read_observation(observed_agent.repo)
    assert snapshot["phase"] == "blocked"
    assert snapshot["current_issue"]["number"] == 501
    assert snapshot["last_result"]["recovery_pending"] is True
    assert snapshot["last_result"]["publication"] == "published"
    assert snapshot["last_error"]["message"] == "manual work preserved"


@pytest.mark.parametrize("completed", [False, True])
def test_receipt_replay_metadata_comes_from_original_result(observed_agent, monkeypatch, completed):
    acknowledged = []
    monkeypatch.setattr(observed_agent, "completed", lambda number: completed)
    monkeypatch.setattr(
        observed_agent,
        "pending_coordination_result",
        lambda number: {
            "operation": "proposal",
            "workspace": "local-bridge",
            "replayed": True,
            "proposal": {"id": "private-proposal", "details": "hidden details"},
        },
    )
    monkeypatch.setattr(observed_agent, "acknowledge_coordination", acknowledged.append)
    observed_agent.process({"number": 502, "body": "malformed edited body"})
    snapshot = read_observation(observed_agent.repo)
    assert snapshot["last_result"]["operation"] == "proposal"
    assert snapshot["last_result"]["workspace"] == "local-bridge"
    assert acknowledged == [502]
    assert "hidden details" not in json.dumps(snapshot)


def test_reloaded_version_not_inferred_from_new_head(observed_agent, monkeypatch):
    monkeypatch.setattr(
        observed_agent,
        "execute",
        lambda payload, number: {
            "operation": "write",
            "head": "b" * 40,
            "parent": "a" * 40,
            "reload": True,
        },
    )
    assert observed_agent.process(request()) is True
    snapshot = read_observation(observed_agent.repo)
    assert snapshot["phase"] == "reloading"
    assert snapshot["last_result"]["head"] == "b" * 40
    assert snapshot["source"]["startup_checkout_head"] == "a" * 40
    assert snapshot["source"]["loaded_head"] is None


@pytest.mark.parametrize("after_replace", [False, True])
def test_observation_save_failure_cannot_change_command_outcome(
    observed_agent, monkeypatch, after_replace, capsys
):
    original = os.replace
    before = observed_agent.observation.path.read_bytes()

    def fail(src, dest):
        if dest != observed_agent.observation.path:
            return original(src, dest)
        if after_replace:
            original(src, dest)
        raise OSError("observation disk fault")

    monkeypatch.setattr(observation_module.os, "replace", fail)
    assert observed_agent.process(request()) is False
    assert "LBFAST_OBSERVATION_ERROR" in capsys.readouterr().err
    if after_replace:
        assert read_observation(observed_agent.repo)["last_result"]["ok"] is True
    else:
        assert observed_agent.observation.path.read_bytes() == before
    assert list((observed_agent.repo / ".git").glob("lbfast-observation-*")) == []


def test_observation_and_logging_failure_preserve_original_exception(observed_agent, monkeypatch):
    class BrokenSink:
        def write(self, text):
            raise OSError("logging unavailable")

        def flush(self):
            raise OSError("logging unavailable")

    def fail_save():
        raise OSError("observation unavailable")

    def fail_publish(number, result):
        raise AgentError("original publication failure")

    monkeypatch.setattr(observed_agent.observation, "_save", fail_save)
    monkeypatch.setattr(observation_module.sys, "stderr", BrokenSink())
    monkeypatch.setattr(observed_agent, "comment", fail_publish)
    with pytest.raises(AgentError, match="original publication failure"):
        observed_agent.process(request())


def test_unicode_projection_is_bounded_and_excludes_request_secrets(observed_agent):
    huge = "\U0001f600" * 20000
    observed_agent.observe("begin_issue", 503)
    observed_agent.observe(
        "request",
        {
            "op": huge,
            "workspace": huge,
            "worker": huge,
            "claim": "private",
            "files": {"secret": huge},
        },
    )
    observed_agent.observe(
        "result",
        503,
        {
            "ok": True,
            "operation": huge,
            "workspace": huge,
            "coordination_error": huge,
            "error": huge,
            "claim": "private",
        },
        "unknown",
    )
    snapshot = read_observation(observed_agent.repo)
    assert snapshot["last_result"]["issue"] == 503
    assert len(observed_agent.observation.path.read_bytes()) <= MAX_OBSERVATION_BYTES
    assert "private" not in json.dumps(snapshot)


@pytest.mark.parametrize("contents", [b"{broken", b"x" * (MAX_OBSERVATION_BYTES + 1), b"{}"])
def test_read_rejects_malformed_and_oversized_state(observed_agent, contents):
    observed_agent.observation.path.write_bytes(contents)
    with pytest.raises(ValueError):
        read_observation(observed_agent.repo)


@pytest.mark.parametrize("kind", ["symlink", "fifo", "directory"])
def test_non_regular_destination_is_neither_read_nor_replaced(observed_agent, tmp_path, kind):
    path = observed_agent.observation.path
    path.unlink()
    target = tmp_path / "target"
    target.write_text("preserve")
    if kind == "symlink":
        path.symlink_to(target)
    elif kind == "fifo":
        os.mkfifo(path)
    else:
        path.mkdir()
    with pytest.raises((ValueError, OSError)):
        read_observation(observed_agent.repo)
    observed_agent.observe(phase="idle")
    assert target.read_text() == "preserve"
    assert path.is_symlink() if kind == "symlink" else path.exists()


def test_validator_rejects_unknown_fields_and_invalid_times(observed_agent):
    snapshot = read_observation(observed_agent.repo)
    snapshot["claim"] = "private"
    with pytest.raises(ValueError):
        validate_observation(snapshot)
    del snapshot["claim"]
    snapshot["observed_at"] = float("nan")
    with pytest.raises(ValueError):
        validate_observation(snapshot)


def test_loop_records_empty_poll_without_claiming_busy(observed_agent, monkeypatch):
    class StopLoop(BaseException):
        pass

    def stop(seconds):
        raise StopLoop

    monkeypatch.setattr(observed_agent, "startup_recover_workspaces", lambda: None)
    monkeypatch.setattr(observed_agent, "issues", list)
    monkeypatch.setattr(runtime_module.time, "sleep", stop)
    with pytest.raises(StopLoop):
        observed_agent.loop()
    snapshot = read_observation(observed_agent.repo)
    assert snapshot["phase"] == "idle"
    assert snapshot["last_poll_end"] >= snapshot["last_poll_start"]
    assert snapshot["current_issue"] is None


def test_missing_snapshot_is_unknown(observed_agent):
    (observed_agent.repo / ".git" / OBSERVATION_FILE).unlink()
    assert read_observation(observed_agent.repo) is None
