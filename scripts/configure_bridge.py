"""Generate the workspace registry for this clone's origin and checked-out branch."""

from __future__ import annotations

import json
from pathlib import Path

from scripts.lbfast_base import AgentError, git
from scripts.lbfast_repo import RepoMixin, _remote_identity
from scripts.lbfast_workspaces import parse_workspace_registry


def configure(repo: Path) -> Path:
    repo = repo.resolve()
    remote = git(repo, "remote", "get-url", "origin").stdout.strip()
    mailbox, _ = _remote_identity(remote)
    branch = git(repo, "branch", "--show-current").stdout.strip()
    target = RepoMixin(repo, mailbox, branch, 5)
    target.require_branch()
    target.attest_remote()
    home = Path.home()
    location = str(Path("~") / repo.relative_to(home)) if repo.is_relative_to(home) else str(repo)
    document = {
        "version": 1,
        "workspaces": {
            "local-bridge": {
                "path": location,
                "github_repo": mailbox,
                "branch": branch,
                "recipes": ["inspect-status", "full-verify"],
            }
        },
    }
    parse_workspace_registry(document, project_root=repo.parent)
    directory = repo / "config"
    if directory.is_symlink() or not directory.is_dir():
        raise AgentError("Run setup in the bridge checkout with its tracked config directory")
    path = directory / "workspaces.json"
    with path.open("x", encoding="utf-8") as handle:
        handle.write(json.dumps(document, indent=2) + "\n")
    return path


if __name__ == "__main__":
    try:
        path = configure(Path.cwd())
    except FileExistsError:
        raise SystemExit(
            "config/workspaces.json already exists. Review the existing registry."
        ) from None
    except (OSError, AgentError) as error:
        raise SystemExit(str(error)) from None
    print(f"Created {path}. Review and commit it to your private mailbox repository.")
