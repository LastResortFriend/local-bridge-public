"""A workspace observation failure must not erase another workspace's evidence."""

from __future__ import annotations

import json
import os
import subprocess
import time

import pytest

from scripts import lbfast_dashboard_data as data
from scripts import lbfast_dashboard_github as github

REPO = "example-owner/local-bridge"
BRANCH = "workbench"
HEAD = "a" * 40


def result_body(**value):
    return "LBFAST RESULT\n```json\n" + json.dumps(value) + "\n```\n"


def git(repo, *args):
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, text=True, capture_output=True
    ).stdout.strip()


@pytest.fixture
def collector(tmp_path):
    control, builder = tmp_path / "control", tmp_path / "builder"
    control.mkdir()
    builder.mkdir()
    value = data.DashboardCollector(control, REPO, BRANCH)
    value._workspaces["builder-a"] = {
        "repo": builder,
        "github_repo": REPO,
        "branch": "builder/a",
    }
    return value


def coordination_file(collector, *, proposals=()):
    for spec in collector._workspaces.values():
        (spec["repo"] / ".git").mkdir(exist_ok=True)
    path = collector.repo / ".git/lbfast-coordination.json"
    path.write_text(json.dumps({"version": 1, "leases": {}, "proposals": list(proposals)}))
    return path


def write_marker(collector, workspace, issue):
    spec = collector._workspaces[workspace]
    path = spec["repo"] / ".git/lbfast-active-write.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "workspace": workspace,
                "github_repo": spec["github_repo"],
                "branch": spec["branch"],
                "issue": issue,
                "before": HEAD,
            }
        )
    )
    return path


def rows(collector, source):
    return {
        row["name"]: row for row in collector.snapshot()["sources"][source]["data"]["workspaces"]
    }


def fake_git(collector, monkeypatch):
    failures = set()

    def observe(repo, *args, **_kwargs):
        if repo in failures:
            raise github.ObservationError("Workspace Git unavailable")
        if args == ("rev-parse", "--show-toplevel"):
            return str(repo)
        if args == ("rev-parse", "HEAD"):
            return HEAD
        if args == ("branch", "--show-current"):
            return next(
                spec["branch"] for spec in collector._workspaces.values() if spec["repo"] == repo
            )
        return ""

    monkeypatch.setattr(collector, "_git", observe)
    return failures


@pytest.mark.parametrize("branch_state", ["wrong", "detached"])
@pytest.mark.parametrize("previous_good", [False, True])
def test_wrong_branch_isolated_without_refreshing_good_evidence(
    collector, monkeypatch, branch_state, previous_good
):
    for spec in collector._workspaces.values():
        repo = spec["repo"]
        git(repo, "init", "-b", spec["branch"])
        git(repo, "config", "user.email", "tests@example.com")
        git(repo, "config", "user.name", "Dashboard Tests")
        (repo / "source.txt").write_text("unchanged\n")
        git(repo, "add", "source.txt")
        git(repo, "commit", "-m", "Registered baseline")
    clock = [1000.0]
    monkeypatch.setattr(data.time, "time", lambda: clock[0])
    if previous_good:
        assert collector._collect("local_git", collector._local_git)
        original = rows(collector, "local_git")["local-bridge"]
    if branch_state == "wrong":
        git(collector.repo, "checkout", "-b", "unregistered/branch")
    else:
        git(collector.repo, "checkout", "--detach", "HEAD")
    index = collector.repo / ".git/index"

    def checkout_state():
        return (
            index.read_bytes(),
            index.stat().st_mtime_ns,
            (collector.repo / ".git/HEAD").read_bytes(),
            git(collector.repo, "show-ref"),
            (collector.repo / "source.txt").read_bytes(),
        )

    before = checkout_state()
    clock[0] += 5
    assert collector._collect("local_git", collector._local_git)
    observed = rows(collector, "local_git")
    bad = observed["local-bridge"]
    assert bad["state"] == ("stale" if previous_good else "unavailable")
    assert "registered branch" in bad["error"]
    assert bad["attempted_at"] == clock[0]
    if previous_good:
        for field in ("head", "branch", "clean", "commits", "observed_at"):
            assert bad[field] == original[field]
    else:
        assert bad["head"] is None and bad["clean"] is None and bad["observed_at"] is None
    assert observed["builder-a"]["state"] == "fresh"
    assert observed["builder-a"]["clean"] is True
    assert observed["builder-a"]["observed_at"] == clock[0]
    assert collector.snapshot()["sources"]["local_git"]["partial"]
    assert checkout_state() == before
    git(collector.repo, "checkout", BRANCH)
    clock[0] += 5
    assert collector._collect("local_git", collector._local_git)
    restored = rows(collector, "local_git")["local-bridge"]
    assert restored["state"] == "fresh" and restored["clean"] is True
    assert restored["error"] is None and restored["observed_at"] == clock[0]
    assert not collector.snapshot()["sources"]["local_git"]["partial"]


