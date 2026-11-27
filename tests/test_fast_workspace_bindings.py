"""A queued request must never be redirected by recycling its workspace name."""

from __future__ import annotations

import json
import os
import stat
import subprocess

import pytest

from scripts import lbfast_workspace_bindings as bindings
from scripts.lbfast_base import AgentError
from scripts.lbfast_runtime import Agent
from scripts.lbfast_workspaces import load_workspace_registry, parse_workspace_registry


@pytest.fixture
def control(tmp_path):
    root = tmp_path / "control"
    (root / ".git").mkdir(parents=True)
    (root / "config").mkdir()
    return root


def document(control, feature=True):
    specs = {
        "local-bridge": {
            "path": str(control),
            "github_repo": "owner/local-bridge",
            "branch": "runtime",
        }
    }
    if feature:
        specs["builder-a"] = {
            "path": str(control.parent / "feature-a"),
            "github_repo": "owner/local-bridge",
            "branch": "builders/a",
        }
    return {"version": 1, "workspaces": specs}


def registry(control, doc=None):
    return parse_workspace_registry(doc or document(control), project_root=control.parent)


def test_bindings_persist_across_agents_and_refuse_retargeted_old_requests(control):
    path = control / "config/workspaces.json"
    doc = document(control)
    path.write_text(json.dumps(doc))
    for args in [
        ["init", "-b", "runtime"],
        ["config", "user.name", "Test"],
        ["config", "user.email", "test@example.invalid"],
        ["add", "config/workspaces.json"],
        ["commit", "-m", "initial registry"],
    ]:
        subprocess.run(["git", *args], cwd=control, check=True, capture_output=True)
    first = Agent(control, "owner/local-bridge", "runtime", 5)
    request = {"version": 3, "op": "write", "workspace": "builder-a"}
    assert first.selected_workspace(request).branch == "builders/a"
    original = (control / ".git" / bindings.BINDINGS_FILE).read_bytes()
    doc["workspaces"]["builder-a"]["branch"] = "builders/new-owner"
    path.write_text(json.dumps(doc))
    restarted = Agent(control, "owner/local-bridge", "runtime", 5)
    with pytest.raises(AgentError, match="immutable"):
        restarted.selected_workspace(request)
    assert (control / ".git" / bindings.BINDINGS_FILE).read_bytes() == original


@pytest.mark.parametrize("change", ["remove", "path", "github_repo", "branch"])
def test_bound_identity_cannot_be_removed_or_changed(control, change):
    bindings.validate_bindings(control, registry(control))
    doc = document(control)
    if change == "remove":
        del doc["workspaces"]["builder-a"]
    else:
        doc["workspaces"]["builder-a"][change] = {
            "path": str(control.parent / "other"),
            "github_repo": "owner/other",
            "branch": "other",
        }[change]
    with pytest.raises(AgentError, match="immutable"):
        bindings.validate_bindings(control, registry(control, doc))


def test_additive_registration_and_policy_change_are_idempotent(control):
    bindings.validate_bindings(control, registry(control, document(control, feature=False)))
    doc = document(control)
    doc["workspaces"]["local-bridge"]["github_repo"] = "OWNER/LOCAL-BRIDGE"
    doc["workspaces"]["builder-a"]["recipes"] = ["full-verify"]
    doc["workspaces"]["builder-a"]["verification_profile"] = "python-project"
    bindings.validate_bindings(control, registry(control, doc))
    path = control / ".git" / bindings.BINDINGS_FILE
    saved, mtime = path.read_bytes(), path.stat().st_mtime_ns
    bindings.validate_bindings(control, registry(control, doc))
    assert path.read_bytes() == saved and path.stat().st_mtime_ns == mtime


def test_binding_publication_fsyncs_parent_directory_after_replace_and_surfaces_failure(
    control, monkeypatch
):
    bindings.validate_bindings(control, registry(control, document(control, feature=False)))
    events = []
    real_fsync = bindings.os.fsync
    real_replace = bindings.os.replace

    def tracked_fsync(descriptor):
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            events.append("directory-fsync")
            raise OSError("test directory fsync failure")
        events.append("file-fsync")
        real_fsync(descriptor)

    def tracked_replace(source, target):
        events.append("replace")
        real_replace(source, target)

    monkeypatch.setattr(bindings.os, "fsync", tracked_fsync)
    monkeypatch.setattr(bindings.os, "replace", tracked_replace)

    with pytest.raises(AgentError, match="cannot sync workspace bindings Git directory"):
        bindings.validate_bindings(control, registry(control))

    assert events == ["file-fsync", "replace", "directory-fsync"]
    assert bindings.read_bindings(control)["builder-a"]["branch"] == "builders/a"
    assert not list((control / ".git").glob("lbfast-bindings-*"))


