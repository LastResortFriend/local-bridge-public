"""Real disposable Git and outbox; all provider/mailbox effects are mocked."""

import sqlite3
import subprocess
from pathlib import Path

import pytest

from scripts import lbfast_native_inspect as native
from scripts.lbfast_prompt_console import ConsoleError, PromptConsole, encoded

ROOT = "b" * 32


def excerpt(lo=1, hi=18, path="README.md"):
    return {"path": path, "start_line": lo, "end_line": hi}


def request(identity=ROOT):
    return {
        "id": identity,
        "workspace": "local-bridge",
        "profile": "flash",
        "prompt": "Identify what the source says, citing the relevant range.",
        "excerpts": [excerpt()],
    }


def reading(lo=19, hi=25):
    return {"version": 1, "action": "read", "excerpts": [excerpt(lo, hi)]}


def finding(lo=1, hi=18):
    return {
        "version": 1,
        "action": "finish",
        "summary": "A source-backed finding, not a test result.",
        "evidence": [excerpt(lo, hi)],
    }


class FakeMailbox(native.InspectionAdapter):
    """Real preflight/budget identity; replace only network effects."""

    def __init__(self, repo, db):
        super().__init__(repo, db, "example-owner/local-bridge")
        self.posts = []
        self.answers = []
        self.unknown_post = False
        self.found = None
        self.command_runs = []

    def create(self, key, command):
        self.posts.append((key, command))
        self.command_runs.append(command["run"])
        if self.unknown_post:
            raise OSError("simulated unknown POST")
        return 1000 + len(self.posts)

    def find(self, key, command):
        return self.found

    def result(self, number, command):
        if not self.answers:
            return None
        item = self.answers.pop(0)
        if isinstance(item, str):
            return {"state": item, "text": "", "accounted_usd": "0.10"}
        return {"state": "completed", "text": encoded(item), "accounted_usd": "0.02"}


@pytest.fixture
def environment(tmp_path, monkeypatch):
    repo = tmp_path / "Projects/local-bridge"
    repo.mkdir(parents=True)

    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=repo, capture_output=True, text=True, check=True
        ).stdout.strip()

    git("init", "-b", "workbench")
    git("config", "user.name", "Native inspection fixture")
    git("config", "user.email", "native@example.invalid")
    (repo / "config").mkdir()
    (repo / "config/advisors.json").write_bytes(
        (Path(__file__).parents[1] / "tests/fixtures/advisors-enabled.json").read_bytes()
    )
    (repo / "config/workspaces.json").write_text(
        encoded(
            {
                "version": 1,
                "workspaces": {
                    "local-bridge": {
                        "path": str(repo),
                        "github_repo": "example-owner/local-bridge",
                        "branch": "workbench",
                        "recipes": ["inspect-status", "full-verify"],
                    }
                },
            }
        )
    )
    (repo / "README.md").write_text("".join(f"Source line {n}\n" for n in range(1, 61)))
    git("add", ".")
    git("commit", "-m", "fixture")
    from scripts import lbfast_advisor as advisor

    def no_provider(*_args, **_kwargs):
        pytest.fail("offline inspection must never access provider credentials or network")

    monkeypatch.setattr(advisor, "load_api_key", no_provider)
    monkeypatch.setattr(advisor, "fixed_https_transport", no_provider)
    path = tmp_path / "outbox.sqlite3"
    connections = []

    def reopen():
        db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        connections.append(db)
        adapter = FakeMailbox(repo, db)
        outbox = PromptConsole(db, adapter)
        controller = native.InspectionController(outbox)
        return controller, outbox, adapter

    yield reopen, git, repo
    for db in connections:
        db.close()


def tick(controller, outbox):
    controller.advance(ROOT)
    outbox.db.execute("UPDATE prompts SET checked=0")
    outbox.tick()
    controller.advance(ROOT)


def test_full_local_read_reason_read_finish_with_one_budget_identity(environment):
    reopen, git, repo = environment
    controller, outbox, adapter = reopen()
    original = git("rev-parse", "HEAD")
    index = (repo / ".git/index").read_bytes()
    controller.start(request())
    tick(controller, outbox)
    adapter.answers.append(reading())
    tick(controller, outbox)
    tick(controller, outbox)
    adapter.answers.append(finding(1, 25))
    tick(controller, outbox)
    snapshot = controller.snapshot(ROOT)
    assert snapshot["state"] == "completed"
    assert snapshot["head"] == original
    assert [item["issue"] for item in snapshot["turns"]] == [1001, 1002]
    assert snapshot["finding"]["evidence"] == [excerpt(1, 25)]
    assert adapter.command_runs == ["native-inspect-" + ROOT] * 2
    assert all(command["worker"] == "native.inspector" for _, command in adapter.posts)
    assert len(adapter.posts[1][1]["excerpts"]) == 2
    assert all(command["op"] == "consult" for _, command in adapter.posts)
    assert not snapshot["workspace_writes"] and not snapshot["scheduled"]
    assert (repo / ".git/index").read_bytes() == index
    assert git("rev-parse", "HEAD") == original
    for _ in range(3):
        tick(controller, outbox)
    assert len(adapter.posts) == 2


