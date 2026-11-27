"""Prompt outbox tests: no paid API, live workspace or provider calls."""

import copy
import json
import math
import os
import sqlite3

import pytest

from scripts import lbfast_prompt_console as prompts

HEAD = "a" * 40


def submission(key="b" * 32):
    return {
        "id": key,
        "workspace": "local-bridge",
        "profile": "flash",
        "prompt": "Inspect this implementation.",
        "excerpts": [{"path": "README.md", "start_line": 1, "end_line": 18}],
    }


class FakeAdapter:
    def __init__(self):
        self.posts = []
        self.found = None
        self.reply = None
        self.fail_post = False
        self.fail_preflight = False

    def validate_prompt(self, value):
        if "credential" in value:
            raise prompts.ConsoleError("Remove recognized credentials")

    def describe(self):
        return {"available": True, "profiles": ["flash", "pro"], "workspaces": ["local-bridge"]}

    def prepare(self, value):
        if self.fail_preflight:
            raise ValueError("private upstream detail")
        return {
            "version": 3,
            "op": "consult",
            "workspace": value["workspace"],
            "worker": "operator.dashboard",
            "run": "dashboard-" + value["id"],
            "head": HEAD,
            "profile": value["profile"],
            "objective": value["prompt"],
            "excerpts": value["excerpts"],
        }

    def create(self, key, command):
        self.posts.append((key, command))
        if self.fail_post:
            raise OSError("unknown effect with private error")
        return 321

    def find(self, key, command):
        return self.found

    def result(self, number, command):
        return copy.deepcopy(self.reply)


def console(path=":memory:"):
    adapter = FakeAdapter()
    value = prompts.PromptConsole(
        sqlite3.connect(path, isolation_level=None, check_same_thread=False), adapter
    )
    return value, adapter


def tick(value):
    value.db.execute("UPDATE prompts SET checked=0")
    value.tick()


def test_duplicate_browser_submit_reuses_identity_without_second_post():
    value, adapter = console()
    assert value.submit(submission())["duplicate"] is False
    assert value.submit(submission())["duplicate"] is True
    assert adapter.posts == []
    tick(value)
    tick(value)
    assert len(adapter.posts) == 1
    assert value.snapshot()["requests"][0]["issue"] == 321
    changed = submission()
    changed["prompt"] = "Different work"
    with pytest.raises(prompts.ConsoleError, match="different"):
        value.submit(changed)


def test_ambiguous_post_is_never_repeated_and_reconciles_original():
    value, adapter = console()
    adapter.fail_post = True
    value.submit(submission())
    tick(value)
    for _ in range(3):
        tick(value)
    assert len(adapter.posts) == 1
    assert value.snapshot()["requests"][0]["state"] == "submission_unknown"
    adapter.found = 321
    tick(value)
    assert value.snapshot()["requests"][0]["state"] == "submitted"
    adapter.reply = {"state": "completed", "text": "A useful answer"}
    tick(value)
    assert value.snapshot()["requests"][0]["result"]["text"] == "A useful answer"
    assert len(adapter.posts) == 1


def test_restart_after_sending_retains_unknown_not_a_new_post(tmp_path):
    path = tmp_path / "state.sqlite3"
    value, adapter = console(path)
    item = submission()
    value.submit(item)
    value._set(item["id"], state="sending", command=prompts.encoded(adapter.prepare(item)))
    value.db.close()
    reopened, second = console(path)
    assert reopened.snapshot()["requests"][0]["state"] == "submission_unknown"
    tick(reopened)
    assert second.posts == [] and reopened.submit(item)["duplicate"] is True


def test_restart_after_queue_before_effect_can_submit_once(tmp_path):
    path = tmp_path / "state.sqlite3"
    value, _ = console(path)
    value.submit(submission())
    value.db.close()
    reopened, second = console(path)
    tick(reopened)
    assert len(second.posts) == 1


def test_preflight_failure_is_safe_and_never_posts():
    value, adapter = console()
    adapter.fail_preflight = True
    value.submit(submission())
    tick(value)
    row = value.snapshot()["requests"][0]
    assert (
        row["state"] == "refused"
        and "private upstream" not in prompts.encoded(row)
        and adapter.posts == []
    )


