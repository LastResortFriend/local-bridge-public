"""Validated workspace identities for future multi-project LBFAST routing."""

from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from scripts.lbfast_base import AgentError
from scripts.lbfast_recipes import RECIPE_NAMES

DEFAULT_PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_WORKSPACE = "local-bridge"
MAX_WORKSPACES = 32
VERIFICATION_PROFILES = frozenset({"local-bridge", "python-project"})
WORKSPACE_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
GITHUB_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
BRANCH_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")


@dataclass(frozen=True)
class WorkspaceSpec:
    name: str
    repo: Path
    github_repo: str
    branch: str
    recipes: frozenset[str] = frozenset()
    verification_profile: str = "local-bridge"


def _validate_name(value: Any) -> str:
    if not isinstance(value, str) or WORKSPACE_NAME.fullmatch(value) is None:
        raise AgentError(f"invalid workspace name: {value!r}")
    return value


def _validate_github_repo(value: Any) -> str:
    if (
        not isinstance(value, str)
        or GITHUB_REPO.fullmatch(value) is None
        or any(component in {".", ".."} for component in value.split("/"))
    ):
        raise AgentError(f"invalid workspace GitHub repository: {value!r}")
    return value


def _validate_branch(value: Any) -> str:
    if (
        not isinstance(value, str)
        or BRANCH_NAME.fullmatch(value) is None
        or value == "HEAD"
        or ".." in value
        or "//" in value
        or "@{" in value
        or value.endswith(("/", ".", ".lock"))
        or any(part.startswith(".") or part.endswith(".lock") for part in value.split("/"))
    ):
        raise AgentError(f"invalid workspace branch: {value!r}")
    return value


def _validate_recipes(value: Any) -> frozenset[str]:
    if not isinstance(value, list) or len(value) > 16:
        raise AgentError("workspace recipes must be a list of at most 16 names")
    if any(not isinstance(item, str) or item not in RECIPE_NAMES for item in value):
        raise AgentError("workspace recipe is not daemon-defined")
    if len(set(value)) != len(value):
        raise AgentError("workspace recipes must not contain duplicates")
    return frozenset(value)


def _validate_verification_profile(value: Any) -> str:
    if not isinstance(value, str) or value not in VERIFICATION_PROFILES:
        raise AgentError("workspace verification_profile must be local-bridge or python-project")
    return value


def _validate_repo_path(value: Any, project_root: Path) -> Path:
    if not isinstance(value, str) or not value:
        raise AgentError(f"invalid workspace path: {value!r}")
    raw = Path(value).expanduser()
    if not raw.is_absolute():
        raise AgentError(f"workspace path must be absolute: {value!r}")
    try:
        root = project_root.expanduser().resolve(strict=False)
        resolved = raw.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise AgentError(f"cannot resolve workspace path: {value!r}") from exc
    if resolved == root or not resolved.is_relative_to(root):
        raise AgentError(f"workspace path must remain below {root}: {value!r}")
    return resolved


def parse_workspace_registry(
    document: Any, *, project_root: Path = DEFAULT_PROJECT_ROOT
) -> dict[str, WorkspaceSpec]:
    if not isinstance(document, dict) or set(document) != {"version", "workspaces"}:
        raise AgentError("workspace registry must contain exactly version and workspaces")
    if type(document["version"]) is not int or document["version"] != 1:
        raise AgentError("workspace registry version must be 1")
    raw_workspaces = document["workspaces"]
    if not isinstance(raw_workspaces, dict) or not raw_workspaces:
        raise AgentError("workspaces must be a non-empty object")
    if len(raw_workspaces) > MAX_WORKSPACES:
        raise AgentError(f"workspaces must contain at most {MAX_WORKSPACES} entries")

    result: dict[str, WorkspaceSpec] = {}
    seen_paths: set[Path] = set()
    seen_targets: set[tuple[str, str]] = set()
    for raw_name, raw_spec in raw_workspaces.items():
        name = _validate_name(raw_name)
        required = {"path", "github_repo", "branch"}
        allowed = required | {"recipes", "verification_profile"}
        if (
            not isinstance(raw_spec, dict)
            or not required.issubset(raw_spec)
            or not set(raw_spec).issubset(allowed)
        ):
            raise AgentError(
                f"workspace {name!r} must contain path, github_repo, branch, and optional recipes/verification_profile"
            )
        repo = _validate_repo_path(raw_spec["path"], project_root)
        if repo in seen_paths:
            raise AgentError(f"workspace path is duplicated: {repo}")
        if any(repo.is_relative_to(other) or other.is_relative_to(repo) for other in seen_paths):
            raise AgentError(f"workspace paths must not overlap: {repo}")
        seen_paths.add(repo)
        github_repo = _validate_github_repo(raw_spec["github_repo"])
        branch = _validate_branch(raw_spec["branch"])
        target = (github_repo.casefold(), branch)
        if target in seen_targets:
            raise AgentError(
                f"workspace remote branch target is duplicated: {github_repo}@{branch}"
            )
        seen_targets.add(target)
        result[name] = WorkspaceSpec(
            name=name,
            repo=repo,
            github_repo=github_repo,
            branch=branch,
            recipes=_validate_recipes(raw_spec.get("recipes", [])),
            verification_profile=_validate_verification_profile(
                raw_spec.get("verification_profile", "local-bridge")
            ),
        )
    return result


def load_workspace_registry(
    path: Path, *, project_root: Path = DEFAULT_PROJECT_ROOT
) -> dict[str, WorkspaceSpec]:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise AgentError("workspace registry is unavailable") from exc
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise AgentError("workspace registry must be a regular file")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            raw = stream.read(128 * 1024 + 1)
        if len(raw) > 128 * 1024:
            raise AgentError("workspace registry exceeds size limit")
        document = json.loads(raw)
    except (OSError, ValueError, RecursionError) as exc:
        raise AgentError("cannot load workspace registry") from exc
    finally:
        os.close(descriptor)
    return parse_workspace_registry(document, project_root=project_root)


def select_workspace(registry: dict[str, WorkspaceSpec], raw_name: Any = None) -> WorkspaceSpec:
    name = DEFAULT_WORKSPACE if raw_name is None else _validate_name(raw_name)
    try:
        return registry[name]
    except KeyError as exc:
        raise AgentError(f"unknown workspace: {name}") from exc


def control_workspace(repo: Path) -> WorkspaceSpec:
    """Read the configured mailbox and branch for a foreground launch."""
    repo = repo.resolve()
    registry = load_workspace_registry(repo / "config/workspaces.json", project_root=repo.parent)
    control = select_workspace(registry)
    if control.repo != repo:
        raise AgentError("Configured control workspace belongs to another checkout")
    return control
