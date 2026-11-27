"""Native scheduler/admission proofs, no real API, GitHub, services or workspaces."""

import sqlite3

import pytest

from scripts.lbfast_native_state import MAX_STEPS, ROLES, NativeState, NativeStateError

DIGEST = "a" * 64


def store(path=":memory:", **kwargs):
    return NativeState(sqlite3.connect(path, isolation_level=None), **kwargs)


def active(state, now=100):
    state.resume(now=now)
    return state.start_next(now=now)["run_id"]


def action(state, run, *, kind="consult", outcome="completed", now=100):
    step = state.prepare(run, kind=kind, digest=DIGEST, now=now)
    state.mark_dispatched(run, step, now=now)
    state.settle(run, step, outcome=outcome, evidence=f"receipt:{run}:{step}", now=now)
    return step


def test_five_roles_round_robin_capacity_and_no_duplicate():
    state = store(capacity=3)
    assert state.start_next(now=100) is None
    state.resume(now=100)
    first = [state.start_next(now=100) for _ in range(3)]
    assert [run["role"] for run in first] == list(ROLES)[:3]
    assert state.start_next(now=100) is None
    state.finish(first[0]["run_id"], now=101)
    assert state.start_next(now=101)["role"] == "builder-c"
    state.finish(first[1]["run_id"], now=102)
    assert state.start_next(now=102)["role"] == "bottlenecks"
    assert len({run["id"] for run in state.snapshot()["runs"]}) == 5


def test_completion_cooldown_and_no_catchup_storm():
    state = store(capacity=5, cooldown=60)
    state.resume(now=0)
    runs = [state.start_next(now=0) for _ in range(5)]
    for run in runs:
        state.finish(run["run_id"], now=10000)
    assert state.start_next(now=10059) is None
    assert state.start_next(now=10060)["role"] == "planner"


def test_pause_blocks_new_dispatch_but_allows_terminal_receipt(tmp_path):
    path = tmp_path / "state.sqlite3"
    state = store(path)
    run = active(state)
    step = state.prepare(run, kind="consult", digest=DIGEST, now=100)
    state.pause(now=101)
    with pytest.raises(NativeStateError, match="paused"):
        state.mark_dispatched(run, step, now=101)
    state.resume(now=102)
    state.mark_dispatched(run, step, now=102)
    state.pause(now=103)
    state.settle(run, step, outcome="completed", evidence="receipt:1", now=104)
    state.finish(run, now=104)
    state.db.close()
    reopened = store(path)
    assert reopened.snapshot()["paused"] is True
    assert reopened.start_next(now=200) is None


def test_write_ahead_identity_and_no_redispatch(tmp_path):
    path = tmp_path / "state.sqlite3"
    state = store(path)
    run = active(state)
    step = state.prepare(run, kind="write", digest=DIGEST, now=100)
    state.mark_dispatched(run, step, now=100)
    state.db.close()
    reopened = store(path)
    assert reopened.recover_interrupted(now=101) == 1
    assert reopened.recover_interrupted(now=101) == 0
    with pytest.raises(NativeStateError):
        reopened.mark_dispatched(run, step, now=102)
    with pytest.raises(NativeStateError):
        reopened.prepare(run, kind="write", digest=DIGEST, now=102)
    assert reopened.start_next(now=102)["role"] == "builder-a"
    row = reopened.db.execute("SELECT * FROM native_actions").fetchone()
    assert (row["run_id"], row["step"], row["digest"], row["state"]) == (
        run,
        step,
        DIGEST,
        "unknown",
    )


def test_unknown_retains_original_and_does_not_block_other_roles():
    state = store()
    run = active(state)
    step = action(state, run, outcome="unknown")
    with pytest.raises(NativeStateError):
        state.finish(run, now=101)
    with pytest.raises(NativeStateError):
        state.settle(run, step, outcome="completed", evidence="invented:success", now=101)
    assert state.start_next(now=101)["role"] == "builder-a"


def test_settlement_replay_is_idempotent_and_contradictions_refuse():
    state = store()
    run = active(state)
    step = action(state, run)
    state.settle(run, step, outcome="completed", evidence=f"receipt:{run}:{step}", now=100)
    assert state.snapshot()["runs"][0]["calls"] == 1
    with pytest.raises(NativeStateError):
        state.settle(run, step, outcome="refused", evidence="other:result", now=100)
    with pytest.raises(NativeStateError):
        state.mark_dispatched(run, step, now=100)


