import json
import subprocess
import sys

import pytest

import scripts.lbfast_github as github_module
import scripts.lbfast_recovery as recovery_module
import scripts.lbfast_write as write_module
from scripts.lbfast_base import AgentError
from scripts.lbfast_execution import VerificationError
from scripts.lbfast_github import is_final_result, result_body
from scripts.lbfast_runtime import Agent
from tests.fast_remote_support import configure_remote


def git(repo, *args):
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def agent(tmp_path):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    repo = tmp_path / "repo"
    subprocess.run(["git", "clone", str(remote), str(repo)], check=True, capture_output=True)
    git(repo, "switch", "-c", "test")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.invalid")
    (repo / "a.txt").write_text("one\n")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-m", "base")
    git(repo, "push", "-u", "origin", "test")
    configure_remote(repo, remote, "owner/repo", "test")
    return Agent(repo, "owner/repo", "test", 5)


def write_issue(agent, number=701):
    lease = agent.claim_workspace(
        "local-bridge", "builder", "write outcome regression", agent.head()
    )
    return {
        "number": number,
        "body": json.dumps(
            {
                "version": 3,
                "op": "write",
                "claim": lease["claim"],
                "base": agent.head(),
                "files": {"scripts/lbfast_runtime.py": "# changed runtime\n"},
                "verify": "none",
            }
        ),
    }


def mailbox(agent, monkeypatch):
    comments, closed = [], []
    monkeypatch.setattr(
        agent,
        "completed",
        lambda number: any(is_final_result(result_body(value)) for value in comments),
    )
    monkeypatch.setattr(agent, "comment", lambda number, value: comments.append(value))
    monkeypatch.setattr(agent, "close", closed.append)

    def run(argv, **kwargs):
        return subprocess.CompletedProcess(
            argv,
            0,
            json.dumps(
                {
                    "comments": [
                        {"viewerDidAuthor": True, "body": result_body(value)} for value in comments
                    ]
                }
            ),
            "",
        )

    monkeypatch.setattr(github_module, "run", run)
    return comments, closed


@pytest.mark.parametrize("cleaned", [False, True])
def test_failed_verification_and_rollback_preserve_diagnostics_and_block_reexecution(
    agent, monkeypatch, cleaned
):
    issue = write_issue(agent)
    comments, closed = mailbox(agent, monkeypatch)
    verify_calls = []
    original_rollback = agent.rollback
    diagnostic = {
        "operation": "test",
        "head": agent.head(),
        "verification": {
            "mode": "full",
            "ok": False,
            "step": "pytest",
            "returncode": 2,
            "timed_out": False,
            "output": "assertion evidence",
            "output_truncated": False,
        },
    }

    def verify(request):
        verify_calls.append(request)
        raise VerificationError("pytest failed", diagnostic)

    def rollback():
        if cleaned:
            original_rollback()
        raise OSError("rollback transport interrupted")

    monkeypatch.setattr(agent, "verify", verify)
    monkeypatch.setattr(agent, "rollback", rollback)
    assert agent.process(issue) is False
    first = comments[0]
    assert first["ok"] is False
    assert first["recovery_pending"] is True
    assert first["stage"] == "rollback"
    assert first["cleanup_error"] == "rollback transport interrupted"
    assert first["verification"] == diagnostic["verification"]
    assert not is_final_result(result_body(first))
    assert agent.active_marker.exists()
    assert closed == []
    assert agent.process(issue) is False
    assert agent.process(issue) is False
    assert len(verify_calls) == 1
    assert len(comments) == 2  # Original diagnostic, then one stable current blocker.
    assert closed == []
    assert git(agent.repo, "rev-list", "--count", "HEAD") == "1"