def test_bad_git_workspace_does_not_hide_healthy_checkout(collector):
    builder = collector._workspaces["builder-a"]["repo"]
    git(builder, "init", "-b", "builder/a")
    git(builder, "config", "user.email", "tests@example.com")
    git(builder, "config", "user.name", "Dashboard Tests")
    (builder / "source.txt").write_text("unchanged\n")
    git(builder, "add", "source.txt")
    git(builder, "commit", "-m", "Healthy builder")
    index = builder / ".git/index"
    before = (index.read_bytes(), index.stat().st_mtime_ns, git(builder, "show-ref"))
    assert collector._collect("local_git", collector._local_git)
    source = collector.snapshot()["sources"]["local_git"]
    observed = rows(collector, "local_git")
    assert source["state"] == "fresh" and source["partial"]
    assert observed["local-bridge"]["state"] == "unavailable"
    assert observed["local-bridge"]["head"] is None
    assert observed["local-bridge"]["clean"] is None
    assert observed["builder-a"]["state"] == "fresh" and observed["builder-a"]["clean"]
    assert observed["builder-a"]["head"] == git(builder, "rev-parse", "HEAD")
    assert before == (index.read_bytes(), index.stat().st_mtime_ns, git(builder, "show-ref"))


def test_failed_row_retains_original_age_without_staling_healthy_rows(collector, monkeypatch):
    failures = fake_git(collector, monkeypatch)
    clock = [1000.0]
    monkeypatch.setattr(data.time, "time", lambda: clock[0])
    assert collector._collect("local_git", collector._local_git)
    original = rows(collector, "local_git")["local-bridge"]
    clock[0] += 5
    failures.add(collector.repo)
    assert collector._collect("local_git", collector._local_git)
    observed = rows(collector, "local_git")
    assert observed["local-bridge"]["head"] == original["head"]
    assert observed["local-bridge"]["observed_at"] == original["observed_at"]
    assert observed["local-bridge"]["attempted_at"] == clock[0]
    assert observed["local-bridge"]["state"] == "stale"
    assert observed["builder-a"]["state"] == "fresh"
    assert observed["builder-a"]["observed_at"] == clock[0]
    failures.clear()
    clock[0] += 5
    assert collector._collect("local_git", collector._local_git)
    refreshed = rows(collector, "local_git")["local-bridge"]
    assert refreshed["state"] == "fresh" and refreshed["error"] is None
    assert refreshed["observed_at"] == clock[0]


