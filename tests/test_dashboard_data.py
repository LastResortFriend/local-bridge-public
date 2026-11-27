"""Dashboard observations remain bounded, truthful and isolated from authority."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time

import pytest

from scripts import lbfast_dashboard_data as data
from scripts import lbfast_dashboard_github as github

REPO = "example-owner/local-bridge"
BRANCH = "workbench"
HEAD = "a" * 40
CLAIM = "b" * 24


def body(**fields):
    return "LBFAST RESULT\n```json\n" + json.dumps(fields) + "\n```\n"


def issue(number=1, **fields):
    return {
        "number": number,
        "title": f"LBFAST example {number}",
        "state": "open",
        "created_at": "2026-09-08T00:00:00Z",
        "updated_at": "2026-09-08T00:00:00Z",
        "closed_at": None,
        "comments": 1,
        "request": {"op": "test"},
        **fields,
    }


def fake_get(monkeypatch, reader, rows, comments):
    calls = []

    def get(endpoint, _query=None):
        calls.append(endpoint)
        if endpoint.startswith("issues?"):
            items = rows if "state=open" in endpoint else []
            return {"count": len(items), "items": items}
        number = int(endpoint.split("/")[1])
        values = comments[number]
        relevant = [
            item
            for item in values
            if isinstance(item.get("body"), str) and item["body"].startswith("LBFAST RESULT")
        ]
        return {
            "count": len(values),
            "items": [{"body_truncated": False, **item} for item in relevant[-1:]],
        }

    monkeypatch.setattr(reader, "get", get)
    return calls


@pytest.fixture
def collector(tmp_path):
    return data.DashboardCollector(tmp_path, REPO, BRANCH)


@pytest.mark.parametrize(
    "invalid",
    [
        "LBFAST RESULT nonsense",
        body(ok="true", issue=1),
        body(ok=True, issue=True),
        body(ok=True, issue=2),
        body(ok=True, issue=1, head="wrong"),
        body(ok=False, issue=1, recovery_pending="false"),
        "LBFAST RESULT\n" + "x" * 33000,
    ],
)
def test_malformed_results_never_report_success(invalid):
    assert github.project_result(invalid, 1) == (None, True)


def test_result_projection_preserves_committed_warning_and_test_identity():
    source = body(
        ok=True,
        issue=1,
        operation="write",
        head=HEAD,
        parent="c" * 40,
        claim=CLAIM,
        files={"secret.py": "PRIVATE-WRITE"},
        coordination_error="Cannot acknowledge claim " + CLAIM,
        verification={
            "mode": "tests",
            "ok": True,
            "output": "................................",
            "steps": [{"step": "pytest", "returncode": 0}],
        },
    )
    projected, malformed = github.project_result(source, 1)
    assert not malformed and projected["head"] == HEAD and projected["ok"]
    assert projected["verification"]["counts"] is None
    assert projected["verification"]["mode"] == "tests"
    encoded = json.dumps(projected)
    assert CLAIM not in encoded and "PRIVATE-WRITE" not in encoded
    assert "coordination_error" in projected


def test_structured_counts_are_explicit_and_bounded():
    value, invalid = github.project_result(
        body(
            ok=True,
            issue=1,
            verification={
                "ok": True,
                "steps": [
                    {
                        "step": "pytest",
                        "test_summary": {
                            "passed": 17,
                            "failed": 0,
                            "collected": 19,
                            "skipped": 2,
                            "errors": True,
                        },
                    }
                ],
            },
        ),
        1,
    )
    assert not invalid
    assert value["verification"]["counts"]["passed"] == 17
    assert value["verification"]["counts"]["errors"] is None
    nested = {"steps": []}
    for _ in range(50):
        nested = {"steps": [nested]}
    assert github.project_result(body(ok=True, issue=1, verification=nested), 1)[0] is not None


def test_unknown_worker_and_fixed_evidence_links(tmp_path, monkeypatch):
    reader = github.GitHubReader(tmp_path, REPO, BRANCH)
    fake_get(
        monkeypatch,
        reader,
        [issue(request={"op": "write", "files": "SECRET", "claim": CLAIM})],
        {1: [{"body": body(ok=True, issue=1, head=HEAD), "created_at": "2026-09-08T01:00:00Z"}]},
    )
    snapshot, partial = reader.commands()
    row = snapshot["items"][0]
    assert row["worker"] is None and row["status"] == "succeeded" and not partial
    assert row["url"] == f"https://github.com/{REPO}/issues/1"
    assert "SECRET" not in json.dumps(row) and CLAIM not in json.dumps(row)


def test_new_malformed_comment_overrides_prior_success(tmp_path, monkeypatch):
    reader = github.GitHubReader(tmp_path, REPO, BRANCH)
    fake_get(
        monkeypatch,
        reader,
        [issue()],
        {1: [{"body": body(ok=True, issue=1)}, {"body": "LBFAST RESULT invalid"}]},
    )
    row = reader.commands()[0]["items"][0]
    assert row["status"] == "unknown" and row["malformed"] and row["result"] is None


def test_pending_recovery_is_blocked_and_success_does_not_erase_other_failures(
    tmp_path, monkeypatch
):
    reader = github.GitHubReader(tmp_path, REPO, BRANCH)
    fake_get(
        monkeypatch,
        reader,
        [issue(1), issue(2), issue(3)],
        {
            1: [{"body": body(ok=False, issue=1, recovery_pending=True)}],
            2: [{"body": body(ok=False, issue=2, verification={"mode": "full", "ok": False})}],
            3: [{"body": body(ok=True, issue=3, verification={"mode": "full", "ok": True})}],
        },
    )
    rows = {item["number"]: item for item in reader.commands()[0]["items"]}
    assert [rows[number]["status"] for number in (1, 2, 3)] == ["blocked", "failed", "succeeded"]


def test_comment_cache_and_incomplete_comment_tail(tmp_path, monkeypatch):
    reader = github.GitHubReader(tmp_path, REPO, BRANCH)
    calls = fake_get(monkeypatch, reader, [issue(comments=101)], {1: [{"body": "unrelated"}]})
    row = reader.commands()[0]["items"][0]
    assert row["status"] == "unknown" and row["partial"]
    assert "issues/1/comments?per_page=100&page=2" in calls
    reader.commands()
    assert sum("/comments?" in endpoint for endpoint in calls) == 1


def test_detail_failure_retains_original_result_without_current_success(tmp_path, monkeypatch):
    reader = github.GitHubReader(tmp_path, REPO, BRANCH)
    rows = [issue()]
    fake_get(monkeypatch, reader, rows, {1: [{"body": body(ok=True, issue=1, head=HEAD)}]})
    reader.commands()
    rows[0]["updated_at"] = "2026-09-08T02:00:00Z"
    monkeypatch.setattr(
        reader,
        "details",
        lambda _item: (_ for _ in ()).throw(github.ObservationError("GitHub unavailable")),
    )
    row = reader.commands()[0]["items"][0]
    assert row["status"] == "unknown" and row["partial"]
    assert row["result"]["head"] == HEAD and row["error"] == "GitHub unavailable"


def test_detail_budget_defers_and_next_refresh_finishes(tmp_path, monkeypatch):
    reader = github.GitHubReader(tmp_path, REPO, BRANCH)
    rows = [issue(number, comments=0) for number in range(1, 24)]
    fake_get(monkeypatch, reader, rows, {})
    snapshot, partial = reader.commands()
    assert partial and sum(row["status"] == "unknown" for row in snapshot["items"]) == 3
    snapshot, partial = reader.commands()
    assert not partial and all(row["status"] == "queued" for row in snapshot["items"])


def test_pagination_uses_raw_count_before_filtering_pull_requests(tmp_path, monkeypatch):
    reader = github.GitHubReader(tmp_path, REPO, BRANCH)
    calls = []

    def get(endpoint, _query=None):
        calls.append(endpoint)
        if "state=open" in endpoint:
            return {"count": 100, "items": []}
        return {"count": 0, "items": []}

    monkeypatch.setattr(reader, "get", get)
    assert reader.commands()[1]
    assert len(calls) == 3 and "page=2" in calls[1]


def test_fixed_get_arguments_and_discarded_remote_secrets(tmp_path, monkeypatch):
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return json.dumps(HEAD)

    monkeypatch.setattr(github, "read_command", run)
    reader = github.GitHubReader(tmp_path, REPO, BRANCH)
    assert reader.refs()[0]["runtime"] == HEAD
    assert all(call[0][:4] == ["gh", "api", "--method", "GET"] for call in calls)
    assert all("--paginate" not in call[0] for call in calls)
    with pytest.raises(ValueError):
        github.GitHubReader(tmp_path, "../bad", BRANCH)


def test_snapshot_is_copy_only_and_failed_reads_keep_last_good(collector, monkeypatch):
    collector._collect("github_refs", lambda: ({"main": HEAD}, False))
    before = collector.snapshot()["sources"]["github_refs"]
    collector._collect(
        "github_refs", lambda: (_ for _ in ()).throw(github.ObservationError("Unavailable"))
    )
    monkeypatch.setattr(
        github, "read_command", lambda *_args, **_kwargs: pytest.fail("snapshot performed I/O")
    )
    current = collector.snapshot()["sources"]["github_refs"]
    assert current["state"] == "stale" and current["observed_at"] == before["observed_at"]
    assert current["data"] == {"main": HEAD}
    current["data"]["main"] = "mutated"
    assert collector.snapshot()["sources"]["github_refs"]["data"]["main"] == HEAD


def test_coordination_projection_hides_receipts_and_expires_authority(collector):
    git = collector.repo / ".git"
    git.mkdir()
    lease = {
        "claim": CLAIM,
        "worker": "builder",
        "workspace": "local-bridge",
        "objective": "A lease",
        "head": HEAD,
        "acquired_at": 1,
        "expires_at": 2,
        "state": "active",
    }
    state = {
        "version": 1,
        "leases": {"local-bridge": lease},
        "proposals": [],
        "pending_receipts": {
            "12": {
                "operation": "claim",
                "workspace": "local-bridge",
                "github_repo": REPO,
                "lease": lease,
            }
        },
    }
    path = git / "lbfast-coordination.json"
    path.write_text(json.dumps(state))
    before = path.read_bytes()
    assert collector._collect("coordination", collector._coordination)
    snapshot = collector.snapshot()
    source = snapshot["sources"]["coordination"]["data"]
    assert source["workspaces"][0]["lease"]["state"] == "expired"
    assert source["pending_receipts"] == [
        {"issue": 12, "operation": "claim", "workspace": "local-bridge"}
    ]
    assert CLAIM not in json.dumps(snapshot) and path.read_bytes() == before


def test_coordination_projection_preserves_new_origin_and_legacy_proposals(collector):
    git = collector.repo / ".git"
    git.mkdir()
    proposal = {
        "proposal": "c" * 24,
        "worker": "selfdev.optimizer",
        "workspace": "local-bridge",
        "objective": "Preserve the durable proposal origin",
        "evidence": ["reviewed commit: " + HEAD],
        "priority": "normal",
        "created_at": 100,
    }
    state = {
        "version": 1,
        "leases": {},
        "proposals": [
            {**proposal, "issue": 413},
            {**proposal, "proposal": "d" * 24, "objective": "Legacy proposal"},
        ],
    }
    (git / "lbfast-coordination.json").write_text(json.dumps(state))

    projected, partial = collector._coordination()
    proposals = projected["workspaces"][0]["proposals"]
    assert not partial
    assert proposals[0]["issue"] == 413
    assert "issue" not in proposals[1]
    assert "pending_receipts" not in proposals[0]


@pytest.mark.parametrize("kind", ["symlink", "fifo", "oversized", "invalid"])
def test_nonregular_or_malformed_files_fail_without_repair(tmp_path, kind):
    path = tmp_path / "state.json"
    if kind == "symlink":
        target = tmp_path / "target"
        target.write_text("{}")
        path.symlink_to(target)
    elif kind == "fifo":
        os.mkfifo(path)
    else:
        path.write_text("x" * 500 if kind == "oversized" else "{")
    with pytest.raises(github.ObservationError):
        data.read_json(path, 100)
    assert path.exists()


def git_run(repo, *args):
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, text=True, capture_output=True
    ).stdout.strip()


def test_repeated_git_reads_do_not_change_index_refs_or_source(collector):
    git_run(collector.repo, "init", "-b", BRANCH)
    git_run(collector.repo, "config", "user.email", "test@example.com")
    git_run(collector.repo, "config", "user.name", "Test")
    source = collector.repo / "sample.txt"
    source.write_text("original")
    git_run(collector.repo, "add", "sample.txt")
    git_run(collector.repo, "commit", "-m", "Initial snapshot")
    index = collector.repo / ".git/index"
    before = (
        index.read_bytes(),
        index.stat().st_mtime_ns,
        git_run(collector.repo, "show-ref"),
        source.read_bytes(),
    )
    for _ in range(3):
        snapshot, partial = collector._local_git()
        assert not partial and snapshot["workspaces"][0]["clean"]
        assert len(snapshot["workspaces"][0]["commits"]) == 1
    assert before == (
        index.read_bytes(),
        index.stat().st_mtime_ns,
        git_run(collector.repo, "show-ref"),
        source.read_bytes(),
    )
    source.write_text("manual change")
    assert not collector._local_git()[0]["workspaces"][0]["clean"]
    assert source.read_text() == "manual change"


def test_mid_sample_head_change_is_not_combined(collector, monkeypatch):
    heads = iter([HEAD, "c" * 40])

    def git(_repo, *args, **_kwargs):
        if args == ("rev-parse", "--show-toplevel"):
            return str(collector.repo)
        if args == ("rev-parse", "HEAD"):
            return next(heads)
        return ""

    monkeypatch.setattr(collector, "_git", git)
    value, partial = collector._local_git()
    row = value["workspaces"][0]
    assert partial and row["changing"] and row["clean"] is None and row["commits"] == []


def test_read_command_bounded_output_timeout_and_readonly_environment(tmp_path):
    output = github.read_command(
        [
            sys.executable,
            "-c",
            "import os; print(os.environ['GIT_OPTIONAL_LOCKS'],os.environ['PYTHONDONTWRITEBYTECODE'])",
        ],
        cwd=tmp_path,
    )
    assert output.strip() == "0 1"
    with pytest.raises(github.ObservationError, match="size limit"):
        github.read_command([sys.executable, "-c", "print('x'*50000)"], cwd=tmp_path, limit=100)
    before = time.monotonic()
    with pytest.raises(github.ObservationError, match="timed out"):
        github.read_command(
            [sys.executable, "-c", "import time; time.sleep(5)"], cwd=tmp_path, timeout=0.1
        )
    assert time.monotonic() - before < 2


def test_observation_validation_does_not_promote_partial_schema():
    with pytest.raises(ValueError, match="observation"):
        data.observation_view({"version": 1, "observed_at": time.time(), "phase": "idle"})


def test_unknown_request_does_not_look_like_valid_queued_command(tmp_path, monkeypatch):
    reader = github.GitHubReader(tmp_path, REPO, BRANCH)
    fake_get(monkeypatch, reader, [issue(request=None, comments=0)], {})
    assert reader.commands()[0]["items"][0]["status"] == "unknown"


def test_missing_coordination_is_unknown_instead_of_empty_healthy_queue(collector):
    (collector.repo / ".git").mkdir()
    assert not collector._collect("coordination", collector._coordination)
    source = collector.snapshot()["sources"]["coordination"]
    assert source["state"] == "unavailable" and source["data"] is None


def test_retained_diagnostics_budget_preserves_warning_presence():
    rows = []
    for number in range(250):
        rows.append(
            {
                "number": number,
                "partial": False,
                "result": {
                    "ok": True,
                    "head": HEAD,
                    "coordination_error": "Warning " + "界" * 500,
                    "error": "界" * 2000,
                    "verification": {"ok": True, "diagnostic_tail": "界" * 2000},
                },
            }
        )
    github.trim_diagnostics(rows)
    size = sum(
        len(json.dumps(value).encode())
        for row in rows
        for value in (
            row["result"]["coordination_error"],
            row["result"]["error"],
            row["result"]["verification"]["diagnostic_tail"],
        )
    )
    assert size <= 64 * 1024
    assert any(row["partial"] for row in rows)
    assert all(
        row["result"]["coordination_error"]
        and row["result"]["ok"]
        and row["result"]["head"] == HEAD
        for row in rows
    )


def test_published_cache_does_not_alias_mutable_collector_results(collector):
    result = {"items": [{"result": {"ok": True}}]}
    collector._collect("commands", lambda: (result, False))
    result["items"][0]["result"]["ok"] = False
    assert collector.snapshot()["sources"]["commands"]["data"]["items"][0]["result"]["ok"] is True


def test_command_window_keeps_every_open_issue_before_closed_history():
    rows = []
    for number in range(1, 251):
        rows.append(
            {
                "number": number,
                "url": f"https://github.com/{REPO}/issues/{number}",
                "title": "界" * 200,
                "objective": "界" * 500,
                "state": "open",
                "status": "blocked",
                "updated_at": number,
                "partial": False,
                "result": {
                    "ok": False,
                    "issue": number,
                    "head": HEAD,
                    "recovery_pending": True,
                    "verification": {
                        "mode": "full",
                        "counts": {"passed": 5},
                        "steps": [{"step": "pytest", "diagnostic_tail": "界" * 1000}],
                    },
                },
            }
        )
    for number in range(251, 301):
        rows.append(
            {
                "number": number,
                "url": f"https://github.com/{REPO}/issues/{number}",
                "state": "closed",
                "updated_at": number,
                "partial": False,
                "result": {"ok": True, "diagnostic_tail": "界" * 4000},
            }
        )
    rows.sort(key=lambda row: row["number"], reverse=True)
    window, partial = github.command_window(rows)
    assert partial and window["omitted_closed"] > 0
    assert len(json.dumps(window).encode()) <= 1024 * 1024
    assert {row["number"] for row in window["items"] if row["state"] == "open"} == set(
        range(1, 251)
    )
    for row in window["items"]:
        if row["state"] == "open":
            assert row["result"]["recovery_pending"] and row["result"]["head"] == HEAD
            assert row["result"]["verification"]["counts"] == {"passed": 5}
            assert row["url"] == f"https://github.com/{REPO}/issues/{row['number']}"


def test_large_unicode_proposal_queue_stays_visible_and_bounded(collector):
    directory = collector.repo / ".git"
    directory.mkdir()
    proposals = [
        {
            "proposal": f"{number:024x}",
            "worker": "scout",
            "workspace": "local-bridge",
            "objective": "😀" * 500,
            "evidence": ["😀" * 300 for _ in range(12)],
            "priority": "normal",
            "created_at": 1,
        }
        for number in range(100)
    ]
    state = {"version": 1, "leases": {}, "proposals": proposals}
    path = directory / "lbfast-coordination.json"
    path.write_text(json.dumps(state, ensure_ascii=False))
    original = path.read_bytes()
    assert collector._collect("coordination", collector._coordination)
    source = collector.snapshot()["sources"]["coordination"]
    rows = source["data"]["workspaces"][0]["proposals"]
    assert source["partial"] and len(rows) == 100
    assert all(
        row["details_truncated"] and len(json.dumps(row).encode()) <= 7 * 1024 for row in rows
    )
    assert path.read_bytes() == original
    assert len(json.dumps(source).encode()) < 700 * 1024
    commands = [
        {
            "number": number,
            "state": "closed",
            "updated_at": number,
            "partial": False,
            "result": {"ok": True, "diagnostic_tail": "a" * 30000},
        }
        for number in range(50)
    ]
    collector._collect("commands", lambda: github.command_window(commands))
    commits = [
        {"sha": HEAD, "subject": github.safe_text("😀" * 300, 300), "committed_at": 1}
        for _ in range(20)
    ]
    collector._collect(
        "local_git",
        lambda: (
            {
                "workspaces": [
                    {"name": f"workspace-{number}", "commits": commits} for number in range(16)
                ]
            },
            False,
        ),
    )
    assert len(json.dumps(collector.snapshot(), ensure_ascii=True).encode()) < 2 * 1024 * 1024


def test_display_text_limits_include_json_escaping():
    value = github.safe_text("😀" * 500, 500)
    assert len(json.dumps(value).encode()) - 2 <= 500
    assert github.safe_text("a" * 500, 500) == "a" * 500


def test_consult_projection_retains_only_bounded_usage_and_cost_metadata():
    value, malformed = github.project_result(
        body(
            ok=True,
            issue=1,
            operation="consult",
            advisory=True,
            outcome="completed",
            profile="deepseek-review",
            usage_complete=True,
            usage={
                "prompt_tokens": 123,
                "completion_tokens": 45,
                "total_tokens": 168,
                "prompt_cache_hit_tokens": 100,
                "provider_payload": "SECRET",
            },
            estimated_cost_usd="0.001230",
            accounted_usd="0.001230",
            consultation_pending=False,
            advisor={"response": {"text": "PRIVATE RESPONSE"}},
            reasoning_content="PRIVATE REASONING",
            api_key="SECRET KEY",
        ),
        1,
    )
    assert not malformed and value["usage"]["total_tokens"] == 168
    assert value["outcome"] == "completed" and value["advisory"]
    assert value["estimated_cost_usd"] == "0.001230"
    assert "PRIVATE" not in json.dumps(value) and "SECRET" not in json.dumps(value)
    assert github.request_view({"op": "advisor-status"})["operation"] == "advisor-status"


@pytest.mark.parametrize(
    "fields",
    [
        {"advisory": "true"},
        {"consultation_pending": "false"},
        {"usage": {"total_tokens": True}},
        {"usage": {"prompt_tokens": -1}},
        {"outcome": "success"},
        {"estimated_cost_usd": "NaN"},
        {"accounted_usd": "sk-secretsecretsecret"},
    ],
)
def test_invalid_consult_metadata_is_not_success_evidence(fields):
    assert github.project_result(body(ok=True, issue=1, **fields), 1) == (None, True)


@pytest.mark.parametrize(
    "pending,outcome,expected",
    [
        (True, "unknown", "blocked"),
        (False, "incomplete", "unknown"),
        (False, "unknown", "unknown"),
        (False, "completed", "succeeded"),
    ],
)
def test_consult_pending_or_incomplete_is_never_succeeded(
    tmp_path, monkeypatch, pending, outcome, expected
):
    reader = github.GitHubReader(tmp_path, REPO, BRANCH)
    fake_get(
        monkeypatch,
        reader,
        [issue(request={"op": "consult"})],
        {
            1: [
                {
                    "body": body(ok=True, issue=1, consultation_pending=pending, outcome=outcome),
                    "created_at": "2026-09-08T00:00:00Z",
                }
            ]
        },
    )
    assert reader.commands()[0]["items"][0]["status"] == expected


def test_actual_consultation_reservation_is_pending_safe_evidence(tmp_path, monkeypatch):
    from scripts.lbfast_github import result_body

    reservation = result_body(
        {
            "issue": 1,
            "ok": False,
            "operation": "consult",
            "advisory": True,
            "workspace": "local-bridge-builder-a",
            "worker": "selfdev.builder-a",
            "run": "builder-a-current-run",
            "head": HEAD,
            "profile": "flash",
            "context": [{"text": "PRIVATE EXCERPT"}],
            "consultation_pending": True,
            "outcome": "reserved",
            "accounted_usd": "0.012345",
        }
    )
    reader = github.GitHubReader(tmp_path, REPO, BRANCH)
    fake_get(monkeypatch, reader, [issue(request={"op": "consult"})], {1: [{"body": reservation}]})
    row = reader.commands()[0]["items"][0]
    assert row["status"] == "blocked" and not row["malformed"]
    assert row["result"]["consultation_pending"] is True
    assert row["result"]["outcome"] == "reserved"
    assert row["result"]["accounted_usd"] == "0.012345"
    assert "PRIVATE" not in json.dumps(row)


@pytest.mark.parametrize(
    "change",
    [
        {"consultation_pending": False},
        {"consultation_pending": None},
        {"operation": "write"},
        {"ok": True},
        {"advisory": False},
    ],
)
def test_reservation_requires_nonterminal_consultation_identity(change):
    fields = {
        "ok": False,
        "issue": 1,
        "operation": "consult",
        "advisory": True,
        "consultation_pending": True,
        "outcome": "reserved",
        **change,
    }
    assert github.project_result(body(**fields), 1) == (None, True)


def test_command_comment_count_race_retries_without_timestamp_change(tmp_path, monkeypatch):
    reader = github.GitHubReader(tmp_path, REPO, BRANCH)
    comments = {1: []}
    calls = fake_get(monkeypatch, reader, [issue(state="open")], comments)
    first = reader.commands()[0]["items"][0]
    assert first["status"] == "unknown" and first["partial"]
    comments[1] = [{"body": body(ok=True, issue=1, operation="test", head=HEAD)}]
    second = reader.commands()[0]["items"][0]
    assert second["status"] == "succeeded" and not second["partial"]
    assert sum("/comments?" in call for call in calls) == 2
    reader.commands()
    assert sum("/comments?" in call for call in calls) == 2


def test_command_comment_retry_does_not_starve_changed_cached_outcome(tmp_path, monkeypatch):
    reader = github.GitHubReader(tmp_path, REPO, BRANCH)
    rows = [issue(1)]
    comments = {1: [{"body": body(ok=False, issue=1)}]}
    fake_get(monkeypatch, reader, rows, comments)
    assert reader.commands()[0]["items"][0]["status"] == "failed"
    rows[0]["updated_at"] = "2026-09-08T00:01:00Z"
    comments[1] = [{"body": body(ok=True, issue=1)}]
    rows.extend(issue(number) for number in range(2, 23))
    comments.update({number: [] for number in range(2, 23)})
    reader.commands()
    second = {row["number"]: row for row in reader.commands()[0]["items"]}
    assert second[1]["status"] == "succeeded"
    assert all(second[number]["partial"] for number in range(2, 23))


@pytest.mark.parametrize("operation", ["consult", "write"])
def test_original_result_identity_wins_over_edited_issue_body(tmp_path, monkeypatch, operation):
    reader = github.GitHubReader(tmp_path, REPO, BRANCH)
    original = {
        "ok": True,
        "issue": 1,
        "operation": operation,
        "workspace": "local-bridge-builder-a",
        "head": HEAD,
        "replayed": True,
    }
    if operation == "consult":
        original.update(outcome="completed", advisory=True, worker="selfdev.builder-a")
    fake_get(
        monkeypatch,
        reader,
        [
            issue(
                request={
                    "op": "status",
                    "workspace": "local-bridge-builder-b",
                    "worker": "selfdev.builder-b",
                    "objective": "Unrelated edited objective",
                }
            )
        ],
        {1: [{"body": body(**original)}]},
    )
    row = reader.commands()[0]["items"][0]
    assert row["status"] == "succeeded"
    assert row["operation"] == operation
    assert row["workspace"] == "local-bridge-builder-a"
    assert row["worker"] == ("selfdev.builder-a" if operation == "consult" else None)
    assert row["objective"] is None
