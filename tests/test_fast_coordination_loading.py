import errno
import json
import os
import stat
from pathlib import Path

import pytest

from scripts import lbfast_coordination as coordination
from scripts.lbfast_base import AgentError


class Loader(coordination.CoordinationMixin):
    def __init__(self, repo: Path):
        self.repo = repo


@pytest.fixture
def loader(tmp_path: Path) -> Loader:
    repo = tmp_path / "control"
    (repo / ".git").mkdir(parents=True)
    return Loader(repo)


def test_absent_state_under_verified_git_directory_is_empty_without_writes(loader: Loader) -> None:
    assert loader.load_coordination_state() == {"version": 1, "leases": {}, "proposals": []}
    assert list((loader.repo / ".git").iterdir()) == []


@pytest.mark.parametrize("kind", ["missing", "file", "symlink", "dangling-symlink"])
def test_invalid_git_directory_is_never_treated_as_empty_state(loader: Loader, kind: str) -> None:
    parent = loader.repo / ".git"
    parent.rmdir()
    if kind == "file":
        parent.write_text("gitdir: elsewhere\n")
    elif kind in {"symlink", "dangling-symlink"}:
        target = loader.repo.parent / "other-git"
        if kind == "symlink":
            target.mkdir()
        parent.symlink_to(target, target_is_directory=True)
    with pytest.raises(AgentError, match="cannot open coordination Git directory"):
        loader.load_coordination_state()
    assert not loader.coordination_path().exists()


@pytest.mark.parametrize("dangling", [False, True])
def test_final_symlink_cannot_hide_or_supply_control_state(loader: Loader, dangling: bool) -> None:
    target = loader.repo / "other-state.json"
    if not dangling:
        target.write_text(json.dumps(loader.empty_coordination_state()))
    loader.coordination_path().symlink_to(target)
    before = target.read_bytes() if target.exists() else None
    with pytest.raises(AgentError, match="must not be a symlink"):
        loader.load_coordination_state()
    assert loader.coordination_path().is_symlink()
    assert (target.read_bytes() if target.exists() else None) == before