def test_refresh_budget_keeps_unknown_rows_and_rotates_to_avoid_starvation(collector, monkeypatch):
    clock = [0.0]
    calls = []

    def observe(repo, *args, **kwargs):
        assert 0 < kwargs["timeout"] <= 2
        calls.append(repo)
        if repo == collector.repo:
            clock[0] += 10
        if args == ("rev-parse", "--show-toplevel"):
            return str(repo)
        if args == ("branch", "--show-current"):
            return "builder/a"
        return HEAD if args == ("rev-parse", "HEAD") else ""

    monkeypatch.setattr(data.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(collector, "_git", observe)
    assert collector._collect("local_git", collector._local_git)
    observed = rows(collector, "local_git")
    assert len(observed) == 2 and all(row["state"] == "unavailable" for row in observed.values())
    assert "budget" in observed["builder-a"]["error"]
    calls.clear()
    assert collector._collect("local_git", collector._local_git)
    assert calls[0] == collector._workspaces["builder-a"]["repo"]
    assert rows(collector, "local_git")["builder-a"]["state"] == "fresh"


@pytest.mark.parametrize("kind", ["invalid", "symlink", "fifo", "directory", "wrong-workspace"])
def test_bad_marker_preserves_other_workspace_and_valid_shared_coordination(collector, kind):
    state = coordination_file(collector)
    bad = write_marker(collector, "local-bridge", 3)
    good = write_marker(collector, "builder-a", 4)
    bad.unlink()
    if kind == "symlink":
        bad.symlink_to(good)
    elif kind == "fifo":
        os.mkfifo(bad)
    elif kind == "directory":
        bad.mkdir()
    else:
        bad.write_text("{" if kind == "invalid" else good.read_text())
    before = (state.read_bytes(), good.read_bytes(), bad.lstat())
    assert collector._collect("coordination", collector._coordination)
    observed = rows(collector, "coordination")
    source = collector.snapshot()["sources"]["coordination"]
    assert source["state"] == "fresh" and source["partial"]
    assert observed["local-bridge"]["state"] == "fresh"
    assert observed["local-bridge"]["active_write"]["state"] == "unavailable"
    assert observed["local-bridge"]["active_write"]["error"]
    assert observed["builder-a"]["active_write"]["state"] == "fresh"
    assert observed["builder-a"]["active_write"]["data"]["issue"] == 4
    assert source["data"]["active_writes"] == [
        {"workspace": "builder-a", "issue": 4, "before": HEAD}
    ]
    assert before == (state.read_bytes(), good.read_bytes(), bad.lstat())


def test_stale_marker_retains_previous_issue_and_its_timestamp(collector, monkeypatch):
    coordination_file(collector)
    path = write_marker(collector, "local-bridge", 3)
    clock = [1000.0]
    monkeypatch.setattr(data.time, "time", lambda: clock[0])
    assert collector._collect("coordination", collector._coordination)
    clock[0] += 5
    path.write_text("{")
    assert collector._collect("coordination", collector._coordination)
    observed = rows(collector, "coordination")
    marker = observed["local-bridge"]["active_write"]
    assert marker["state"] == "stale" and marker["data"]["issue"] == 3
    assert marker["observed_at"] == 1000 and marker["attempted_at"] == clock[0]
    assert observed["local-bridge"]["observed_at"] == clock[0]
    assert observed["builder-a"]["active_write"]["state"] == "fresh"
    assert observed["builder-a"]["active_write"]["data"] is None
    path.unlink()
    clock[0] += 5
    assert collector._collect("coordination", collector._coordination)
    assert rows(collector, "coordination")["local-bridge"]["active_write"]["data"] is None
    assert collector.snapshot()["sources"]["coordination"]["data"]["active_writes"] == []


def test_snapshot_ages_workspace_and_marker_without_refreshing_them(collector, monkeypatch):
    coordination_file(collector)
    fake_git(collector, monkeypatch)
    clock = [1000.0]
    monkeypatch.setattr(data.time, "time", lambda: clock[0])
    assert collector._collect("local_git", collector._local_git)
    assert collector._collect("coordination", collector._coordination)
    clock[0] += 21
    assert rows(collector, "local_git")["builder-a"]["state"] == "stale"
    assert rows(collector, "coordination")["builder-a"]["active_write"]["state"] == "stale"
    assert rows(collector, "coordination")["builder-a"]["active_write"]["observed_at"] == 1000


def test_valid_large_unicode_backlog_keeps_registered_rows_and_bounded_projection(collector):
    proposals = [
        {
            "proposal": f"{number:024x}",
            "worker": "scout",
            "workspace": "local-bridge" if number < 60 else f"historical-{number}",
            "objective": "😀" * 500,
            "evidence": ["😀" * 300] * 12,
            "priority": "high",
            "created_at": 1,
        }
        for number in range(100)
    ]
    path = coordination_file(collector, proposals=proposals)
    original = path.read_bytes()
    assert len(original) > 2 * 1024 * 1024
    assert collector._collect("coordination", collector._coordination)
    source = collector.snapshot()["sources"]["coordination"]
    observed = rows(collector, "coordination")
    assert source["state"] == "fresh" and source["partial"]
    assert len(observed) == 32 and source["data"]["omitted_workspaces"] == 10
    assert {"local-bridge", "builder-a"} <= observed.keys()
    assert len(observed["local-bridge"]["proposals"]) == 60
    assert len(json.dumps(source).encode()) < 700 * 1024
    assert path.read_bytes() == original


def test_full_registry_remains_visible_with_history_and_fits_snapshot_budget(collector):
    names = ["local-bridge", *(f"builder-{number}" for number in range(31))]
    registry = {
        "version": 1,
        "workspaces": {
            name: {
                "path": str(collector.repo.parent / name),
                "github_repo": REPO,
                "branch": f"builders/{name}",
            }
            for name in names
        },
    }
    config = collector.repo / "config"
    config.mkdir()
    (config / "workspaces.json").write_text(json.dumps(registry))
    assert collector._collect("registry", collector._registry)
    assert len(collector._workspaces) == 32
    for name in names:
        # The fixed registry parser validates workstation paths; observation fixtures
        # remain isolated scratch directories and never create workstation checkouts.
        repo = collector.repo.parent / name
        repo.mkdir()
        collector._workspaces[name]["repo"] = repo
    proposals = [
        {
            "proposal": f"{number:024x}",
            "worker": "scout",
            "workspace": "local-bridge" if number < 99 else "historical",
            "objective": "😀" * 500,
            "evidence": ["😀" * 300] * 12,
            "priority": "high",
            "created_at": 1,
        }
        for number in range(100)
    ]
    (collector.repo / ".git").mkdir()
    coordination_file(collector, proposals=proposals)
    assert collector._collect("coordination", collector._coordination)
    observed = collector.snapshot()["sources"]["coordination"]
    assert observed["state"] == "fresh" and observed["partial"]
    assert {row["name"] for row in observed["data"]["workspaces"]} == set(names)
    assert observed["data"]["omitted_workspaces"] == 1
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
        lambda: ({"workspaces": [{"name": name, "commits": commits} for name in names]}, False),
    )
    assert len(json.dumps(collector.snapshot(), ensure_ascii=True).encode()) < 2 * 1024 * 1024


