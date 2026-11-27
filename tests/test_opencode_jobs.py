"""Host management admission, with every Docker effect replaced by a fixture."""

import copy
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import lbfast_opencode as oc
from scripts import lbfast_opencode_deepseek as ds
from scripts import lbfast_opencode_jobs as jobs
from scripts import lbfast_runtime as runtime
from scripts import opencode_job_runner as runner
from scripts.lbfast_base import AgentError


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    repo = tmp_path / "control"
    (repo / "scripts").mkdir(parents=True)
    (repo / "scripts/opencode_job_runner.py").write_bytes(
        (Path(__file__).parents[1] / "scripts/opencode_job_runner.py").read_bytes()
    )
    root = tmp_path / "pilot"
    root.mkdir(mode=0o700)
    image = "sha256:" + "a" * 64
    oc.create_file(root / "image-id", image.encode())
    value = {
        "version": 1,
        "id": "pilot",
        "prompt": "Fix the chosen bug and run tests.",
        "edit_paths": ["scripts/example.py", "tests/test_example.py"],
        "tests": ["tests/test_example.py"],
        "session": None,
        "steps": 24,
        "wall_seconds": 1800,
        "stall_seconds": 300,
    }
    monkeypatch.setattr(oc, "CONTROL", repo)
    monkeypatch.setattr(oc, "ROOT", root)
    monkeypatch.setattr(jobs, "specification", lambda _repo: copy.deepcopy(value))
    monkeypatch.setattr(oc, "container_state", lambda: {"state": "running", "image": image})
    monkeypatch.setattr(oc, "inspect_policy", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        ds, "server_defaults", lambda: {"sessions_idle": True, "model": runner.MODEL}
    )
    calls = []
    monkeypatch.setattr(oc, "docker", lambda *args, **kwargs: calls.append(args) or "")
    target = SimpleNamespace(
        repo=repo,
        workspace_name="local-bridge",
        require_clean=lambda: None,
        require_branch=lambda: None,
    )
    return target, value, root / "home/.local/state/opencode-bridge-jobs", calls


def test_duplicate_start_never_repeats_dispatch(fixture):
    target, value, root, calls = fixture
    assert jobs.operate(target, "opencode-job-start")["state"] == "submitted"
    assert jobs.operate(target, "opencode-job-start")["replayed"] is True
    assert len(calls) == 1 and calls[0][:2] == ("exec", "--detach")
    runner.atomic(root / value["id"] / "status.json", {"id": value["id"], "state": "finished"})
    assert jobs.operate(target, "opencode-job-start")["state"] == "finished"
    assert len(calls) == 1


def test_unknown_dispatch_stays_with_original_job(fixture, monkeypatch):
    target, _value, _root, calls = fixture

    def dispatch(*args, **kwargs):
        calls.append(args)
        raise TimeoutError("may have started")

    monkeypatch.setattr(oc, "docker", dispatch)
    assert jobs.operate(target, "opencode-job-start")["state"] == "submission_unknown"
    assert jobs.operate(target, "opencode-job-start")["replayed"] is True
    assert len(calls) == 1


def test_conflicting_input_and_other_job_cannot_replace_active(fixture):
    target, value, _root, calls = fixture
    jobs.operate(target, "opencode-job-start")
    original = value["prompt"]
    value["prompt"] = "Different instruction"
    with pytest.raises(AgentError, match="different input"):
        jobs.operate(target, "opencode-job-start")
    value["prompt"] = original
    value["id"] = "another"
    with pytest.raises(AgentError, match="active or unresolved"):
        jobs.operate(target, "opencode-job-start")
    assert len(calls) == 1


def test_stop_marks_original_without_another_container_command(fixture):
    target, value, root, calls = fixture
    jobs.operate(target, "opencode-job-start")
    assert jobs.operate(target, "opencode-job-stop")["stop_requested"] is True
    assert (root / value["id"] / "stop").read_text() == "operator-stop\n"
    assert jobs.operate(target, "opencode-job-stop")["stop_requested"] is True
    assert len(calls) == 1


def test_status_has_no_execution_or_directory_creation(fixture):
    target, _value, root, calls = fixture
    assert jobs.operate(target, "opencode-job-status")["state"] == "not_submitted"
    assert not root.exists() and calls == []


@pytest.mark.parametrize("name", ["opencode-job-start", "opencode-job-stop"])
def test_runtime_requires_live_claim_before_job_mutation(monkeypatch, name):
    spec = SimpleNamespace(name="local-bridge", recipes={name}, github_repo="owner/repo")
    target = SimpleNamespace(head=lambda: "a" * 40)
    called = []

    def claim(*args):
        called.append(args)
        raise AgentError("live claim required")

    control = SimpleNamespace(
        target_agent=lambda _request: (spec, target),
        recovery_blocker=lambda _workspace: None,
        require_write_claim=claim,
    )
    monkeypatch.setattr(runtime, "run_recipe", lambda *_args: pytest.fail("unauthorized effect"))
    with pytest.raises(AgentError, match="live claim"):
        runtime.Agent.execute(control, {"version": 3, "op": "recipe", "recipe": name}, 1)
    assert called == [("local-bridge", None, "a" * 40)]
