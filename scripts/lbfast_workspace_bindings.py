"""Keep old workspace names bound to their original checkout and branch."""

from __future__ import annotations

import json
import os
import stat
import tempfile
from pathlib import Path
from typing import Any

from scripts.lbfast_base import AgentError
from scripts.lbfast_workspaces import (
    MAX_WORKSPACES,
    WorkspaceSpec,
    load_workspace_registry,
    parse_workspace_registry,
    select_workspace,
)

BINDINGS_FILE = "lbfast-workspace-bindings.json"
MAX_BINDINGS_BYTES = 128 * 1024


def identity(spec: WorkspaceSpec) -> dict[str, str]:
    return {
        "path": str(spec.repo),
        "github_repo": spec.github_repo.casefold(),
        "branch": spec.branch,
    }


def read_bindings(repo: Path) -> dict[str, dict[str, str]] | None:
    directory = repo / ".git"
    if directory.is_symlink() or not directory.is_dir():
        raise AgentError("workspace bindings require a regular control Git directory")
    path = directory / BINDINGS_FILE
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        if path.is_symlink():
            raise AgentError("workspace bindings must not be a symlink") from None
        return None
    except OSError as exc:
        raise AgentError("workspace bindings are unavailable") from exc
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise AgentError("workspace bindings must be a regular file")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            raw = stream.read(MAX_BINDINGS_BYTES + 1)
        if len(raw) > MAX_BINDINGS_BYTES:
            raise AgentError("workspace bindings exceed the size limit")
        value = json.loads(raw)
        if (
            not isinstance(value, dict)
            or value.keys() != {"version", "workspaces"}
            or type(value["version"]) is not int
            or value["version"] != 1
            or not isinstance(value["workspaces"], dict)
            or not 1 <= len(value["workspaces"]) <= MAX_WORKSPACES
        ):
            raise AgentError("invalid workspace bindings")
        for record in value["workspaces"].values():
            if not isinstance(record, dict) or record.keys() != {"path", "github_repo", "branch"}:
                raise AgentError("invalid workspace binding identity")
        parsed = parse_workspace_registry(value, project_root=repo.parent)
        # Re-resolving a symlink or renamed parent must not silently repoint a binding.
        if {name: identity(spec) for name, spec in parsed.items()} != value["workspaces"]:
            raise AgentError("workspace binding no longer has its original canonical identity")
        return value["workspaces"]
    except (OSError, ValueError, RecursionError) as exc:
        raise AgentError("invalid workspace binding data") from exc
    finally:
        os.close(descriptor)


def validate_bindings(
    repo: Path, registry: dict[str, WorkspaceSpec], *, persist: bool = True
) -> None:
    """Only append identities; recipes may change, but names cannot be recycled."""
    current = {name: identity(spec) for name, spec in registry.items()}
    stored = read_bindings(repo)
    if stored is not None:
        for name, record in stored.items():
            if current.get(name) != record:
                raise AgentError(
                    f"workspace {name!r} has an immutable identity; removal or repointing is refused"
                )
    raw = (json.dumps({"version": 1, "workspaces": current}, sort_keys=True) + "\n").encode()
    if len(raw) > MAX_BINDINGS_BYTES:
        raise AgentError("workspace bindings exceed the size limit")
    if not persist or stored == current:
        return
    path = repo / ".git" / BINDINGS_FILE
    try:
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise AgentError("cannot open workspace bindings Git directory") from exc
    try:
        descriptor, temporary = tempfile.mkstemp(prefix="lbfast-bindings-", dir=path.parent)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            try:
                os.fsync(directory)
            except OSError as exc:
                raise AgentError("cannot sync workspace bindings Git directory") from exc
        finally:
            Path(temporary).unlink(missing_ok=True)
    finally:
        os.close(directory)


def validate_configuration_update(agent: Any) -> None:
    """Reject an invalid control-registry write before verification/commit or new binding."""
    path = agent.repo / "config/workspaces.json"
    if not path.is_file() or path.is_symlink():
        raise AgentError("the control workspace registry must remain a regular file")
    registry = load_workspace_registry(path, project_root=agent.repo.parent)
    default = select_workspace(registry)
    if (
        default.repo != agent.repo
        or default.github_repo.casefold() != agent.github_repo.casefold()
        or default.branch != agent.branch
    ):
        raise AgentError("local-bridge workspace must match the daemon control checkout")
    validate_bindings(agent.repo, registry, persist=False)