@pytest.mark.parametrize("kind", ["fifo", "directory"])
def test_non_regular_state_cannot_block_the_control_daemon(
    loader: Loader, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    path = loader.coordination_path()
    if kind == "fifo":
        os.mkfifo(path)
    else:
        path.mkdir()
    real_open = coordination.os.open
    opened_state = False

    def checked_open(path_arg, flags, *args, **kwargs):
        nonlocal opened_state
        if path_arg == path.name:
            # Fail immediately if the implementation regresses, rather than hanging the test.
            assert flags & os.O_NONBLOCK
            assert flags & os.O_NOFOLLOW
            assert kwargs.get("dir_fd") is not None
            opened_state = True
        return real_open(path_arg, flags, *args, **kwargs)

    monkeypatch.setattr(coordination.os, "open", checked_open)
    with pytest.raises(AgentError, match="must be a regular file"):
        loader.load_coordination_state()
    assert opened_state
    assert path.exists()


@pytest.mark.parametrize("deny_parent", [False, True])
def test_unreadable_state_is_not_replaced_with_empty_authority(
    loader: Loader, monkeypatch: pytest.MonkeyPatch, deny_parent: bool
) -> None:
    path = loader.coordination_path()
    path.write_text(json.dumps(loader.empty_coordination_state()))
    before = path.read_bytes()
    real_open = coordination.os.open
    denied = path.parent if deny_parent else path.name

    def denied_open(path_arg, flags, *args, **kwargs):
        if path_arg == denied:
            raise PermissionError(errno.EACCES, "test access denied")
        return real_open(path_arg, flags, *args, **kwargs)

    monkeypatch.setattr(coordination.os, "open", denied_open)
    with pytest.raises(AgentError, match="cannot (open|load) coordination"):
        loader.load_coordination_state()
    assert path.read_bytes() == before


def test_oversized_state_is_rejected_before_reading_or_changing_it(
    loader: Loader, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = loader.coordination_path()
    with path.open("wb") as handle:
        handle.truncate(coordination.MAX_COORDINATION_STATE_BYTES + 1)
    before = path.stat()
    original_fdopen = coordination.os.fdopen

    class NoRead:
        def __init__(self, descriptor, mode):
            self.handle = original_fdopen(descriptor, mode)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.handle.close()

        def fileno(self):
            return self.handle.fileno()

        def read(self, *_args):
            pytest.fail("oversized state must be rejected before reading")

    monkeypatch.setattr(coordination.os, "fdopen", NoRead)
    with pytest.raises(AgentError, match="exceeds read budget"):
        loader.load_coordination_state()
    after = path.stat()
    assert (after.st_size, after.st_mtime_ns, after.st_ino) == (
        before.st_size,
        before.st_mtime_ns,
        before.st_ino,
    )


@pytest.mark.parametrize(
    "content",
    [b"{broken", b"\xff", b"{}", b'{"version":1,"leases":{},"proposals":[{}]}'],
)
def test_invalid_state_remains_a_preserved_blocker(loader: Loader, content: bytes) -> None:
    path = loader.coordination_path()
    path.write_bytes(content)
    with pytest.raises(AgentError):
        loader.load_coordination_state()
    assert path.read_bytes() == content


def test_save_fsyncs_parent_directory_after_replace_and_surfaces_failure(
    loader: Loader, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = loader.coordination_path()
    state = loader.empty_coordination_state()
    events = []
    real_fsync = coordination.os.fsync
    real_replace = coordination.os.replace

    def tracked_fsync(descriptor: int) -> None:
        if stat.S_ISDIR(os.fstat(descriptor).st_mode):
            events.append("directory-fsync")
            raise OSError(errno.EIO, "test directory fsync failure")
        events.append("file-fsync")
        real_fsync(descriptor)

    def tracked_replace(source, destination) -> None:
        events.append("replace")
        real_replace(source, destination)

    monkeypatch.setattr(coordination.os, "fsync", tracked_fsync)
    monkeypatch.setattr(coordination.os, "replace", tracked_replace)

    with pytest.raises(AgentError, match="cannot sync coordination Git directory"):
        loader.save_coordination_state(state)

    assert events == ["file-fsync", "replace", "directory-fsync"]
    assert loader.load_coordination_state() == state
    assert list(path.parent.iterdir()) == [path]


def test_proposal_origin_issue_is_optional_and_positive(loader: Loader) -> None:
    proposal = {
        "proposal": "a" * 24,
        "worker": "reviewer",
        "workspace": "local-bridge",
        "objective": "bounded proposal",
        "evidence": [],
        "priority": "normal",
        "created_at": 1,
    }
    legacy = {"version": 1, "leases": {}, "proposals": [proposal]}
    loader.save_coordination_state(legacy)
    assert loader.load_coordination_state() == legacy

    current = {
        "version": 1,
        "leases": {},
        "proposals": [{**proposal, "issue": 413}],
    }
    loader.save_coordination_state(current)
    assert loader.load_coordination_state() == current

    for invalid in (0, -1, True, 2**63, "413", None):
        with pytest.raises(AgentError, match="invalid coordination proposal"):
            coordination.validate_coordination_state(
                {
                    "version": 1,
                    "leases": {},
                    "proposals": [{**proposal, "issue": invalid}],
                }
            )


def test_full_unicode_backlog_receipts_and_leases_fit_and_load_without_changes(
    loader: Loader,
) -> None:
    emoji = "\U0001f680"
    proposals = [
        {
            "proposal": f"{number:024x}",
            "worker": "w" * coordination.MAX_WORKER,
            "workspace": "local-bridge",
            "objective": emoji * coordination.MAX_OBJECTIVE,
            "evidence": [emoji * coordination.MAX_EVIDENCE_TEXT] * coordination.MAX_EVIDENCE,
            "priority": "high",
            "created_at": 2**63 - 1,
        }
        for number in range(coordination.MAX_PROPOSALS)
    ]
    receipt_proposal = {**proposals[0], "evidence": ["x"] * 12, "evicted": 0}
    receipt = {
        "operation": "proposal",
        "workspace": "local-bridge",
        "github_repo": "owner/project",
        "proposal": receipt_proposal,
    }
    for index in range(12):
        extra = min(299, coordination.MAX_RECEIPT_BYTES - coordination.serialized_size(receipt))
        receipt_proposal["evidence"][index] += "x" * extra
    assert coordination.serialized_size(receipt) == coordination.MAX_RECEIPT_BYTES
    leases = {
        f"workspace-{number}": {
            "claim": f"{number:024x}",
            "worker": "w" * coordination.MAX_WORKER,
            "workspace": f"workspace-{number}",
            "objective": emoji * coordination.MAX_OBJECTIVE,
            "head": "a" * 40,
            "acquired_at": 1,
            "expires_at": 3001,
            "state": "released",
            "released_at": 3001,
        }
        for number in range(32)
    }
    state = {
        "version": 1,
        "leases": leases,
        "proposals": proposals,
        "pending_receipts": {
            str(number): receipt for number in range(1, coordination.MAX_PENDING_RECEIPTS + 1)
        },
    }
    loader.save_coordination_state(state)
    path = loader.coordination_path()
    before = path.read_bytes()
    assert 5 * 1024 * 1024 < len(before) < coordination.MAX_COORDINATION_STATE_BYTES
    assert loader.load_coordination_state() == state
    assert path.read_bytes() == before
    assert list(path.parent.iterdir()) == [path]