def test_binding_publication_surfaces_parent_directory_open_failure(control, monkeypatch):
    bindings.validate_bindings(control, registry(control, document(control, feature=False)))
    before = bindings.read_bindings(control)
    real_open = bindings.os.open

    def blocked_directory_open(path, flags, mode=0o777, *, dir_fd=None):
        if flags & os.O_DIRECTORY:
            raise OSError("test directory open failure")
        if dir_fd is None:
            return real_open(path, flags, mode)
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(bindings.os, "open", blocked_directory_open)

    with pytest.raises(AgentError, match="cannot open workspace bindings Git directory"):
        bindings.validate_bindings(control, registry(control))

    assert bindings.read_bindings(control) == before


def test_configuration_preflight_does_not_bind_an_uncommitted_addition(control):
    bindings.validate_bindings(control, registry(control, document(control, feature=False)))
    path = control / ".git" / bindings.BINDINGS_FILE
    old = path.read_bytes()
    (control / "config/workspaces.json").write_text(json.dumps(document(control)))
    agent = Agent(control, "owner/local-bridge", "runtime", 5)
    bindings.validate_configuration_update(agent)
    assert path.read_bytes() == old


@pytest.mark.parametrize("when", ["before", "after"])
def test_interrupted_binding_publication_has_no_ambiguous_identity(control, monkeypatch, when):
    bindings.validate_bindings(control, registry(control, document(control, feature=False)))
    original_replace = bindings.os.replace

    def replace(source, target):
        if when == "after":
            original_replace(source, target)
        raise OSError("interrupted durable publication")

    monkeypatch.setattr(bindings.os, "replace", replace)
    with pytest.raises(OSError):
        bindings.validate_bindings(control, registry(control))
    stored = bindings.read_bindings(control)
    assert ("builder-a" in stored) is (when == "after")
    assert not list((control / ".git").glob("lbfast-bindings-*"))
    monkeypatch.setattr(bindings.os, "replace", original_replace)
    bindings.validate_bindings(control, registry(control))
    assert bindings.read_bindings(control)["builder-a"]["branch"] == "builders/a"


@pytest.mark.parametrize("kind", ["symlink", "dangling", "fifo", "directory", "oversized"])
def test_bindings_reject_nonregular_or_excessive_data(control, kind):
    path = control / ".git" / bindings.BINDINGS_FILE
    if kind in ("symlink", "dangling"):
        target = control / "outside"
        if kind == "symlink":
            target.write_text("{}")
        path.symlink_to(target)
    elif kind == "fifo":
        os.mkfifo(path)
    elif kind == "directory":
        path.mkdir()
    else:
        path.write_bytes(b" " * (bindings.MAX_BINDINGS_BYTES + 1))
    with pytest.raises(AgentError):
        bindings.read_bindings(control)


@pytest.mark.parametrize("kind", ["symlink", "dangling", "fifo", "directory", "oversized"])
def test_registry_does_not_fall_back_for_an_invalid_existing_file(control, kind):
    path = control / "config/workspaces.json"
    if kind in ("symlink", "dangling"):
        target = control / "outside"
        if kind == "symlink":
            target.write_text(json.dumps(document(control)))
        path.symlink_to(target)
    elif kind == "fifo":
        os.mkfifo(path)
    elif kind == "directory":
        path.mkdir()
    else:
        path.write_bytes(b" " * (128 * 1024 + 1))
    with pytest.raises(AgentError):
        Agent(control, "owner/local-bridge", "runtime", 5).workspace_registry()
    with pytest.raises(AgentError):
        load_workspace_registry(path, project_root=control.parent)


def test_changed_parent_symlink_cannot_redirect_saved_identity(control):
    first = control.parent / "first"
    second = control.parent / "second"
    first.mkdir()
    second.mkdir()
    alias = control.parent / "alias"
    alias.symlink_to(first, target_is_directory=True)
    doc = document(control)
    doc["workspaces"]["builder-a"]["path"] = str(alias / "checkout")
    bindings.validate_bindings(control, registry(control, doc))
    alias.unlink()
    alias.symlink_to(second, target_is_directory=True)
    with pytest.raises(AgentError, match="immutable"):
        bindings.validate_bindings(control, registry(control, doc))


def test_uncommitted_configuration_must_fit_the_durable_binding_budget(control, monkeypatch):
    monkeypatch.setattr(bindings, "MAX_BINDINGS_BYTES", 40)
    with pytest.raises(AgentError, match="size limit"):
        bindings.validate_bindings(control, registry(control), persist=False)
    assert not (control / ".git" / bindings.BINDINGS_FILE).exists()
