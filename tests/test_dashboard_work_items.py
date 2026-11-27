"""Work evidence is bounded, revision/SHA-specific and never inferred from Issue state."""

from __future__ import annotations

import copy
import json

import pytest

from scripts import lbfast_dashboard_data as data
from scripts import lbfast_dashboard_github as github

REPO = "example-owner/local-bridge"
BASE = "1" * 40
START = "2" * 40
CANDIDATE = "3" * 40
INTEGRATED = "4" * 40
REVISION = "workspace-example-r1"
ASSIGNMENT = f"""Local Bridge work item
Assignment owner: selfdev.integrator
Assignment revision: {REVISION}
State: assigned
Builder: selfdev.builder-a
Workspace: local-bridge-builder-a
Branch: builders/local-bridge-a
Starting feature head: {START}
Integration base: {BASE}
Objective: verify the example workspace
"""
# Synthetic records exercise the accepted field formats.
READY = f"""Candidate ready

Work item and assignment revision: #603; `{REVISION}`
Builder and run: `selfdev.builder-a`; `builder-a-example-1`
Workspace and fixed branch: `local-bridge-builder-a`; `builders/local-bridge-a`
Starting feature head: `{START}`
Integration base: `{BASE}`
Candidate: `{CANDIDATE}`
Verification: #614 full verification at exact candidate SHA.
Lease release: #617 terminally released claim `1234567890abcdef12345678` at candidate head.
"""
REVIEW = f"""Optimizer review

Review key: `{REVISION}` / `{CANDIDATE}` / `selfdev.optimizer`
Disposition: **APPROVED** (advisory; Integrator alone accepts/integrates)
"""
ACCEPTED = f"""Accepted integration

Assignment revision: `{REVISION}`
Candidate → integration: `{CANDIDATE}` → `{INTEGRATED}` via #626; integration tree matched.
"""


def item(number=603, **changes):
    return dict(
        number=number,
        title="Local Bridge work item: durability",
        state="open",
        updated_at="2026-09-08T22:00:00Z",
        body=ASSIGNMENT,
        comments=3,
        body_truncated=False,
        **changes,
    )


def comment(body, number=1, minute=1):
    return {
        "id": number,
        "body": body,
        "created_at": f"2026-09-08T21:{minute:02}:00Z",
        "updated_at": f"2026-09-08T21:{minute:02}:00Z",
    }


def events(*bodies):
    return [
        github.work_event(comment(body, i + 1, i + 1), REPO, 603) for i, body in enumerate(bodies)
    ]


def view(*bodies, issue=None, error=None):
    return github.work_item_view(issue or item(), events(*bodies), REPO, error)


def test_candidate_record_links_exact_revision_and_sha():
    row = view(READY, REVIEW, ACCEPTED)
    assert row["status"] == "integrated"
    assert row["assignment_revision"] == REVISION
    assert row["candidate"]["sha"] == row["review"]["sha"] == CANDIDATE
    assert row["review"]["worker"] == "selfdev.optimizer"
    assert row["integration"]["sha"] == INTEGRATED
    assert row["integration"]["candidate_sha"] == CANDIDATE
    assert row["integration"]["command_url"] == f"https://github.com/{REPO}/issues/626"
    assert row["review"]["url"] == f"https://github.com/{REPO}/issues/603#issuecomment-2"
    assert not row["partial"]
    assert "1234567890abcdef12345678" not in json.dumps(row)


def test_assignment_is_present_without_candidate_or_review():
    row = view()
    assert row["status"] == "assigned"
    assert row["candidate"] is row["review"] is row["integration"] is None


@pytest.mark.parametrize("bodies", [(), (READY,), (READY, REVIEW)])
def test_closed_issue_never_implies_integration(bodies):
    closed = item()
    closed["state"] = "closed"
    row = view(*bodies, issue=closed)
    assert row["status"] == "unknown"
    assert row["integration"] is None
    assert "Closed Issue" in row["error"]


def test_old_revision_and_old_sha_reviews_do_not_approve_new_work():
    changed = item()
    changed["body"] = ASSIGNMENT.replace(REVISION, "new-r2")
    assert view(READY, REVIEW, issue=changed)["review"] is None
    newer = READY.replace(CANDIDATE, "a" * 40)
    row = view(READY, REVIEW, newer)
    assert row["status"] == "candidate" and row["candidate"]["sha"] == "a" * 40
    assert row["review"] is None


