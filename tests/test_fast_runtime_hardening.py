import json
import subprocess

import pytest

import scripts.lbfast_github as github_module
import scripts.lbfast_runtime as runtime_module
from scripts.lbfast_base import AgentError
from scripts.lbfast_execution import VerificationError
from scripts.lbfast_github import MAX_RESULT_BYTES, is_final_result, result_body
from scripts.lbfast_runtime import Agent


@pytest.fixture
def agent(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    return Agent(repo, "owner/repo", "test", 5)


def body_payload(body):
    return json.loads(body.split("```json\n", 1)[1].split("\n```", 1)[0])


@pytest.mark.parametrize("output", ["\U0001f600" * 20000, "\x00" * 100000, "large" * 100000])
def test_serialized_result_budget_preserves_write_identity(output):
    result = {
        "ok": True,
        "issue": 450,
        "operation": "write",
        "workspace": "local-bridge",
        "github_repo": "owner/repo",
        "branch": "test",
        "parent": "a" * 40,
        "head": "b" * 40,
        "coordination_error": "bookkeeping failed",
        "verification": {"mode": "full", "ok": True, "output": output},
    }
    body = result_body(result)
    assert len(body.encode()) <= MAX_RESULT_BYTES
    reported = body_payload(body)
    assert reported["result_truncated"] is True
    for key in ("ok", "issue", "workspace", "head", "parent", "coordination_error"):
        assert reported[key] == result[key]
    assert reported["verification"]["ok"] is True
    assert reported["diagnostic_tail"]


def test_pending_recovery_comment_is_not_completion():
    body = result_body({"ok": False, "issue": 451, "recovery_pending": True, "error": "blocked"})
    assert not is_final_result(body)
    assert is_final_result(result_body({"ok": True, "issue": 451}))
    assert is_final_result(result_body({"ok": False, "issue": 451}))
    assert not is_final_result("ordinary comment")


def test_result_with_lone_surrogate_remains_publishable():
    result = json.loads(r'{"ok":true,"issue":460,"proposal":{"objective":"\ud800"}}')
    body = result_body(result)
    assert len(body.encode("utf-8")) <= MAX_RESULT_BYTES
    assert body_payload(body) == result


def test_blocked_write_preserves_issue_and_allows_later_status(agent, monkeypatch):
    comments, blocked, closed = [], [], []
    monkeypatch.setattr(agent, "completed", lambda _number: False)
    monkeypatch.setattr(agent, "comment", lambda n, r: comments.append((n, r)))
    monkeypatch.setattr(agent, "comment_blocked", lambda n, r: blocked.append((n, r)))
    monkeypatch.setattr(agent, "close", closed.append)

    def cannot_recover(_number):
        raise AgentError("source checkout is dirty")

    monkeypatch.setattr(agent, "recover_write", cannot_recover)
    monkeypatch.setattr(agent, "status", lambda: {"operation": "status", "head": "a" * 40})
    assert not agent.process({"number": 452, "body": '{"version":3,"op":"write"}'})
    assert not agent.process({"number": 453, "body": '{"version":3,"op":"status"}'})
    assert closed == [453]
    assert blocked[0][1]["recovery_pending"] is True
    assert comments[0][1]["ok"] is True
    assert comments[0][0] == 453


def test_unknown_workspace_write_publishes_terminal_failure(agent, monkeypatch):
    comments, closed = [], []
    monkeypatch.setattr(agent, "completed", lambda _number: False)
    monkeypatch.setattr(agent, "comment", lambda n, r: comments.append(r))
    monkeypatch.setattr(agent, "close", closed.append)
    agent.process({"number": 454, "body": '{"version":3,"op":"write","workspace":"missing"}'})
    assert closed == [454]
    assert comments[0]["ok"] is False
    assert "unknown workspace" in comments[0]["error"]


def test_issue_publication_error_does_not_starve_later_issue(agent, monkeypatch, capsys):
    class StopLoop(BaseException):
        pass

    seen = []
    monkeypatch.setattr(agent, "startup_recover_workspaces", lambda: None)
    monkeypatch.setattr(agent, "issues", lambda: [{"number": 455}, {"number": 456}])

    def process(issue):
        seen.append(issue["number"])
        if issue["number"] == 455:
            raise AgentError("publication unavailable")
        return False

    def stop(_seconds):
        raise StopLoop

    monkeypatch.setattr(agent, "process", process)
    monkeypatch.setattr(runtime_module.time, "sleep", stop)
    with pytest.raises(StopLoop):
        agent.loop()
    assert seen == [455, 456]
    assert "LBFAST_V3_ISSUE_ERROR" in capsys.readouterr().err


def test_identical_recovery_blocker_is_not_reposted(agent, monkeypatch):
    result = {"ok": False, "issue": 457, "error": "dirty", "recovery_pending": True}
    calls, published = [], []

    def run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(
            argv,
            0,
            json.dumps({"comments": [{"viewerDidAuthor": True, "body": result_body(result)}]}),
            "",
        )

    monkeypatch.setattr(github_module, "run", run)
    monkeypatch.setattr(agent, "comment", lambda n, r: published.append(r))
    agent.comment_blocked(457, result)
    assert len(calls) == 1
    assert published == []
    assert agent.completed(457) is False


def test_recipe_failure_preserves_identity_and_step(agent, monkeypatch):
    from scripts.lbfast_workspaces import WorkspaceSpec

    workspace = WorkspaceSpec(
        "sampleapp", agent.repo, "owner/sampleapp", "dev", frozenset({"full-verify"})
    )
    monkeypatch.setattr(agent, "target_agent", lambda request: (workspace, agent))
    monkeypatch.setattr(agent, "selected_workspace", lambda request: workspace)
    monkeypatch.setattr(agent, "completed", lambda _number: False)
    monkeypatch.setattr(agent, "close", lambda _number: None)
    results = []
    monkeypatch.setattr(agent, "comment", lambda n, r: results.append(r))

    def fail(_request):
        raise VerificationError(
            "verification step pytest failed (2)",
            {
                "operation": "test",
                "head": "c" * 40,
                "verification": {"ok": False, "step": "pytest", "returncode": 2, "output": ""},
            },
        )

    monkeypatch.setattr(agent, "test", fail)
    agent.process(
        {
            "number": 458,
            "body": '{"version":3,"op":"recipe","workspace":"sampleapp","recipe":"full-verify"}',
        }
    )
    result = results[0]
    assert result["ok"] is False
    assert result["operation"] == "recipe"
    assert result["recipe"] == "full-verify"
    assert result["workspace"] == "sampleapp"
    assert result["github_repo"] == "owner/sampleapp"
    assert result["verification"]["step"] == "pytest"
    assert result["verification"]["returncode"] == 2


def test_missing_registry_does_not_enable_recipes(agent):
    assert agent.workspace_registry()["local-bridge"].recipes == frozenset()
    with pytest.raises(AgentError, match="not enabled"):
        agent.execute({"version": 3, "op": "recipe", "recipe": "full-verify"}, 459)