@pytest.mark.parametrize("phase", ["prepared", "dispatched"])
def test_pending_action_prevents_overlap_and_run_completion(phase):
    state = store()
    run = active(state)
    step = state.prepare(run, kind="consult", digest=DIGEST, now=100)
    if phase == "dispatched":
        state.mark_dispatched(run, step, now=100)
    with pytest.raises(NativeStateError, match="reconciliation"):
        state.prepare(run, kind="test", digest=DIGEST, now=100)
    with pytest.raises(NativeStateError, match="reconciliation"):
        state.finish(run, now=100)


def test_model_call_limit_does_not_prevent_tests_or_allow_new_fake_run():
    state = store(capacity=1)
    run = active(state)
    for _ in range(3):
        action(state, run)
    with pytest.raises(NativeStateError, match="allowance"):
        action(state, run)
    assert state.start_next(now=200) is None
    action(state, run, kind="test", now=200)
    state.finish(run, now=200)


def test_total_step_bound():
    state = store()
    run = active(state)
    for _ in range(MAX_STEPS):
        action(state, run, kind="read")
    with pytest.raises(NativeStateError, match="allowance"):
        action(state, run, kind="read")


@pytest.mark.parametrize("now", [-1, True, 1.5, "100", 2**53])
def test_invalid_time_refused_without_state_change(now):
    state = store()
    before = state.snapshot()
    with pytest.raises(NativeStateError):
        state.start_next(now=now)
    assert state.snapshot() == before


def test_clock_rollback_refuses_without_resetting_run_state():
    state = store()
    run = active(state, now=200)
    before = state.snapshot()
    with pytest.raises(NativeStateError, match="backwards"):
        state.pause(now=199)
    assert state.snapshot() == before
    action(state, run, now=200)


@pytest.mark.parametrize("kind", ["shell", "sudo", "mount", "resume", "set_budget", None, []])
def test_unknown_operations_never_admitted(kind):
    state = store()
    run = active(state)
    with pytest.raises(NativeStateError, match="unsupported"):
        state.prepare(run, kind=kind, digest=DIGEST, now=100)
    assert state.snapshot()["runs"][0]["steps"] == 0


@pytest.mark.parametrize("digest", ["secret", "A" * 64, "a" * 63, None, [], True])
def test_only_hash_not_source_or_credential_is_recorded(digest):
    state = store()
    run = active(state)
    with pytest.raises(NativeStateError, match="digest"):
        state.prepare(run, kind="consult", digest=digest, now=100)


@pytest.mark.parametrize(
    "kwargs", [{"capacity": 0}, {"capacity": 6}, {"capacity": True}, {"cooldown": 0}]
)
def test_invalid_local_limits_refuse(kwargs):
    with pytest.raises(NativeStateError):
        store(**kwargs)


def test_partial_or_foreign_database_is_not_reinitialized(tmp_path):
    path = tmp_path / "other.sqlite3"
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("CREATE TABLE owner_data(value TEXT)")
    with pytest.raises(NativeStateError, match="schema"):
        NativeState(connection)
    assert (
        connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()[0][0]
        == "owner_data"
    )


def test_reopen_rejects_changed_workspace_identity(tmp_path):
    path = tmp_path / "state.sqlite3"
    state = store(path)
    state.db.execute("UPDATE native_roles SET workspace='elsewhere' WHERE role='builder-a'")
    state.db.close()
    with pytest.raises(NativeStateError, match="identity"):
        store(path)


def test_two_connections_cannot_create_overlapping_role_runs(tmp_path):
    path = tmp_path / "state.sqlite3"
    first = store(path, capacity=5)
    second = store(path, capacity=5)
    first.resume(now=100)
    obtained = [first.start_next(now=100), second.start_next(now=100)]
    assert [run["role"] for run in obtained] == ["planner", "builder-a"]
    assert len(first.snapshot()["runs"]) == 2


def test_history_bound_preserves_unarchived_evidence(monkeypatch):
    import scripts.lbfast_native_state as native

    monkeypatch.setattr(native, "MAX_HISTORY", 1)
    state = store()
    run = active(state)
    state.finish(run, no_work=True, now=100)
    with pytest.raises(NativeStateError, match="archival"):
        state.start_next(now=200)
    assert state.snapshot()["runs"][0]["state"] == "no_work"