def test_later_changes_requested_revokes_recorded_approval():
    row = view(READY, REVIEW, REVIEW.replace("APPROVED", "CHANGES REQUESTED"))
    assert row["status"] == "changes_requested"


def test_repeated_identical_candidate_deduplicates_without_losing_approval():
    row = view(READY, REVIEW, READY)
    assert row["status"] == "approved"
    assert row["candidate"]["observed_at"] < row["review"]["observed_at"]


def test_ambiguous_candidate_order_is_unknown():
    records = events(READY, READY.replace(CANDIDATE, "a" * 40))
    records[1]["observed_at"] = records[0]["observed_at"]
    row = github.work_item_view(item(), records, REPO)
    assert row["status"] == "unknown" and "Ambiguous" in row["error"]


def test_candidate_assignment_mismatch_and_unreviewed_integration_are_unknown():
    assert view(READY.replace(START, "a" * 40))["status"] == "unknown"
    row = view(READY, ACCEPTED)
    assert row["status"] == "unknown" and row["integration"]["sha"] == INTEGRATED


def test_disagreeing_integration_records_are_unknown():
    row = view(READY, REVIEW, ACCEPTED, ACCEPTED.replace(INTEGRATED, "a" * 40))
    assert row["status"] == "unknown" and "Conflicting" in row["error"]


def test_actual_alternate_review_key_and_legacy_acceptance_styles():
    alternate = f"""Optimizer review
Review key: assignment revision {REVISION}; candidate {CANDIDATE}; reviewer selfdev.optimizer
Disposition: APPROVED
"""
    accepted = f"""Accepted by selfdev.integrator.
Candidate {CANDIDATE} (tree {"b" * 40}) -> integration {INTEGRATED} through #626.
"""
    assert view(READY, alternate, accepted)["status"] == "integrated"


def test_actual_candidate_663_style_is_a_candidate_not_an_approval():
    ready = f"""Candidate ready
Review key: assignment revision `{REVISION}`, candidate `{CANDIDATE}`, requested reviewer `selfdev.optimizer`.
Worker/run: `selfdev.builder-a` / `run-1`
Workspace/branch: `local-bridge-builder-a` / `builders/local-bridge-a`
Starting feature SHA: `{START}`
Integration base: `{BASE}`
Candidate SHA/tree: `{CANDIDATE}` / `{"c" * 40}`
"""
    row = view(ready)
    assert row["status"] == "candidate" and row["review"] is None


def test_actual_347_accepted_body_style_still_requires_exact_candidate_review():
    issue = item()
    issue["state"] = "closed"
    issue["body"] += f"""Accepted candidate: {CANDIDATE}
Integration: LBFAST #401 expressed the reviewed candidate and produced integration SHA {INTEGRATED}, tree {"b" * 40}. Full verification passed.
"""
    assert view(READY, REVIEW, issue=issue)["status"] == "integrated"
    assert view(READY, issue=issue)["status"] == "unknown"


@pytest.mark.parametrize(
    "text",
    [
        READY + "\nCandidate: " + CANDIDATE,
        READY.replace(CANDIDATE, CANDIDATE[:8]),
        REVIEW.replace("selfdev.optimizer", "selfdev.builder-a"),
        REVIEW.replace("APPROVED", "not APPROVED"),
    ],
)
def test_ambiguous_or_unsupported_records_cannot_become_evidence(text):
    with pytest.raises(github.ObservationError):
        github.work_event(comment(text), REPO, 603)


def test_projection_bounds_and_redacts_untrusted_fields():
    issue = item()
    issue["body"] = ASSIGNMENT.replace(
        "verify the example workspace",
        "claim " + "a" * 24 + " sk-secretsecretsecretsecret <script>x</script>",
    )
    row = view(issue=issue)
    assert "[redacted]" in row["objective"]
    assert "a" * 24 not in row["objective"] and "sk-secret" not in row["objective"]
    issue["body_truncated"] = True
    assert view(issue=issue)["status"] == "unknown"
    c = comment(READY)
    c["body_truncated"] = True
    with pytest.raises(github.ObservationError):
        github.work_event(c, REPO, 603)
    with pytest.raises(github.ObservationError):
        github.work_event(comment("😀" * 5000), REPO, 603)