def test_failed_marker_cleanup_after_rollback_does_not_repeat_write(agent, monkeypatch):
    issue = write_issue(agent)
    comments, closed = mailbox(agent, monkeypatch)
    attempts = []

    def verify(request):
        attempts.append(request)
        raise VerificationError(
            "verification failed", {"verification": {"ok": False, "step": "ruff"}}
        )

    def clear():
        raise OSError("marker unlink failed")

    monkeypatch.setattr(agent, "verify", verify)
    monkeypatch.setattr(agent, "clear_active", clear)
    agent.process(issue)
    assert comments[0]["stage"] == "marker_cleanup"
    assert comments[0]["recovery_pending"] is True
    assert git(agent.repo, "status", "--porcelain") == ""
    agent.process(issue)
    assert len(attempts) == 1
    assert closed == []
    assert agent.active_marker.exists()


@pytest.mark.parametrize("accepted", [False, True])
def test_lost_push_reply_reconciles_one_commit_with_success_and_reload(
    agent, monkeypatch, accepted
):
    issue = write_issue(agent)
    comments, closed = mailbox(agent, monkeypatch)
    original_git = write_module.git
    verify_calls = []
    verification = {"mode": "none", "ok": True}

    def verify(request):
        verify_calls.append(request)
        return verification

    def failed_reply(repo, *args, **kwargs):
        if args[0] == "push":
            if accepted:
                original_git(repo, *args, **kwargs)
            raise AgentError("push reply lost")
        return original_git(repo, *args, **kwargs)

    monkeypatch.setattr(agent, "verify", verify)
    monkeypatch.setattr(write_module, "git", failed_reply)
    assert agent.process(issue) is True
    result = comments[0]
    assert result["ok"] is True
    assert result["recovered"] is True
    assert result["verification"] == verification
    assert result["head"] == agent.head() == agent.remote_head()
    assert result["recovery_warning"] == "push reply lost"
    assert result.get("recovered_push", False) is not accepted
    assert git(agent.repo, "rev-list", "--count", "HEAD") == "2"
    assert agent.coordination_status("local-bridge")["lease"]["head"] == agent.head()
    assert not agent.active_marker.exists()
    assert closed == [701]
    assert agent.process(issue) is True  # Completion retry still preserves reload identity.
    assert len(comments) == 1
    assert len(verify_calls) == 1
    assert git(agent.repo, "rev-list", "--count", "HEAD") == "2"


def test_unavailable_push_reconciliation_keeps_marker_until_later_success(agent, monkeypatch):
    issue = write_issue(agent)
    comments, closed = mailbox(agent, monkeypatch)
    original_git = write_module.git
    original_recover = agent.recover_write
    recovery_calls = []
    verifies = []

    def verify(request):
        verifies.append(request)
        return {"mode": "none", "ok": True}

    def failed_reply(repo, *args, **kwargs):
        result = original_git(repo, *args, **kwargs)
        if args[0] == "push":
            raise AgentError("push reply lost")
        return result

    def recovery(number):
        recovery_calls.append(number)
        if len(recovery_calls) == 2:
            raise AgentError("remote unavailable during reconciliation")
        return original_recover(number)

    monkeypatch.setattr(agent, "verify", verify)
    monkeypatch.setattr(write_module, "git", failed_reply)
    monkeypatch.setattr(agent, "recover_write", recovery)
    assert agent.process(issue) is False
    assert comments[0]["recovery_pending"] is True
    assert comments[0]["stage"] == "write_recovery"
    assert agent.active_marker.exists()
    assert closed == []
    assert agent.process(issue) is True
    assert comments[-1]["ok"] is True
    assert comments[-1]["recovered"] is True
    assert comments[-1]["head"] == agent.head() == agent.remote_head()
    assert not agent.active_marker.exists()
    assert closed == [701]
    assert len(verifies) == 1
    assert git(agent.repo, "rev-list", "--count", "HEAD") == "2"


