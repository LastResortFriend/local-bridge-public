import subprocess
import sys
from pathlib import Path

import pytest

import scripts.lbfast_write as write_module
from scripts.lbfast_base import AgentError
from scripts.lbfast_runtime import Agent
from tests.fast_remote_support import configure_remote


def run_git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def init_repo(tmp_path: Path) -> Path:
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    repo = tmp_path / "repo"
    subprocess.run(["git", "clone", str(remote), str(repo)], check=True, capture_output=True)
    run_git(repo, "switch", "-c", "test")
    run_git(repo, "config", "user.name", "Test")
    run_git(repo, "config", "user.email", "test@example.invalid")
    (repo / "a.txt").write_text("one\n")
    run_git(repo, "add", "a.txt")
    run_git(repo, "commit", "-m", "base")
    run_git(repo, "push", "-u", "origin", "test")
    configure_remote(repo, remote, "owner/repo", "test")
    return repo


def test_exact_edit_write_commits_and_pushes(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    agent = Agent(repo, "owner/repo", "test", 5)
    before = agent.head()
    result = agent.write(
        {
            "base": before,
            "files": {},
            "edits": {"a.txt": [{"old": "one", "new": "two"}]},
            "delete": [],
            "verify": "none",
            "message": "edit a",
        },
        71,
    )
    assert (repo / "a.txt").read_text() == "two\n"
    assert result["parent"] == before
    assert result["changed_paths"] == ["a.txt"]
    assert result["head"] == agent.remote_head()
    assert "LBFAST-Issue: 71" in run_git(repo, "log", "-1", "--format=%B")


def test_ambiguous_exact_edit_rolls_back(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    (repo / "a.txt").write_text("one one\n")
    run_git(repo, "add", "a.txt")
    run_git(repo, "commit", "-m", "ambiguous base")
    run_git(repo, "push")
    agent = Agent(repo, "owner/repo", "test", 5)
    before = agent.head()
    with pytest.raises(AgentError, match="match exactly once"):
        agent.write(
            {
                "base": before,
                "edits": {"a.txt": [{"old": "one", "new": "two"}]},
                "verify": "none",
            },
            72,
        )
    assert agent.head() == before
    assert agent.remote_head() == before
    assert (repo / "a.txt").read_text() == "one one\n"
    assert not agent.active_marker.exists()


def test_bounded_format_write_formats_and_pushes(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    (repo / "a.py").write_text("def f( x:int)->int:\n return x\n")
    run_git(repo, "add", "a.py")
    run_git(repo, "commit", "-m", "unformatted python")
    run_git(repo, "push")
    agent = Agent(repo, "owner/repo", "test", 5)
    agent.test_python = Path(sys.executable)
    before = agent.head()
    result = agent.write(
        {
            "base": before,
            "format": ["a.py"],
            "verify": "none",
            "message": "format a",
        },
        73,
    )
    assert (repo / "a.py").read_text() == "def f(x: int) -> int:\n    return x\n"
    assert result["changed_paths"] == ["a.py"]
    assert result["head"] == agent.remote_head()


def test_exact_edit_can_format_same_python_file(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    (repo / "a.py").write_text("def f(x:int)->int:\n return x\n")
    run_git(repo, "add", "a.py")
    run_git(repo, "commit", "-m", "python base")
    run_git(repo, "push")
    agent = Agent(repo, "owner/repo", "test", 5)
    agent.test_python = Path(sys.executable)
    before = agent.head()
    result = agent.write(
        {
            "base": before,
            "edits": {"a.py": [{"old": "return x", "new": "return x + 1"}]},
            "format": ["a.py"],
            "verify": "none",
            "message": "edit and format a",
        },
        79,
    )
    assert (repo / "a.py").read_text() == "def f(x: int) -> int:\n    return x + 1\n"
    assert result["head"] == agent.remote_head()


def test_format_write_rejects_non_python_target_and_rolls_back(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    agent = Agent(repo, "owner/repo", "test", 5)
    agent.test_python = Path(sys.executable)
    before = agent.head()
    with pytest.raises(AgentError, match="existing Python file"):
        agent.write(
            {"base": before, "format": ["a.txt"], "verify": "none"},
            74,
        )
    assert agent.head() == before
    assert agent.remote_head() == before
    assert (repo / "a.txt").read_text() == "one\n"
    assert not agent.active_marker.exists()


def test_format_write_rejects_delete_overlap(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    agent = Agent(repo, "owner/repo", "test", 5)
    before = agent.head()
    with pytest.raises(AgentError, match="cannot also be formatted"):
        agent.write(
            {
                "base": before,
                "delete": ["a.txt"],
                "format": ["a.txt"],
                "verify": "none",
            },
            75,
        )
    assert agent.head() == before
    assert (repo / "a.txt").read_text() == "one\n"
    assert not agent.active_marker.exists()


def test_format_write_shares_changed_path_bound(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    agent = Agent(repo, "owner/repo", "test", 5)
    before = agent.head()
    with pytest.raises(AgentError, match="too many file changes"):
        agent.write(
            {
                "base": before,
                "format": [f"f{i}.py" for i in range(51)],
                "verify": "none",
            },
            76,
        )
    assert agent.head() == before
    assert not agent.active_marker.exists()


def test_write_rejects_too_many_exact_edits_and_rolls_back(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    agent = Agent(repo, "owner/repo", "test", 5)
    before = agent.head()
    with pytest.raises(AgentError, match="too many edits"):
        agent.write(
            {
                "base": before,
                "edits": {"a.txt": [{"old": "one", "new": "two"}] * 101},
                "verify": "none",
            },
            77,
        )
    assert agent.head() == before
    assert agent.remote_head() == before
    assert (repo / "a.txt").read_text() == "one\n"
    assert not agent.active_marker.exists()


def test_write_combines_file_and_edit_payload_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_repo(tmp_path)
    agent = Agent(repo, "owner/repo", "test", 5)
    before = agent.head()
    monkeypatch.setattr(write_module, "MAX_BYTES", 10)
    with pytest.raises(AgentError, match="payload too large"):
        agent.write(
            {
                "base": before,
                "files": {"b.txt": "123456"},
                "edits": {"a.txt": [{"old": "one", "new": "three"}]},
                "verify": "none",
            },
            78,
        )
    assert agent.head() == before
    assert agent.remote_head() == before
    assert (repo / "a.txt").read_text() == "one\n"
    assert not (repo / "b.txt").exists()
    assert not agent.active_marker.exists()


def test_modular_runtime_paths_request_reload(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    agent = Agent(repo, "owner/repo", "test", 5)
    assert agent.recovered_reload({"changed_paths": ["scripts/lbfast_write.py"]})
    assert agent.recovered_reload({"changed_paths": ["scripts/lbfast_recovery.py"]})
    assert not agent.recovered_reload({"changed_paths": ["README.md"]})