def reader_setup(tmp_path, monkeypatch, rows=None, records=None):
    reader = github.GitHubReader(tmp_path, REPO, "workbench")
    rows = rows if rows is not None else [item()]
    records = (
        records
        if records is not None
        else [comment(READY), comment(REVIEW, 2, 2), comment(ACCEPTED, 3, 3)]
    )
    calls = []

    def get(endpoint, _query=None):
        calls.append(endpoint)
        if endpoint.startswith("search/issues?"):
            matches = [] if "state%3Aclosed" in endpoint else rows
            return {"count": len(matches), "incomplete": False, "items": matches}
        return records

    monkeypatch.setattr(reader, "get", get)
    return reader, calls


def test_search_retains_work_items_without_command_window_dependency(tmp_path, monkeypatch):
    reader, calls = reader_setup(tmp_path, monkeypatch)
    snapshot, partial = reader.work_items()
    assert snapshot["items"][0]["status"] == "integrated" and not partial
    assert all("state%3A" in call for call in calls[:2])
    assert not any("issues?state=" in call for call in calls)
    before = len(calls)
    reader.work_items()
    assert len(calls) - before == 2  # unchanged comments reuse projected cache


def test_deferred_collection_converges_and_does_not_claim_assigned(tmp_path, monkeypatch):
    rows = [item(number=i) for i in range(1, 10)]
    for row in rows:
        row["comments"] = 0
    reader, _calls = reader_setup(tmp_path, monkeypatch, rows, [])
    first, partial = reader.work_items()
    assert partial and sum(row["status"] == "unknown" for row in first["items"]) == 1
    second, partial = reader.work_items()
    assert not partial and all(row["status"] == "assigned" for row in second["items"])


def test_failed_changed_comment_fetch_retains_evidence_as_unknown(tmp_path, monkeypatch):
    row = item()
    reader, _calls = reader_setup(tmp_path, monkeypatch, [row])
    assert reader.work_items()[0]["items"][0]["status"] == "integrated"
    row["updated_at"] = "2026-09-08T23:00:00Z"
    monkeypatch.setattr(
        reader,
        "work_details",
        lambda _item: (_ for _ in ()).throw(github.ObservationError("Unavailable")),
    )
    result, partial = reader.work_items()
    assert partial and result["items"][0]["status"] == "unknown"
    assert result["items"][0]["integration"]["sha"] == INTEGRATED


def test_truncated_comment_history_never_becomes_green(tmp_path, monkeypatch):
    reader, _calls = reader_setup(tmp_path, monkeypatch)
    row = item()
    row["comments"] = 101
    calls = []

    def get(endpoint, _query=None):
        calls.append(endpoint)
        return (
            [comment("ordinary comment", i + 1) for i in range(50)]
            if "page=1" in endpoint
            else [comment(ACCEPTED)]
        )

    monkeypatch.setattr(reader, "get", get)
    result = reader.work_details(row)
    assert result["error"] and len(calls) == 2
    assert "page=3" in calls[-1] and "100-comment" in result["error"]


def test_search_overflow_is_explicit_and_malformed_search_keeps_last_good(tmp_path, monkeypatch):
    reader, _calls = reader_setup(tmp_path, monkeypatch)
    monkeypatch.setattr(
        reader, "get", lambda *_args: {"count": 999, "incomplete": True, "items": []}
    )
    result, partial = reader.work_items()
    assert partial and result == {"items": [], "omitted": 1998}
    collector = data.DashboardCollector(tmp_path, REPO, "workbench")
    collector._collect("work_items", lambda: ({"items": [view(READY, REVIEW)]}, False))
    before = copy.deepcopy(collector.snapshot()["sources"]["work_items"]["data"])
    monkeypatch.setattr(
        reader, "get", lambda *_args: {"count": True, "incomplete": False, "items": []}
    )
    assert not collector._collect("work_items", reader.work_items)
    source = collector.snapshot()["sources"]["work_items"]
    assert source["state"] == "stale" and source["data"] == before


def test_refresh_collects_work_items_in_background_snapshot_never_fetches(tmp_path, monkeypatch):
    collector = data.DashboardCollector(tmp_path, REPO, "workbench")
    for method in ("refs", "commands", "work_items"):
        monkeypatch.setattr(collector.github, method, lambda: ({"items": []}, False))
    collector.refresh_github()
    assert collector.snapshot()["sources"]["work_items"]["state"] == "fresh"
    monkeypatch.setattr(collector.github, "work_items", lambda: pytest.fail("snapshot did I/O"))
    assert collector.snapshot()["sources"]["work_items"]["data"] == {"items": []}


