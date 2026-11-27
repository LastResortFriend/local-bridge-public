"""Portable setup and issue admission for independent installations."""

import json
import subprocess
from types import SimpleNamespace

import pytest

from scripts import lbfast_github
from scripts.configure_bridge import configure
from scripts.lbfast_base import AgentError
from scripts.lbfast_runtime import Agent


def test_configure_independent_clone(tmp_path):
    repo = tmp_path / "bridge with spaces"
    repo.mkdir()
    (repo / "config").mkdir()
    for args in (
        ["init", "-b", "main"],
        ["remote", "add", "origin", "https://github.com/reader/bridge.git"],
    ):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    path = configure(repo)
    spec = json.loads(path.read_text())["workspaces"]["local-bridge"]
    assert spec["github_repo"] == "reader/bridge" and spec["branch"] == "main"
    with pytest.raises(FileExistsError):
        configure(repo)


def test_mailbox_requires_private_owner_and_original_issues(tmp_path, monkeypatch):
    def issue(number, **overrides):
        return {
            "viewerDidAuthor": True,
            "lastEditedAt": None,
            "number": number,
            "body": "{}",
            "title": "LBFAST status",
            **overrides,
        }

    data = {
        "viewer": {"login": "Reader"},
        "repository": {
            "isPrivate": True,
            "nameWithOwner": "reader/bridge",
            "issues": {
                "nodes": [
                    issue(3, viewerDidAuthor=False),
                    issue(4, lastEditedAt="2026-01-01"),
                    issue(2),
                    issue(1, title="Notes"),
                ]
            },
        },
    }
    monkeypatch.setattr(
        lbfast_github,
        "run",
        lambda *args, **kwargs: SimpleNamespace(stdout=json.dumps({"data": data})),
    )
    agent = Agent(tmp_path, "reader/bridge", "main", 5)
    assert [item["number"] for item in agent.issues()] == [2]
    data["repository"]["isPrivate"] = False
    with pytest.raises(AgentError):
        agent.issues()
    data["repository"]["isPrivate"] = True
    data["viewer"]["login"] = "collaborator"
    with pytest.raises(AgentError):
        agent.issues()