def test_three_round_ceiling_never_creates_a_fourth_call(environment):
    reopen, _, _ = environment
    controller, outbox, adapter = reopen()
    controller.start(request())
    for lo, hi in [(19, 25), (26, 30), (31, 35)]:
        tick(controller, outbox)
        adapter.answers.append(reading(lo, hi))
        tick(controller, outbox)
    snapshot = controller.snapshot(ROOT)
    assert snapshot["state"] == "blocked" and len(adapter.posts) == 3
    assert len(set(adapter.command_runs)) == 1
    assert snapshot["turns"][-1]["accounted_usd"] == "0.02"
    assert controller.start(request()) == ROOT
    tick(controller, outbox)
    assert len(adapter.posts) == 3


def test_restart_replays_original_reply_without_reposting(environment):
    reopen, _, _ = environment
    controller, outbox, adapter = reopen()
    controller.start(request())
    tick(controller, outbox)
    first_id = controller.snapshot(ROOT)["turns"][0]["request"]
    outbox.db.close()
    controller, outbox, adapter = reopen()
    adapter.answers.append(reading())
    tick(controller, outbox)
    tick(controller, outbox)
    assert len(adapter.posts) == 1
    assert adapter.command_runs == ["native-inspect-" + ROOT]
    assert controller.snapshot(ROOT)["turns"][0]["request"] == first_id


def test_lost_post_receipt_retains_original_and_never_resends(environment):
    reopen, _, _ = environment
    controller, outbox, adapter = reopen()
    controller.start(request())
    adapter.unknown_post = True
    tick(controller, outbox)
    assert controller.snapshot(ROOT)["turns"][0]["state"] == "submission_unknown"
    for _ in range(3):
        tick(controller, outbox)
    assert len(adapter.posts) == 1
    outbox.db.close()
    controller, outbox, adapter = reopen()
    tick(controller, outbox)
    assert adapter.posts == []
    adapter.found = 1001
    tick(controller, outbox)
    adapter.answers.append(finding())
    tick(controller, outbox)
    assert controller.snapshot(ROOT)["state"] == "completed" and adapter.posts == []


@pytest.mark.parametrize("outcome", ["unknown", "incomplete", "refused"])
def test_noncomplete_provider_outcomes_stop_without_a_replacement(environment, outcome):
    reopen, _, _ = environment
    controller, outbox, adapter = reopen()
    controller.start(request())
    tick(controller, outbox)
    adapter.answers.append(outcome)
    tick(controller, outbox)
    assert controller.snapshot(ROOT)["error"] == "consultation_" + outcome
    for _ in range(3):
        tick(controller, outbox)
    assert len(adapter.posts) == 1


def test_checkout_change_refuses_followup_instead_of_mixing_commits(environment):
    reopen, git, repo = environment
    controller, outbox, adapter = reopen()
    controller.start(request())
    tick(controller, outbox)
    original = controller.snapshot(ROOT)["head"]
    (repo / "extra.txt").write_text("another worker changed the baseline\n")
    git("add", ".")
    git("commit", "-m", "advance")
    adapter.answers.append(reading())
    tick(controller, outbox)
    tick(controller, outbox)
    assert controller.snapshot(ROOT)["state"] == "blocked"
    assert controller.snapshot(ROOT)["head"] == original and len(adapter.posts) == 1


def test_parent_and_child_enqueue_are_atomic(environment, monkeypatch):
    reopen, _, _ = environment
    controller, outbox, _ = reopen()
    controller.start(request())
    original = outbox.submit

    def partial(value):
        original(value)
        raise OSError("local failure after inserting outbox row")

    monkeypatch.setattr(outbox, "submit", partial)
    with pytest.raises(OSError):
        controller.advance(ROOT)
    assert controller.snapshot(ROOT)["turns"] == []
    assert outbox.db.execute("SELECT count(*) FROM prompts").fetchone()[0] == 0
    monkeypatch.setattr(outbox, "submit", original)
    controller.advance(ROOT)
    assert len(controller.snapshot(ROOT)["turns"]) == 1


def test_duplicate_start_and_foreign_parent_refuse(environment):
    reopen, _, _ = environment
    controller, _, _ = reopen()
    controller.start(request())
    controller.start(request())
    with pytest.raises(ConsoleError, match="active"):
        controller.start(request("c" * 32))
    changed = request()
    changed["prompt"] = "Not the same job"
    with pytest.raises(ConsoleError, match="different"):
        controller.start(changed)


