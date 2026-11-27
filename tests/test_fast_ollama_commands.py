"""Exact source and mailbox replay boundaries for local-only inference."""

import json
from types import SimpleNamespace

import pytest

from scripts.lbfast_base import AgentError
from scripts.lbfast_github import is_final_result, result_body
from scripts.lbfast_ollama_commands import prepare_local_job
from scripts.lbfast_runtime import Agent
from tests.test_fast_agent import commit_file, init_repo


@pytest.fixture
def source(tmp_path):
    repo = init_repo(tmp_path)
    head = commit_file(repo, "example.py", "first = 1\nsecond = 2\n", "source")
    config = {
        "version": 1,
        "enabled": True,
        "model": "fixture:1b",
        "digest": "a" * 64,
        "num_ctx": 8192,
        "num_predict": 2048,
    }
    request = {
        "version": 3,
        "op": "ollama-submit",
        "workspace": "local-bridge",
        "worker": "selfdev.integrator",
        "run": "fixture-1",
        "head": head,
        "profile": "local",
        "objective": "Find a concrete bug.",
        "excerpts": [{"path": "example.py", "start_line": 1, "end_line": 2}],
    }
    return repo, config, request


def test_source_is_frozen_exact_commit_without_paid_config(source):
    repo, config, request = source
    (repo / "example.py").write_text("modified dirty source\n")
    prepared = prepare_local_job(repo, request, config)
    assert prepared["head"] == request["head"]
    assert prepared["excerpts"][0]["content"] == "first = 1\nsecond = 2\n"
    assert len(prepared["input_sha"]) == 64
    assert not (repo / ".git/lbfast-advisor-state.json").exists()


@pytest.mark.parametrize(
    "field,value",
    [
        ("version", True),
        ("profile", "pro"),
        ("head", "a" * 40),
        ("endpoint", "http://other"),
        ("objective", ""),
        ("worker", "../bad"),
        ("excerpts", []),
    ],
)
def test_invalid_local_submission_refused(source, field, value):
    repo, config, request = source
    request[field] = value
    with pytest.raises(AgentError):
        prepare_local_job(repo, request, config)


def test_profile_disabled_and_context_too_large(source):
    repo, config, request = source
    config["enabled"] = False
    with pytest.raises(AgentError, match="disabled"):
        prepare_local_job(repo, request, config)
    config["enabled"] = True
    request["objective"] = "a" * 6000
    with pytest.raises(AgentError, match="context allowance"):
        prepare_local_job(repo, request, config)


def test_duplicate_source_rejected(source):
    repo, config, request = source
    request["excerpts"] *= 2
    with pytest.raises(AgentError, match="duplicate"):
        prepare_local_job(repo, request, config)


@pytest.mark.parametrize(
    "edited",
    [
        "not JSON",
        '{"version":3,"op":"write"}',
        '{"version":3,"op":"ollama-submit","workspace":"missing"}',
    ],
)
def test_original_local_acceptance_replayed_before_edited_body(tmp_path, monkeypatch, edited):
    repo = tmp_path / "repo"
    (repo / ".git/lbfast-local").mkdir(parents=True)
    agent = Agent(repo, "owner/repo", "test", 5)
    receipt = {
        "operation": "ollama-submit",
        "accepted": True,
        "job_id": "job-501",
        "workspace": "local-bridge",
        "github_repo": "owner/repo",
    }
    monkeypatch.setattr(agent, "completed", lambda n: False)
    monkeypatch.setattr(agent, "publish_pending_coordination", lambda *args: False)
    monkeypatch.setattr(agent, "local_jobs", lambda: SimpleNamespace(replay=lambda n: receipt))
    results, closed = [], []
    monkeypatch.setattr(agent, "publish_result", lambda n, r: results.append(r))
    monkeypatch.setattr(agent, "close", closed.append)
    monkeypatch.setattr(agent, "execute", lambda *args: pytest.fail("replay must not execute"))
    agent.process({"number": 501, "body": edited})
    assert results == [{"ok": True, "issue": 501, **receipt, "replayed": True}]
    assert closed == [501]


def test_pending_local_receipt_is_not_terminal():
    assert not is_final_result(result_body({"ok": False, "local_job_pending": True}))
    assert is_final_result(
        result_body({"ok": True, "operation": "ollama-submit", "accepted": True, "job_id": "j1"})
    )


@pytest.mark.parametrize("corrupt", [False, True])
def test_durable_submission_lost_reply_with_real_store_and_edited_body(
    source, monkeypatch, corrupt
):
    from scripts import lbfast_github as github
    from scripts.lbfast_workspaces import WorkspaceSpec

    repo, config, request = source
    (repo / "config").mkdir(exist_ok=True)
    (repo / "config/ollama.json").write_text(json.dumps(config))
    comments, closed = [], []
    workspace = WorkspaceSpec("local-bridge", repo, "owner/repo", "test", frozenset())
    monkeypatch.setattr(
        github,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            stdout=json.dumps(
                {"comments": [{"viewerDidAuthor": True, "body": text} for text in comments]}
            )
        ),
    )

    def make_agent():
        agent = Agent(repo, "owner/repo", "test", 5)
        monkeypatch.setattr(agent, "target_agent", lambda _r: (workspace, agent))
        monkeypatch.setattr(agent, "selected_workspace", lambda _r: workspace)
        monkeypatch.setattr(agent, "require_branch", lambda: None)
        monkeypatch.setattr(
            agent, "comment", lambda n, result: comments.append(result_body(result))
        )
        monkeypatch.setattr(agent, "comment_blocked", agent.comment)
        monkeypatch.setattr(agent, "close", closed.append)
        return agent

    first = make_agent()
    original = first.comment

    def lose_acceptance(n, result):
        if result.get("accepted"):
            raise OSError("lost terminal reply")
        original(n, result)

    monkeypatch.setattr(first, "comment", lose_acceptance)
    with pytest.raises(OSError, match="lost terminal reply"):
        first.process({"number": 701, "body": json.dumps(request)})
    receipt = first.local_jobs().replay(701)
    assert receipt["accepted"] is True
    assert not is_final_result(comments[0])
    if corrupt:
        (repo / ".git/lbfast-local/jobs.sqlite3").write_bytes(b"broken database")
    second = make_agent()
    monkeypatch.setattr(
        second, "execute", lambda *_a: pytest.fail("edited request must never execute")
    )
    second.process({"number": 701, "body": '{"version":3,"op":"write"}'})
    final = json.loads(comments[-1].split("```json\n")[1].split("\n```", 1)[0])
    if corrupt:
        assert final["local_job_pending"] is True
        assert closed == []
    else:
        assert final["job_id"] == receipt["job_id"]
        assert closed == [701]
        assert second.local_jobs().status()["total_jobs"] == 1
    assert not (repo / ".git/lbfast-advisor-state.json").exists()