def blocked(**extra):
    return {
        "state": "blocked",
        "stage": "startup_recovery",
        "error": "Recovery still pending",
        "observed_at": time.time(),
        "issue": 3,
        **extra,
    }


@pytest.mark.parametrize(
    "recovery",
    [
        None,
        {},
        blocked(state="ready"),
        blocked(issue=True),
        blocked(observed_at="bad"),
        blocked(error=4),
    ],
)
def test_malformed_recovery_cannot_become_a_success(recovery):
    assert github.project_result(result_body(ok=True, issue=1, workspace_recovery=recovery), 1) == (
        None,
        True,
    )


def test_blocked_diagnostic_is_not_green_and_recovery_check_is_a_known_operation(
    tmp_path, monkeypatch
):
    reader = github.GitHubReader(tmp_path, REPO, BRANCH)
    recovery = blocked(error="界" * 2000 + " ghp_secretToken")
    body = result_body(ok=True, issue=1, workspace="builder-a", workspace_recovery=recovery)

    def get(endpoint, _query=None):
        if endpoint.startswith("issues?"):
            items = (
                []
                if "state=open" in endpoint
                else [
                    {
                        "number": 1,
                        "title": "LBFAST builder status",
                        "state": "closed",
                        "comments": 1,
                        "request": {"op": "recovery-check", "workspace": "builder-a"},
                    }
                ]
            )
            return {"count": len(items), "items": items}
        return {"count": 1, "items": [{"body": body, "body_truncated": False}]}

    monkeypatch.setattr(reader, "get", get)
    row = reader.commands()[0]["items"][0]
    assert row["operation"] == "recovery-check" and row["status"] == "blocked"
    assert row["result"]["ok"] is True
    projected = row["result"]["workspace_recovery"]
    assert projected["state"] == "blocked" and projected["issue"] == 3
    assert len(json.dumps(projected["error"]).encode()) <= 1002
    assert "ghp_" not in json.dumps(projected)


def test_clear_recovery_and_bounded_diagnostic_window_keep_identity():
    value, invalid = github.project_result(
        result_body(ok=True, issue=1, workspace_recovery={"state": "clear", "checked_at": 123}), 1
    )
    assert not invalid and value["workspace_recovery"] == {"state": "clear", "checked_at": 123}
    rows = [
        {
            "number": number,
            "state": "open",
            "url": f"https://github.com/{REPO}/issues/{number}",
            "status": "blocked",
            "updated_at": number,
            "partial": False,
            "result": {
                "ok": True,
                "issue": number,
                "workspace_recovery": blocked(error="界" * 1000),
            },
        }
        for number in range(1, 251)
    ]
    github.trim_diagnostics(rows)
    assert (
        sum(len(json.dumps(row["result"]["workspace_recovery"]["error"]).encode()) for row in rows)
        <= 64 * 1024
    )
    window, partial = github.command_window(rows)
    assert partial and len(window["items"]) == 250
    for row in window["items"]:
        assert row["result"]["workspace_recovery"]["state"] == "blocked"
        assert row["result"]["workspace_recovery"]["issue"] == 3
        assert row["result"]["workspace_recovery"]["error"]