def test_search_uses_only_fixed_repository_scoped_get(tmp_path, monkeypatch):
    reader = github.GitHubReader(tmp_path, REPO, "workbench")
    calls = []

    def run(argv, **_kwargs):
        calls.append(argv)
        return json.dumps({"count": 0, "incomplete": False, "items": []})

    monkeypatch.setattr(github, "read_command", run)
    reader.work_items()
    assert len(calls) == 2
    assert all(argv[:4] == ["gh", "api", "--method", "GET"] for argv in calls)
    assert all("repo%3Aexample-owner%2Flocal-bridge" in argv[4] for argv in calls)
    assert all("--paginate" not in argv for argv in calls)


@pytest.mark.parametrize(
    "extra",
    [
        f"Review key: other-r2 / {CANDIDATE} / selfdev.optimizer",
        f"Candidate SHA/tree: {'a' * 40} / {'b' * 40}",
        "Worker/run: selfdev.builder-b / run-other",
        "Workspace/branch: local-bridge-builder-b / builders/local-bridge-b",
        f"Starting feature SHA: {'a' * 40}",
        f"Pinned integration base: {'a' * 40}",
        "Assignment revision: other-r2",
    ],
)
def test_conflicting_candidate_aliases_never_receive_approval(extra):
    with pytest.raises(github.ObservationError, match="Conflicting"):
        github.work_event(comment(READY + "\n" + extra), REPO, 603)


def test_matching_normalized_aliases_are_accepted():
    ready = (
        READY
        + f"""\nReview key: {REVISION} / {CANDIDATE} / selfdev.optimizer
Candidate SHA/tree: {CANDIDATE} / {"b" * 40}
Worker/run: selfdev.builder-a / builder-a-example-1
Workspace/branch: local-bridge-builder-a / builders/local-bridge-a
Starting feature SHA: {START}
Pinned integration base: {BASE}
"""
    )
    assert view(ready, REVIEW)["status"] == "approved"


def test_conflicting_assignment_base_alias_is_unknown():
    issue = item()
    issue["body"] += f"Integration target: {'a' * 40}\n"
    assert view(READY, REVIEW, issue=issue)["status"] == "unknown"


def test_new_combined_packet_records_initial_and_postalignment_start_separately():
    aligned = "a" * 40
    issue = item()
    issue["body"] = ASSIGNMENT.replace("Starting feature head:", "Initial feature head:").replace(
        "Integration base:", "Pinned integration base:"
    )
    issue["body"] += """Alignment stage: copy exact recorded target tree
Implementation stage: preauthorized after equality
Implementation starting head: builder records aligned SHA
"""
    ready = READY.replace("Starting feature head:", "Initial feature head:").replace(
        "Integration base:", "Pinned integration base:"
    )
    ready += f"Implementation starting head: {aligned}\n"
    row = view(ready, REVIEW, ACCEPTED, issue=issue)
    assert row["status"] == "integrated"
    assert row["initial_head"] == row["candidate"]["initial_head"] == START
    assert row["starting_head"] is None and row["candidate"]["starting_head"] == aligned
    issue["body"] = issue["body"].replace("builder records aligned SHA", "b" * 40)
    assert view(ready, REVIEW, issue=issue)["status"] == "unknown"


def test_temporary_comment_count_mismatch_retries_without_issue_timestamp_change(
    tmp_path, monkeypatch
):
    reader, calls = reader_setup(tmp_path, monkeypatch)
    original = reader.get
    fetched = 0

    def get(endpoint, query=None):
        nonlocal fetched
        result = original(endpoint, query)
        if "/comments?" in endpoint:
            fetched += 1
            if fetched == 1:
                return result[:2]
        return result

    monkeypatch.setattr(reader, "get", get)
    assert reader.work_items()[0]["items"][0]["status"] == "unknown"
    assert reader.work_items()[0]["items"][0]["status"] == "integrated"
    assert fetched == 2 and len(calls) == 6


def test_review_revision_alias_and_mixed_integration_aliases_reject_conflicts():
    with pytest.raises(github.ObservationError, match="Conflicting"):
        github.work_event(comment(REVIEW + "\nAssignment revision: other-r2"), REPO, 603)
    conflicting = ACCEPTED + f"\nCandidate {CANDIDATE} -> integration {'a' * 40} through #627.\n"
    with pytest.raises(github.ObservationError, match="Conflicting"):
        github.work_event(comment(conflicting), REPO, 603)
    matching = ACCEPTED + f"\nCandidate {CANDIDATE} -> integration {INTEGRATED} through #626.\n"
    assert view(READY, REVIEW, matching)["status"] == "integrated"