def test_provider_unknown_is_terminal_not_submission_reconciliation():
    value, adapter = console()
    value.submit(submission())
    tick(value)
    adapter.reply = {"state": "unknown", "text": "", "accounted_usd": "0.1"}
    tick(value)
    for _ in range(3):
        tick(value)
    assert value.snapshot()["requests"][0]["state"] == "unknown" and len(adapter.posts) == 1


def test_reads_never_submit_or_query_external_services():
    value, adapter = console()
    value.submit(submission())
    for _ in range(10):
        state = value.snapshot()
        assert state["manual_gpt"] and state["native_execution"] is False
    assert adapter.posts == []


@pytest.mark.parametrize(
    "field,invalid",
    [
        ("id", "bad"),
        ("workspace", "example-owner/Sample App"),
        ("profile", "gpt"),
        ("prompt", ""),
        ("prompt", "x" * 8001),
        ("prompt", "\ud800"),
        ("excerpts", []),
    ],
)
def test_bad_input_refuses_before_outbox(field, invalid):
    item = submission()
    item[field] = invalid
    value, adapter = console()
    with pytest.raises(prompts.ConsoleError):
        value.submit(item)
    assert not value.snapshot()["requests"] and adapter.posts == []


@pytest.mark.parametrize(
    "path",
    [
        "../secret.py",
        "/etc/passwd",
        ".git/config",
        "src/.env",
        "src//a.py",
        "src/./a.py",
        "-x",
        "a.py;whoami",
    ],
)
def test_invalid_paths_refused(path):
    item = submission()
    item["excerpts"][0]["path"] = path
    with pytest.raises(prompts.ConsoleError):
        prompts.validate_submission(item)


@pytest.mark.parametrize("raw", ['{"id":1,"id":2}', '{"x":NaN}', "[" * 1500, '{"x":Infinity}'])
def test_strict_json_rejects_ambiguous_input(raw):
    with pytest.raises(prompts.ConsoleError):
        prompts.strict_json(raw)