def test_post_commit_hook_timeout_recovers_one_commit_and_replays(agent, monkeypatch):
    issue = write_issue(agent)
    comments, closed = mailbox(agent, monkeypatch)
    original_git = write_module.git
    verification = {"mode": "none", "ok": True, "output": "verification evidence"}
    verifies = []
    hook = agent.repo / ".git/hooks/post-commit"
    hook.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(60)\n")
    hook.chmod(0o700)

    def short_commit(repo, *args, **kwargs):
        if "commit" in args:
            kwargs["timeout"] = 1
        return original_git(repo, *args, **kwargs)

    def verify(request):
        verifies.append(request)
        return verification

    monkeypatch.setattr(write_module, "git", short_commit)
    monkeypatch.setattr(agent, "verify", verify)
    assert agent.process(issue) is True
    result = comments[0]
    assert result["ok"] is True
    assert result["recovered"] is True
    assert result["recovered_push"] is True
    assert result["verification"] == verification
    assert "command timed out" in result["recovery_warning"]
    assert result["head"] == agent.head() == agent.remote_head()
    assert git(agent.repo, "show", "-s", "--format=%B", "HEAD").endswith("LBFAST-Issue: 701")
    assert git(agent.repo, "rev-list", "--count", "HEAD") == "2"
    assert agent.coordination_status("local-bridge")["lease"]["head"] == agent.head()
    assert not agent.active_marker.exists()
    assert closed == [701]
    assert agent.process(issue) is True
    assert len(comments) == len(verifies) == 1
    assert git(agent.repo, "rev-list", "--count", "HEAD") == "2"


@pytest.mark.parametrize("ambiguity", ["head_unreadable", "wrong_branch", "wrong_issue", "dirty"])
def test_uncertain_commit_result_preserves_ambiguous_state(agent, monkeypatch, ambiguity):
    issue = write_issue(agent)
    comments, closed = mailbox(agent, monkeypatch)
    before = agent.head()
    original_git = write_module.git
    original_head = agent.head

    def failed_result(repo, *args, **kwargs):
        result = original_git(repo, *args, **kwargs)
        if "commit" not in args:
            return result
        if ambiguity == "head_unreadable":

            def unreadable_head():
                raise AgentError("cannot inspect HEAD after commit")

            monkeypatch.setattr(agent, "head", unreadable_head)
        elif ambiguity == "wrong_branch":
            git(repo, "switch", "-c", "unexpected")
        elif ambiguity == "wrong_issue":
            git(repo, "commit", "--amend", "-m", "unrelated commit")
        elif ambiguity == "dirty":
            (repo / "a.txt").write_text("unrelated postcommit edit\n")
        raise AgentError("commit result unavailable")

    monkeypatch.setattr(write_module, "git", failed_result)
    assert agent.process(issue) is False
    result = comments[0]
    assert result["ok"] is False
    assert result["recovery_pending"] is True
    assert result["verification"] == {"mode": "none", "ok": True}
    assert "commit result unavailable" in result["error"]
    assert original_head() != before
    assert agent.remote_head() == before
    assert agent.active_marker.exists()
    assert closed == []
    if ambiguity == "dirty":
        assert (agent.repo / "a.txt").read_text() == "unrelated postcommit edit\n"


def test_commit_failure_before_ref_update_remains_terminal(agent, monkeypatch):
    issue = write_issue(agent)
    comments, closed = mailbox(agent, monkeypatch)
    before = agent.head()
    hook = agent.repo / ".git/hooks/pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o700)
    assert agent.process(issue) is False
    assert comments[0]["ok"] is False
    assert comments[0].get("recovery_pending") is not True
    assert agent.head() == agent.remote_head() == before
    assert not agent.active_marker.exists()
    assert git(agent.repo, "status", "--porcelain") == ""
    assert closed == [701]


