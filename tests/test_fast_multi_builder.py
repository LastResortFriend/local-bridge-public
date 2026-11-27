"""Real-Git acceptance for two feature builders and one serial integrator."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass, field
from itertools import count
from pathlib import Path

import pytest

from scripts.lbfast_base import AgentError
from scripts.lbfast_runtime import Agent
from tests.fast_remote_support import configure_remote

CONTROL = "local-bridge"
BUILDERS = ("builder-alpha", "builder-beta")
BRANCHES = {
    CONTROL: "workbench",
    "builder-alpha": "builders/alpha",
    "builder-beta": "builders/beta",
}
GITHUB_REPO = "owner/local-bridge"
RUNTIME = "scripts/lbfast_runtime.py"

PROJECT_TEST = """import ast
import json
from pathlib import Path


def test_declared_features_match_complete_project():
    project = json.loads(Path("project.json").read_text())
    features = project["features"]
    assert project["workers"] == len(features) + 1
    assert sorted(path.stem for path in Path("features").glob("*.txt")) == features
    assert all(Path("features", name + ".txt").read_text() == "ready\\n" for name in features)
    declaration = ast.parse(Path("scripts/lbfast_runtime.py").read_text()).body[0]
    assert list(ast.literal_eval(declaration.value)) == features
"""


def run_git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def project_text(*features: str) -> str:
    return json.dumps({"features": list(features), "workers": len(features) + 1}) + "\n"


def runtime_text(*features: str) -> str:
    return f"FEATURES = {features!r}\n"


@dataclass
class BuilderTrial:
    remote: Path
    repos: dict[str, Path]
    agent: Agent
    base: str
    numbers: count = field(default_factory=lambda: count(1000))

    def command(self, op: str, workspace: str = CONTROL, **payload: object) -> dict:
        return self.agent.execute(
            {"version": 3, "op": op, "workspace": workspace, **payload}, next(self.numbers)
        )

    def claim(self, workspace: str) -> dict:
        return self.command(
            "claim", workspace, worker=workspace, objective="Bounded two-builder trial"
        )["lease"]

    def write_request(self, workspace: str, claim: dict, base: str, **payload: object) -> dict:
        return {
            "version": 3,
            "op": "write",
            "workspace": workspace,
            "claim": claim["claim"],
            "base": base,
            "verify": "tests",
            "tests": ["tests/test_project.py"],
            **payload,
        }

    def candidate(self, workspace: str, claim: dict, issue: int) -> dict:
        feature = workspace.removeprefix("builder-")
        result = self.agent.execute(
            self.write_request(
                workspace,
                claim,
                self.base,
                files={
                    "project.json": project_text(feature),
                    RUNTIME: runtime_text(feature),
                    f"features/{feature}.txt": "ready\n",
                },
                message=f"Candidate {feature}",
            ),
            issue,
        )
        assert result["parent"] == self.base
        assert result["verification"]["ok"] is True
        assert result["verification"]["steps"][-1]["returncode"] == 0
        assert result["reload"] is False
        assert result["workspace"] == workspace
        assert result["github_repo"] == GITHUB_REPO
        assert result["head"] == run_git(self.repos[workspace], "rev-parse", "HEAD")
        return result

    def remote_heads(self) -> dict[str, str]:
        return {
            ref.removeprefix("refs/heads/"): sha
            for sha, ref in (
                line.split() for line in run_git(self.remote, "show-ref", "--heads").splitlines()
            )
        }

    def assert_clean(self) -> None:
        for workspace, repo in self.repos.items():
            assert run_git(repo, "status", "--porcelain") == "", workspace
            assert run_git(repo, "branch", "--show-current") == BRANCHES[workspace]
            assert not (repo / ".git/lbfast-active-write.json").exists()


@pytest.fixture
def trial(tmp_path: Path) -> BuilderTrial:
    root = tmp_path / "Projects"
    root.mkdir()
    remote = tmp_path / "same-project.git"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    repos = {name: root / name for name in BRANCHES}
    control = repos[CONTROL]
    subprocess.run(["git", "clone", str(remote), str(control)], check=True, capture_output=True)
    run_git(control, "switch", "-c", BRANCHES[CONTROL])
    run_git(control, "config", "user.name", "Trial Operator")
    run_git(control, "config", "user.email", "trial@example.invalid")
    (control / "config").mkdir()
    (control / "scripts").mkdir()
    (control / "tests").mkdir()
    (control / ".gitignore").write_text(".venv\n__pycache__/\n.pytest_cache/\n")
    (control / "project.json").write_text(project_text())
    (control / RUNTIME).write_text(runtime_text())
    (control / "tests/test_project.py").write_text(PROJECT_TEST)
    (control / "config/workspaces.json").write_text(
        json.dumps(
            {
                "version": 1,
                "workspaces": {
                    name: {
                        "path": str(repo),
                        "github_repo": GITHUB_REPO,
                        "branch": BRANCHES[name],
                    }
                    for name, repo in repos.items()
                },
            }
        )
    )
    run_git(control, "add", ".")
    run_git(control, "commit", "-m", "Shared integration base")
    run_git(control, "push", "-u", "origin", BRANCHES[CONTROL])
    run_git(control, "push", "origin", "HEAD:refs/heads/main")
    base = run_git(control, "rev-parse", "HEAD")
    for name in BUILDERS:
        subprocess.run(
            [
                "git",
                "clone",
                "--no-local",
                "--branch",
                BRANCHES[CONTROL],
                str(remote),
                str(repos[name]),
            ],
            check=True,
            capture_output=True,
        )
        run_git(repos[name], "switch", "-c", BRANCHES[name])
        run_git(repos[name], "push", "-u", "origin", BRANCHES[name])
    for name, repo in repos.items():
        configure_remote(repo, remote, GITHUB_REPO, BRANCHES[name])
    for repo in repos.values():
        # Share installed test dependencies, but execute each project's tests in its own clone.
        (repo / ".venv").symlink_to(sys.prefix, target_is_directory=True)
    agent = Agent(control, GITHUB_REPO, BRANCHES[CONTROL], 5)
    registry = agent.workspace_registry()
    assert set(registry) == set(repos)
    assert len({spec.repo / ".git" for spec in registry.values()}) == 3
    assert all((spec.repo / ".git").is_dir() for spec in registry.values())
    return BuilderTrial(remote, repos, agent, base)


def test_independent_live_claims_cannot_cross_workspace_or_checkout(trial: BuilderTrial) -> None:
    claims = {name: trial.claim(name) for name in BRANCHES}
    assert len({claim["claim"] for claim in claims.values()}) == 3
    original_heads = trial.remote_heads()
    for name in BRANCHES:
        live = trial.command("coordination", name)["lease"]
        assert live["claim"] == claims[name]["claim"]
        assert live["state"] == "active"
        with pytest.raises(AgentError, match="already leased"):
            trial.command("claim", name, worker="overlapping.run", objective="Cannot adopt")
    for target, borrowed in [(CONTROL, BUILDERS[0]), (BUILDERS[0], BUILDERS[1])]:
        with pytest.raises(AgentError, match="active workspace lease"):
            trial.agent.execute(
                trial.write_request(
                    target, claims[borrowed], trial.base, files={"forbidden.txt": "no\n"}
                ),
                next(trial.numbers),
            )
    with pytest.raises(AgentError, match="path"):
        trial.agent.execute(
            trial.write_request(
                BUILDERS[0],
                claims[BUILDERS[0]],
                trial.base,
                files={"../builder-beta/project.json": project_text("stolen")},
            ),
            next(trial.numbers),
        )
    assert trial.remote_heads() == original_heads
    assert all(not (repo / "forbidden.txt").exists() for repo in trial.repos.values())
    trial.assert_clean()


def test_two_candidates_conflict_and_deliberate_verified_integration(trial: BuilderTrial) -> None:
    claims = {name: trial.claim(name) for name in BRANCHES}
    candidates = {
        name: trial.candidate(name, claims[name], issue)
        for name, issue in zip(BUILDERS, (1101, 1102), strict=True)
    }
    for name in BUILDERS:
        released = trial.command("release", name, claim=claims[name]["claim"])
        assert released["lease"]["state"] == "released"
    feature_heads = {BRANCHES[name]: candidates[name]["head"] for name in BUILDERS}
    assert trial.remote_heads() == {
        **feature_heads,
        BRANCHES[CONTROL]: trial.base,
        "main": trial.base,
    }
    control = trial.repos[CONTROL]
    assert run_git(control, "rev-parse", "HEAD") == trial.base

    first = trial.agent.execute(
        trial.write_request(
            CONTROL,
            claims[CONTROL],
            trial.base,
            edits={
                "project.json": [{"old": project_text(), "new": project_text("alpha")}],
                RUNTIME: [{"old": runtime_text(), "new": runtime_text("alpha")}],
            },
            files={"features/alpha.txt": "ready\n"},
            message=f"Accept candidate {candidates[BUILDERS[0]]['head']}",
        ),
        1201,
    )
    assert first["reload"] is True
    assert first["verification"]["ok"] is True
    assert first["parent"] == trial.base
    message = run_git(control, "show", "-s", "--format=%B", first["head"])
    assert "LBFAST-Issue: 1201" in message.splitlines()
    assert "LBFAST-Issue: 1101" not in message.splitlines()

    second = trial.write_request(
        CONTROL,
        claims[CONTROL],
        trial.base,
        edits={
            "project.json": [{"old": project_text(), "new": project_text("beta")}],
            RUNTIME: [{"old": runtime_text(), "new": runtime_text("beta")}],
        },
        files={"features/beta.txt": "ready\n"},
    )
    with pytest.raises(AgentError, match="base mismatch"):
        trial.agent.execute(second, 1202)
    second["base"] = first["head"]
    with pytest.raises(AgentError, match="invalid edits"):
        trial.agent.execute(second, 1203)
    assert run_git(control, "rev-parse", "HEAD") == first["head"]
    assert (control / "project.json").read_text() == project_text("alpha")
    assert not (control / "features/beta.txt").exists()
    assert trial.remote_heads() == {
        **feature_heads,
        BRANCHES[CONTROL]: first["head"],
        "main": trial.base,
    }
    trial.assert_clean()

    # The integrator explicitly reconciles both meanings, rather than reusing the stale patch.
    accepted = trial.agent.execute(
        trial.write_request(
            CONTROL,
            claims[CONTROL],
            first["head"],
            edits={
                "project.json": [
                    {"old": project_text("alpha"), "new": project_text("alpha", "beta")}
                ],
                RUNTIME: [{"old": runtime_text("alpha"), "new": runtime_text("alpha", "beta")}],
            },
            files={"features/beta.txt": "ready\n"},
            message=f"Adapt candidate {candidates[BUILDERS[1]]['head']} after alpha",
        ),
        1204,
    )
    assert accepted["parent"] == first["head"]
    assert accepted["verification"]["ok"] is True
    assert accepted["verification"]["steps"][-1]["returncode"] == 0
    assert accepted["reload"] is True
    assert (control / "project.json").read_text() == project_text("alpha", "beta")
    assert run_git(control, "rev-list", "--count", f"{trial.base}..HEAD") == "2"
    assert run_git(control, "show", "-s", "--format=%P") == first["head"]
    final_message = run_git(control, "show", "-s", "--format=%B")
    assert "LBFAST-Issue: 1204" in final_message.splitlines()
    assert "LBFAST-Issue: 1102" not in final_message.splitlines()
    verification = trial.command("test", verify="tests", tests=["tests/test_project.py"])
    assert verification["head"] == accepted["head"]
    assert verification["verification"]["ok"] is True
    assert verification["repository_after"]["clean"] is True
    trial.command("release", claim=claims[CONTROL]["claim"])

    # Mirroring is the integrator/operator's separate, non-forced publication step.
    run_git(control, "push", "fixture", "HEAD:refs/heads/main")
    assert trial.remote_heads() == {
        **feature_heads,
        BRANCHES[CONTROL]: accepted["head"],
        "main": accepted["head"],
    }
    for name, feature in zip(BUILDERS, ("alpha", "beta"), strict=True):
        assert (trial.repos[name] / "project.json").read_text() == project_text(feature)
        assert trial.command("coordination", name)["lease"]["state"] == "released"
    trial.assert_clean()


@pytest.mark.parametrize("comment_accepted", [False, True])
def test_integration_lost_reply_restart_keeps_one_commit_and_other_candidates(
    trial: BuilderTrial, monkeypatch: pytest.MonkeyPatch, comment_accepted: bool
) -> None:
    claims = {name: trial.claim(name) for name in BRANCHES}
    candidates = {
        name: trial.candidate(name, claims[name], issue)
        for name, issue in zip(BUILDERS, (1301, 1302), strict=True)
    }
    request = trial.write_request(
        CONTROL,
        claims[CONTROL],
        trial.base,
        files={
            "project.json": project_text("alpha"),
            RUNTIME: runtime_text("alpha"),
            "features/alpha.txt": "ready\n",
        },
        message=f"Accept candidate {candidates[BUILDERS[0]]['head']}",
    )
    issue = {"number": 1401, "body": json.dumps(request)}
    comments: dict[int, dict] = {}
    closed: list[int] = []

    def lost_reply(number: int, result: dict) -> None:
        if comment_accepted:
            comments[number] = result
        raise AgentError("simulated lost terminal comment reply")

    monkeypatch.setattr(trial.agent, "completed", lambda number: number in comments)
    monkeypatch.setattr(trial.agent, "comment", lost_reply)
    monkeypatch.setattr(trial.agent, "close", closed.append)
    with pytest.raises(AgentError, match="lost terminal comment reply"):
        trial.agent.process(issue)
    accepted_head = run_git(trial.repos[CONTROL], "rev-parse", "HEAD")
    assert accepted_head != trial.base
    assert closed == []

    restarted = Agent(trial.repos[CONTROL], GITHUB_REPO, BRANCHES[CONTROL], 5)
    restarted.startup_recover_workspaces()
    published_after_restart = []

    def record(number: int, result: dict) -> None:
        published_after_restart.append(number)
        comments[number] = result

    monkeypatch.setattr(restarted, "completed", lambda number: number in comments)
    monkeypatch.setattr(restarted, "comment", record)
    monkeypatch.setattr(restarted, "close", closed.append)
    assert restarted.process(issue) is True
    assert closed == [1401]
    assert published_after_restart == ([] if comment_accepted else [1401])
    assert comments[1401]["ok"] is True
    assert comments[1401]["head"] == accepted_head
    assert run_git(trial.repos[CONTROL], "rev-list", "--count", f"{trial.base}..HEAD") == "1"
    assert restarted.coordination_status(CONTROL)["lease"]["head"] == accepted_head
    assert trial.remote_heads() == {
        BRANCHES[name]: candidates[name]["head"] for name in BUILDERS
    } | {BRANCHES[CONTROL]: accepted_head, "main": trial.base}
    for name in BUILDERS:
        lease = restarted.coordination_status(name)["lease"]
        assert lease["claim"] == claims[name]["claim"]
        assert lease["head"] == candidates[name]["head"]
        assert lease["state"] == "active"
    trial.assert_clean()