@pytest.mark.parametrize(
    "action",
    [
        {"version": 1, "action": "write", "files": {"x.py": "print(1)"}},
        {"version": 1, "action": "test", "tests": ["tests/test_fast_agent.py"]},
        {"version": 1, "action": "shell", "command": "whoami"},
        {"version": 1, "action": "resume"},
        {"version": True, "action": "read", "excerpts": [excerpt(19, 25)]},
        {"version": 1, "action": [], "excerpts": [excerpt(19, 25)]},
        {**reading(), "workspace": "local-bridge-builder-a"},
        {**reading(), "excerpts": [excerpt(19, 25, "other.py")]},
        {**reading(), "excerpts": [excerpt()]},
        {**reading(), "excerpts": [excerpt(1, 5, ".git/config")]},
        {**reading(), "excerpts": [excerpt(1, 5, "../private.py")]},
        {**finding(), "evidence": [excerpt(19, 25)]},
        {**finding(), "summary": ""},
        {**finding(), "summary": "x" * 12001},
    ],
)
def test_untrusted_model_actions_are_not_authority(action):
    with pytest.raises(ConsoleError):
        native.parse_action(encoded(action), [excerpt()], 1)


@pytest.mark.parametrize(
    "raw",
    [
        '```json\n{"version":1}\n```',
        '{"version":1,"version":1}',
        '{"version":1,"action":"read","excerpts":NaN}',
        "[" * 2000,
        encoded(finding()) + encoded(finding()),
    ],
)
def test_ambiguous_serializations_are_rejected(raw):
    with pytest.raises(ConsoleError):
        native.parse_action(raw, [excerpt()], 1)


def test_final_evidence_checks_range_union_without_gaps():
    assert native.covered(excerpt(1, 25), [excerpt(), excerpt(19, 25)])
    assert not native.covered(excerpt(1, 25), [excerpt(), excerpt(20, 25)])
    assert (
        native.parse_action(encoded(finding(10, 25)), [excerpt(), excerpt(19, 25)], 2)["action"]
        == "finish"
    )


def test_no_api_or_model_state_control_is_exposed_in_protocol():
    prompt = native.prompt_for("Look at the source", [excerpt()], 3)
    assert "final round" in prompt and "read" in prompt and "finish" in prompt
    assert len(prompt.encode()) < 8000


def test_literal_model_html_is_text_not_an_execution_path():
    value = finding()
    value["summary"] = '<img src=x onerror="alert(1)">'
    result = native.parse_action(encoded(value), [excerpt()], 1)
    assert result["summary"] == value["summary"]


def test_missing_original_outbox_refuses_instead_of_recreating_it(environment):
    reopen, _, _ = environment
    controller, outbox, adapter = reopen()
    controller.start(request())
    controller.advance(ROOT)
    outbox.db.execute("DELETE FROM prompts")  # Disposable corrupt-state fixture only.
    controller.advance(ROOT)
    assert controller.snapshot(ROOT)["error"] == "original_outbox_receipt_missing"
    assert adapter.posts == []


def test_inspection_title_provenance_and_exact_original_lookup(monkeypatch):
    adapter = native.InspectionAdapter(Path("/unused"), None, "example-owner/local-bridge")
    seen = []
    command = {"op": "consult", "run": "native-inspect-" + ROOT}

    def api(endpoint, *, data=None, projection=None):
        seen.append((endpoint, data))
        if data is not None:
            return {"number": 42}
        return {
            "total_count": 1,
            "items": [
                {
                    "number": 42,
                    "title": "LBFAST native inspection " + ROOT,
                    "body": encoded(command),
                }
            ],
        }

    monkeypatch.setattr(adapter, "_api", api)
    assert adapter.create(ROOT, command) == 42
    assert seen[0][1]["title"] == "LBFAST native inspection " + ROOT
    assert adapter.find(ROOT, command) == 42
    assert adapter.find(ROOT, {"op": "write"}) is None


def test_dashboard_facade_reports_finding_and_all_turns(environment):
    reopen, _, _ = environment
    _, outbox, adapter = reopen()
    facade = native.InspectionConsole(outbox.db, adapter)
    assert facade.submit(request())["duplicate"] is False
    assert facade.submit(request())["duplicate"] is True
    facade.tick()
    adapter.answers.append(finding())
    outbox.db.execute("UPDATE prompts SET checked=0")
    facade.tick()
    snapshot = facade.snapshot()
    item = snapshot["requests"][0]
    assert item["state"] == "completed"
    assert item["mode"] == "inspect" and len(item["turns"]) == 1
    assert item["result"]["accounted_usd"] == "0.02"
    assert "source-backed" in item["result"]["text"]
    assert snapshot["native_execution"] is False and snapshot["manual_gpt"] is True
    for _ in range(3):
        facade.tick()
    assert len(adapter.posts) == 1