@pytest.mark.parametrize("returncode", [0, 128])
def test_unavailable_issue_history_never_resets_an_established_commit(
    agent, monkeypatch, returncode
):
    issue = write_issue(agent)
    comments, closed = mailbox(agent, monkeypatch)
    before = agent.head()
    agent.mark_active(701, before)
    (agent.repo / "a.txt").write_text("established update\n")
    git(agent.repo, "add", "a.txt")
    git(agent.repo, "commit", "-m", "established update", "-m", "LBFAST-Issue: 701")
    committed = agent.head()
    original_git = recovery_module.git

    def unavailable_history(repo, *args, **kwargs):
        if args[0] == "log":
            return subprocess.CompletedProcess(
                ["git", *args], returncode, "", "history unavailable"
            )
        return original_git(repo, *args, **kwargs)

    monkeypatch.setattr(recovery_module, "git", unavailable_history)
    assert agent.process(issue) is False
    assert comments[0]["recovery_pending"] is True
    assert agent.head() == committed
    assert agent.remote_head() == before
    assert agent.active_marker.exists()
    assert (agent.repo / "a.txt").read_text() == "established update\n"
    assert closed == []
    monkeypatch.setattr(recovery_module, "git", original_git)
    assert agent.process(issue) is False  # The established commit did not change runtime files.
    assert comments[-1]["ok"] is True
    assert comments[-1]["recovered"] is True
    assert agent.head() == agent.remote_head() == committed
    assert git(agent.repo, "rev-list", "--count", "HEAD") == "2"
    assert not agent.active_marker.exists()
    assert closed == [701]


def test_ordinary_verification_failure_with_successful_cleanup_remains_terminal(agent, monkeypatch):
    issue = write_issue(agent)
    comments, closed = mailbox(agent, monkeypatch)

    def verify(request):
        raise VerificationError("pytest failed", {"verification": {"ok": False, "step": "pytest"}})

    monkeypatch.setattr(agent, "verify", verify)
    agent.process(issue)
    assert comments[0]["ok"] is False
    assert comments[0]["verification"]["step"] == "pytest"
    assert comments[0].get("recovery_pending") is not True
    assert closed == [701]
    assert not agent.active_marker.exists()
    assert git(agent.repo, "status", "--porcelain") == ""


@pytest.mark.parametrize("stage", ["publication", "precommit_cleanup", "postcommit_cleanup"])
def test_directory_sync_failure_stays_pending_until_same_issue_settles(agent, monkeypatch, stage):
    issue = write_issue(agent)
    before = agent.head()
    comments, closed = mailbox(agent, monkeypatch)
    original_sync = agent._sync_active_marker_directory
    failed = False
    repair = False
    verifies = []

    def sync_directory():
        nonlocal failed
        transition = agent.active_marker.exists() if stage == "publication" else bool(verifies)
        if not repair and (failed or transition):
            failed = True
            raise AgentError("injected marker directory sync failure")
        original_sync()

    def verify(request):
        verifies.append(request)
        if stage == "precommit_cleanup" and len(verifies) == 1:
            raise VerificationError("first verification failed", {"verification": {"ok": False}})
        return {"mode": "none", "ok": True}

    monkeypatch.setattr(agent, "_sync_active_marker_directory", sync_directory)
    monkeypatch.setattr(agent, "verify", verify)
    assert agent.process(issue) is False
    assert comments[-1]["recovery_pending"] is True
    assert not is_final_result(result_body(comments[-1]))
    assert closed == []
    committed = stage == "postcommit_cleanup"
    assert (agent.head() != before) is committed
    assert agent.process(issue) is False  # An ongoing fsync fault cannot become success.
    assert closed == []
    assert len(verifies) == (0 if stage == "publication" else 1)

    repair = True
    assert agent.process(issue) is True
    assert comments[-1]["ok"] is True
    assert comments[-1].get("recovery_pending") is not True
    assert not agent.active_marker.exists()
    assert agent.recovery_blocker("local-bridge") is None
    assert git(agent.repo, "status", "--porcelain") == ""
    assert git(agent.repo, "rev-list", "--count", "HEAD") == "2"
    assert agent.head() == agent.remote_head()
    assert closed == [701]
    assert len(verifies) == (2 if stage == "precommit_cleanup" else 1)


