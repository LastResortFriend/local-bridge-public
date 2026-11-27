import subprocess
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "local_bridge_fast_agent.py"
spec = spec_from_file_location("local_bridge_fast_agent", SCRIPT)
assert spec is not None and spec.loader is not None
module = module_from_spec(spec)
spec.loader.exec_module(module)


def init_repo(tmp_path: Path, branch: str = "test") -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", branch], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=repo, check=True)
    return repo


def commit_file(repo: Path, name: str, content: str, message: str) -> str:
    (repo / name).write_text(content)
    subprocess.run(["git", "add", name], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", message], cwd=repo, check=True, capture_output=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def test_valid_path_accepts_repository_relative_paths() -> None:
    assert (
        module.valid_path("scripts/local_bridge_fast_agent.py")
        == "scripts/local_bridge_fast_agent.py"
    )
    assert module.valid_path("docs/FAST_MODE.md") == "docs/FAST_MODE.md"


@pytest.mark.parametrize(
    "value",
    ["", ".", "./", "/tmp/x", "../x", "a/../b", "-flag", "x y", ".git/config", ".venv/bin/python"],
)
def test_valid_path_rejects_unsafe_paths(value: str) -> None:
    with pytest.raises(module.AgentError):
        module.valid_path(value)


def test_protocol_constants_are_fast_mode() -> None:
    assert module.PREFIX == "LBFAST "
    assert module.MAX_FILES == 50
    assert module.MAX_BYTES == 2 * 1024 * 1024


def test_issue_trailer_is_stable() -> None:
    assert module.issue_trailer(27) == "LBFAST-Issue: 27"
    with pytest.raises(module.AgentError):
        module.issue_trailer(0)


def test_find_issue_commit_recovers_commit_metadata(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    commit_file(repo, "a.txt", "one\n", "base")
    (repo / "a.txt").write_text("two\n")
    subprocess.run(["git", "add", "a.txt"], cwd=repo, check=True)
    subprocess.run(
        ["git", "commit", "-m", "change", "-m", module.issue_trailer(41)],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    agent = module.Agent(repo, "owner/repo", "test", 5)
    recovered = agent.find_issue_commit(41)
    assert recovered is not None
    assert recovered["recovered"] is True
    assert recovered["changed_paths"] == ["a.txt"]
    assert recovered["head"] == agent.head()


def test_find_issue_commit_returns_none_without_marker(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    commit_file(repo, "a.txt", "one\n", "base")
    agent = module.Agent(repo, "owner/repo", "test", 5)
    assert agent.find_issue_commit(99) is None


def test_target_for_write_rejects_symlink_escape(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (repo / "escape").symlink_to(outside, target_is_directory=True)
    agent = module.Agent(repo, "owner/repo", "test", 5)
    with pytest.raises(module.AgentError):
        agent.target_for_write("escape/file.txt")


def test_recovered_reload_detects_daemon_change(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    agent = module.Agent(repo, "owner/repo", "test", 5)
    assert agent.recovered_reload({"changed_paths": ["scripts/local_bridge_fast_agent.py"]})
    assert not agent.recovered_reload({"changed_paths": ["README.md"]})


def test_process_completed_self_update_requests_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_repo(tmp_path)
    agent = module.Agent(repo, "owner/repo", "test", 5)
    monkeypatch.setattr(agent, "completed", lambda _number: True)
    monkeypatch.setattr(
        agent,
        "recover_write",
        lambda _number: {"changed_paths": ["scripts/local_bridge_fast_agent.py"]},
    )
    closed: list[int] = []
    monkeypatch.setattr(agent, "close", closed.append)
    reload_requested = agent.process({"number": 7, "body": '{"version":3,"op":"write","files":{}}'})
    assert reload_requested is True
    assert closed == [7]


def test_process_recovered_self_update_requests_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_repo(tmp_path)
    agent = module.Agent(repo, "owner/repo", "test", 5)
    monkeypatch.setattr(agent, "completed", lambda _number: False)
    monkeypatch.setattr(
        agent,
        "recover_write",
        lambda _number: {
            "operation": "write",
            "changed_paths": ["scripts/local_bridge_fast_agent.py"],
        },
    )
    comments: list[tuple[int, dict[str, object]]] = []
    closed: list[int] = []
    monkeypatch.setattr(agent, "comment", lambda n, r: comments.append((n, r)))
    monkeypatch.setattr(agent, "close", closed.append)
    reload_requested = agent.process({"number": 8, "body": '{"version":3,"op":"write","files":{}}'})
    assert reload_requested is True
    assert comments[0][1]["ok"] is True
    assert closed == [8]


def test_process_precondition_error_does_not_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_repo(tmp_path)
    agent = module.Agent(repo, "owner/repo", "test", 5)
    monkeypatch.setattr(agent, "completed", lambda _number: False)
    monkeypatch.setattr(agent, "recover_write", lambda _number: None)

    def fail_execute(_request: dict[str, object], _number: int) -> dict[str, object]:
        raise module.AgentError("precondition failed")

    monkeypatch.setattr(agent, "execute", fail_execute)
    rollback_called = False

    def rollback() -> None:
        nonlocal rollback_called
        rollback_called = True

    monkeypatch.setattr(agent, "rollback", rollback)
    monkeypatch.setattr(agent, "comment", lambda _n, _r: None)
    monkeypatch.setattr(agent, "close", lambda _n: None)
    agent.process({"number": 9, "body": '{"version":3,"op":"write","files":{}}'})
    assert rollback_called is False