def _json_values(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from _json_values(item)
    elif isinstance(value, list):
        for item in value:
            yield from _json_values(item)
    else:
        yield value


@pytest.mark.parametrize(
    "raw",
    ["1e999", "-1e999", '{"x":1e999}', '{"x":[-1e999, 2.5]}', '{"nested": {"value": -1e999}}'],
)
def test_strict_json_rejects_nonfinite_exponent_overflow(raw):
    # stdlib json decodes these exponent-overflow numbers to inf/-inf floats.
    assert any(
        isinstance(value, float) and not math.isfinite(value)
        for value in _json_values(json.loads(raw))
    )
    with pytest.raises(prompts.ConsoleError):
        prompts.strict_json(raw)


def test_strict_json_preserves_finite_numbers():
    assert prompts.strict_json("1.5") == 1.5
    assert prompts.strict_json("-2.25e2") == -225.0
    assert prompts.strict_json('{"x":1e-999,"y":[0,-3]}') == {"x": 0.0, "y": [0, -3]}
    assert prompts.strict_json('{"id":1,"id2":2}') == {"id": 1, "id2": 2}


def test_extra_fields_cannot_make_a_write():
    item = submission()
    item["op"] = "write"
    with pytest.raises(prompts.ConsoleError):
        prompts.validate_submission(item)


def test_queue_limit_and_secret_refusal():
    value, _ = console()
    for i in range(prompts.MAX_PENDING):
        value.submit(submission(f"{i:032x}"))
    with pytest.raises(prompts.ConsoleError, match="queue"):
        value.submit(submission("f" * 32))
    other, _ = console()
    item = submission()
    item["prompt"] = "credential must not be persisted"
    with pytest.raises(prompts.ConsoleError):
        other.submit(item)
    assert other.snapshot()["requests"] == []


def test_private_store_lock_and_symlink_refusal(tmp_path):
    path = tmp_path / "private"
    db, lock = prompts.open_store(path)
    try:
        assert path.stat().st_mode & 0o777 == 0o700
        assert (path / "prompts.sqlite3").stat().st_mode & 0o777 == 0o600
        with pytest.raises(OSError):
            prompts.open_store(path)
    finally:
        db.close()
        os.close(lock)
    target = tmp_path / "elsewhere"
    target.mkdir()
    (tmp_path / "link").symlink_to(target, target_is_directory=True)
    with pytest.raises(prompts.ConsoleError):
        prompts.open_store(tmp_path / "link" / "private")


def result_body(command, **changes):
    result = {
        "issue": 321,
        "operation": "consult",
        "workspace": command["workspace"],
        "worker": command["worker"],
        "run": command["run"],
        "profile": command["profile"],
        "head": command["head"],
        "ok": True,
        "advisory": True,
        "outcome": "completed",
        "text": "Answer",
        "accounted_usd": "0.02",
        "usage_complete": True,
    }
    result.update(changes)
    return "LBFAST RESULT\n```json\n" + json.dumps(result) + "\n```\n"


def test_result_identity_and_reasoning_exclusion(monkeypatch):
    monkeypatch.setattr(
        prompts, "bounded_text", lambda v, limit=32768: v[:limit] if isinstance(v, str) else ""
    )
    command = FakeAdapter().prepare(submission())
    value = prompts.project_result(
        result_body(command, reasoning_content="PRIVATE REASONING"), 321, command
    )
    assert (
        value["state"] == "completed"
        and value["text"] == "Answer"
        and "REASONING" not in prompts.encoded(value)
    )
    assert prompts.project_result(result_body(command, head="c" * 40), 321, command) is None
    assert (
        prompts.project_result(result_body(command, consultation_pending=True), 321, command)
        is None
    )
    assert (
        prompts.project_result(result_body(command, text=""), 321, command)["state"] == "incomplete"
    )
    assert (
        prompts.project_result(result_body(command, outcome="unknown", ok=False), 321, command)[
            "state"
        ]
        == "unknown"
    )


def test_stop_during_preflight_does_not_post():
    value, adapter = console()
    original = adapter.prepare

    def prepare(item):
        value.stop.set()
        return original(item)

    adapter.prepare = prepare
    value.submit(submission())
    tick(value)
    assert adapter.posts == [] and value.snapshot()["requests"][0]["state"] == "queued"


def test_real_adapter_preflight_is_nonmutating_and_no_provider(tmp_path, monkeypatch):
    import subprocess
    from pathlib import Path

    from scripts import lbfast_advisor as advisor

    project = tmp_path / "Projects"
    repo = project / "local-bridge"
    repo.mkdir(parents=True)

    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=repo, capture_output=True, text=True, check=True
        ).stdout.strip()

    git("init", "-b", "workbench")
    git("config", "user.name", "Console test")
    git("config", "user.email", "console@example.invalid")
    (repo / "config").mkdir()
    (repo / "config/advisors.json").write_bytes(
        (Path(__file__).parents[1] / "tests/fixtures/advisors-enabled.json").read_bytes()
    )
    registry = {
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
    (repo / "config/workspaces.json").write_text(json.dumps(registry))
    (repo / "README.md").write_text("Read this test line.\n" * 20)
    git("add", ".")
    git("commit", "-m", "fixture")
    index = (repo / ".git/index").read_bytes()
    head = git("rev-parse", "HEAD")

    def forbidden(*_args, **_kwargs):
        pytest.fail("preflight must not read a key or call provider")

    monkeypatch.setattr(advisor, "load_api_key", forbidden)
    monkeypatch.setattr(advisor, "fixed_https_transport", forbidden)
    adapter = prompts.BridgePromptAdapter(repo, "example-owner/local-bridge")
    command = adapter.prepare(submission())
    assert (
        command["head"] == head
        and command["op"] == "consult"
        and command["worker"] == "operator.dashboard"
    )
    assert git("rev-parse", "HEAD") == head
    assert (repo / ".git/index").read_bytes() == index
    assert adapter.describe()["available"] is True
    with pytest.raises(prompts.ConsoleError, match="credentials"):
        adapter.validate_prompt("api_key=recognized-private-value")