@pytest.mark.parametrize("changed", ["expired", "released", "replaced", "base"])
def test_marker_publication_recovery_does_not_bypass_current_authority(agent, monkeypatch, changed):
    issue = write_issue(agent)
    request = json.loads(issue["body"])
    before = agent.head()
    comments, closed = mailbox(agent, monkeypatch)
    original_sync = agent._sync_active_marker_directory

    def fail_publication():
        if agent.active_marker.exists():
            raise AgentError("injected publication durability failure")
        original_sync()

    monkeypatch.setattr(agent, "_sync_active_marker_directory", fail_publication)
    agent.process(issue)
    assert comments[-1]["recovery_pending"] is True
    monkeypatch.setattr(agent, "_sync_active_marker_directory", original_sync)
    if changed == "base":
        request["base"] = "0" * 40
        issue["body"] = json.dumps(request)
    elif changed == "expired":
        expiry = agent.coordination_status("local-bridge")["lease"]["expires_at"]
        monkeypatch.setattr(agent, "coordination_now", lambda: expiry + 1)
    else:
        agent.release_workspace("local-bridge", request["claim"])
        if changed == "replaced":
            agent.claim_workspace("local-bridge", "another.builder", "replacement", before)

    agent.process(issue)
    assert comments[-1]["ok"] is False
    assert comments[-1].get("recovery_pending") is not True
    assert closed == [701]
    assert agent.head() == before
    assert not (agent.repo / "scripts/lbfast_runtime.py").exists()
    assert not agent.active_marker.exists()


@pytest.mark.parametrize("stage", ["publication", "precommit_cleanup", "postcommit_cleanup"])
def test_restart_settles_marker_directory_before_retrying_original_issue(agent, monkeypatch, stage):
    issue = write_issue(agent)
    comments, closed = mailbox(agent, monkeypatch)
    original_sync = agent._sync_active_marker_directory
    verifies = []

    def sync_directory():
        if agent.active_marker.exists() if stage == "publication" else bool(verifies):
            raise AgentError("injected marker directory failure")
        original_sync()

    def verify(request):
        verifies.append(request)
        if stage == "precommit_cleanup" and len(verifies) == 1:
            raise VerificationError("verification failed", {"verification": {"ok": False}})
        return {"mode": "none", "ok": True}

    monkeypatch.setattr(agent, "_sync_active_marker_directory", sync_directory)
    monkeypatch.setattr(agent, "verify", verify)
    agent.process(issue)
    assert comments[-1]["recovery_pending"] is True
    assert closed == []
    restarted = Agent(agent.repo, agent.github_repo, agent.branch, 5)
    restarted_sync = restarted._sync_active_marker_directory

    def still_broken():
        raise AgentError("directory durability is still unavailable")

    monkeypatch.setattr(restarted, "_sync_active_marker_directory", still_broken)
    with pytest.raises(AgentError, match="durability is still unavailable"):
        restarted.startup_recover()
    monkeypatch.setattr(restarted, "_sync_active_marker_directory", restarted_sync)
    restarted.startup_recover()
    monkeypatch.setattr(restarted, "verify", verify)
    after_comments, after_closed = mailbox(restarted, monkeypatch)
    assert restarted.process(issue) is True
    assert after_comments[-1]["ok"] is True
    assert after_closed == [701]
    assert not restarted.active_marker.exists()
    assert restarted.head() == restarted.remote_head()
    assert git(restarted.repo, "rev-list", "--count", "HEAD") == "2"
    assert len(verifies) == (2 if stage == "precommit_cleanup" else 1)