def test_local_path_probe_failure_is_isolated(tmp_path, monkeypatch):
    from scripts import lbfast_local_jobs as jobs

    agent = Agent(tmp_path, "owner/repo", "test", 5)

    def fail(_repo):
        raise OSError("inaccessible state")

    monkeypatch.setattr(jobs, "job_store_exists", fail)
    agent.local_job_tick()
    with pytest.raises(AgentError, match="state is unavailable"):
        agent.publish_pending_local_job(701, False)


def test_dashboard_preserves_local_pending_and_discards_raw_artifact():
    from scripts.lbfast_dashboard_github import command_identity, project_result

    projected, invalid = project_result(
        result_body(
            {
                "ok": False,
                "issue": 701,
                "operation": "ollama-submit",
                "local_job_pending": True,
                "text": "PRIVATE RAW MODEL OUTPUT",
            }
        ),
        701,
    )
    assert not invalid and projected["local_job_pending"] is True
    assert command_identity({}, projected)["operation"] == "ollama-submit"
    assert "PRIVATE" not in json.dumps(projected)


def test_sampling_is_validated_and_frozen_at_admission(source):
    from scripts.lbfast_ollama_worker import prepare_body

    repo, config, request = source
    config["sampling"] = {"temperature": 0.7, "top_p": 0.8, "top_k": 20}
    prepared = prepare_local_job(repo, request, config)
    before = prepare_body(prepared)
    config["sampling"]["top_p"] = 0.1
    config["sampling"]["seed"] = 99
    assert prepared["sampling"] == {"temperature": 0.7, "top_p": 0.8, "top_k": 20}
    assert prepare_body(prepared) == before
    config["sampling"] = {"top_p": True}
    with pytest.raises(AgentError, match="sampling"):
        prepare_local_job(repo, request, config)


def test_legacy_config_freezes_explicit_greedy_baseline_for_new_jobs(source):
    repo, config, request = source
    assert "sampling" not in config
    prepared = prepare_local_job(repo, request, config)
    assert prepared["sampling"] == {"temperature": 0}
    config["sampling"] = {"temperature": 1}
    assert prepared["sampling"] == {"temperature": 0}


def test_expanded_context_admission_preserves_full_source(source):
    repo, config, request = source
    content = "# " + "x" * 12000 + "\nsecond = 2\n"
    request["head"] = commit_file(repo, "example.py", content, "larger source")
    with pytest.raises(AgentError, match="context allowance"):
        prepare_local_job(repo, request, config)
    config["num_ctx"] = 32768
    prepared = prepare_local_job(repo, request, config)
    assert prepared["excerpts"][0]["content"] == content
    assert prepared["num_ctx"] == 32768
    config["num_ctx"] = 8192
    assert prepared["num_ctx"] == 32768


@pytest.mark.parametrize("think", [False, True, "low", "medium", "high", "max"])
def test_thinking_controls_are_frozen_before_config_changes(source, think):
    from scripts.lbfast_ollama_worker import prepare_body

    repo, config, request = source
    config.update(think=think, timeout_seconds=600, num_ctx=32768, num_predict=8192)
    prepared = prepare_local_job(repo, request, config)
    before = prepare_body(prepared)
    config.update(think=False, timeout_seconds=30, num_predict=2048)
    assert prepared["think"] == think
    assert type(prepared["think"]) is type(think)
    assert prepared["timeout_seconds"] == 600
    assert prepared["num_predict"] == 8192
    assert prepare_body(prepared) == before


def test_legacy_config_freezes_explicit_non_thinking_controls(source):
    repo, config, request = source
    prepared = prepare_local_job(repo, request, config)
    assert prepared["think"] is False
    assert prepared["timeout_seconds"] == 180
    config.update(think=True, timeout_seconds=600)
    assert prepared["think"] is False
    assert prepared["timeout_seconds"] == 180


@pytest.mark.parametrize(
    "field,value",
    [
        ("think", 0),
        ("think", 1),
        ("think", None),
        ("think", "true"),
        ("think", "HIGH"),
        ("think", {}),
        ("timeout_seconds", True),
        ("timeout_seconds", 29),
        ("timeout_seconds", 601),
        ("timeout_seconds", 180.0),
        ("timeout_seconds", "180"),
        ("num_predict", 8193),
    ],
)
def test_invalid_thinking_controls_refused_before_any_local_state(source, field, value):
    repo, config, request = source
    config.update(num_ctx=32768)
    config[field] = value
    with pytest.raises(AgentError):
        prepare_local_job(repo, request, config)
    assert not (repo / ".git/lbfast-local").exists()