@pytest.mark.parametrize("accepted", [False, True])
def test_lost_reply_after_marker_recovery_keeps_one_committed_effect(agent, monkeypatch, accepted):
    issue = write_issue(agent)
    comments, closed = mailbox(agent, monkeypatch)
    original_sync = agent._sync_active_marker_directory

    def fail_publication():
        if agent.active_marker.exists():
            raise AgentError("injected publication durability failure")
        original_sync()

    monkeypatch.setattr(agent, "_sync_active_marker_directory", fail_publication)
    agent.process(issue)
    assert comments[-1]["recovery_pending"] is True
    monkeypatch.setattr(agent, "_sync_active_marker_directory", original_sync)
    verifies = []

    def verify(request):
        verifies.append(request)
        return {"mode": "none", "ok": True}

    def lost_reply(number, value):
        if accepted:
            comments.append(value)
        raise AgentError("terminal publication reply lost")

    monkeypatch.setattr(agent, "verify", verify)
    monkeypatch.setattr(agent, "comment", lost_reply)
    with pytest.raises(AgentError, match="publication reply lost"):
        agent.process(issue)
    committed = agent.head()
    assert not agent.active_marker.exists()
    monkeypatch.setattr(agent, "comment", lambda number, value: comments.append(value))
    assert agent.process(issue) is True
    assert agent.head() == agent.remote_head() == committed
    assert git(agent.repo, "rev-list", "--count", "HEAD") == "2"
    assert len(verifies) == 1
    assert len([value for value in comments if is_final_result(result_body(value))]) == 1
    assert closed == [701]


def test_markerless_cleanup_recovery_cannot_be_cleared_by_a_different_issue(agent, monkeypatch):
    issue = write_issue(agent)
    comments, closed = mailbox(agent, monkeypatch)
    before = agent.head()
    agent.block_workspace("local-bridge", AgentError("cleanup failed"), "marker_cleanup", 999)
    assert agent.process(issue) is False
    assert comments[-1]["recovery_pending"] is True
    assert closed == []
    assert agent.head() == before
    assert agent.recovery_blocker("local-bridge")["issue"] == 999


def test_failed_history_admission_keeps_original_markerless_blocker(agent, monkeypatch):
    issue = write_issue(agent)
    comments, closed = mailbox(agent, monkeypatch)
    before = agent.head()
    blocker = agent.block_workspace(
        "local-bridge", AgentError("cleanup directory sync failed"), "marker_cleanup", 999
    )
    original_git = recovery_module.git

    def unavailable_history(repo, *args, **kwargs):
        if args[0] == "log":
            return subprocess.CompletedProcess(["git", *args], 128, "", "history unavailable")
        return original_git(repo, *args, **kwargs)

    monkeypatch.setattr(recovery_module, "git", unavailable_history)
    assert agent.process(issue) is False
    assert comments[-1]["recovery_pending"] is True
    assert comments[-1]["workspace_recovery"] == blocker
    assert agent.recovery_blocker("local-bridge") == blocker
    assert agent.head() == before
    assert closed == []
    monkeypatch.setattr(recovery_module, "git", original_git)
    assert agent.process(issue) is False
    assert agent.recovery_blocker("local-bridge") == blocker
    assert agent.process({**issue, "number": 999}) is True
    assert comments[-1]["ok"] is True
    assert agent.recovery_blocker("local-bridge") is None
    assert git(agent.repo, "show", "-s", "--format=%B", "HEAD").endswith("LBFAST-Issue: 999")
    assert git(agent.repo, "rev-list", "--count", "HEAD") == "2"
    assert closed == [999]


def test_recovery_check_must_settle_markerless_directory_failure(agent, monkeypatch):
    workspace, target = agent.target_agent({})
    agent.block_workspace("local-bridge", AgentError("cleanup failed"), "marker_cleanup", 701)
    original_sync = agent._sync_active_marker_directory

    def broken():
        raise AgentError("directory sync still failing")

    monkeypatch.setattr(agent, "_sync_active_marker_directory", broken)
    with pytest.raises(AgentError):
        agent.check_workspace_recovery(workspace, target)
    assert agent.recovery_blocker("local-bridge") is not None
    assert agent.recovery_blocker("local-bridge")["issue"] == 701
    monkeypatch.setattr(agent, "_sync_active_marker_directory", original_sync)
    assert (
        agent.check_workspace_recovery(workspace, target)["workspace_recovery"]["state"] == "clear"
    )
    assert agent.recovery_blocker("local-bridge") is None
