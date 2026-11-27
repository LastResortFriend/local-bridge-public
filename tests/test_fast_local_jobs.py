"""Durable local inference boundaries using real bounded fixture subprocesses."""

import hashlib
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from scripts import lbfast_local_jobs as local

FIXTURE_WORKER = rb"""
import argparse, hashlib, json, os, time
from pathlib import Path
p = argparse.ArgumentParser()
p.add_argument('--input', type=Path)
p.add_argument('--output', type=Path)
p.add_argument('--lock-fd', type=int)
a = p.parse_args()
e = json.loads(a.input.read_text())
data = e['payload']
(a.input.parent / 'started').write_text(str(os.getpid()))
if data.get('exit_without_result'):
    raise SystemExit(9)
if data.get('gate'):
    until = time.monotonic() + 15
    while not Path(data['gate']).exists():
        if time.monotonic() > until:
            raise SystemExit(10)
        time.sleep(.01)
text = data.get('text', 'A bounded source finding.')
if data.get('generate_bytes'):
    text = 'x' * data['generate_bytes']
certainty = data.get('certainty', 'complete')
outcome = data.get('outcome', 'completed' if certainty == 'complete' else 'unknown')
response = dict(ok=outcome == 'completed', certainty=certainty, content=text,
    content_sha256=hashlib.sha256(text.encode()).hexdigest(), model=data['model'],
    returned_model=data['model'], digest=data['digest'], digest_checked_before_and_after=True,
    environment=sorted(os.environ))
if 'sampling' in data and not data.get('omit_options'):
    response['request_options'] = dict(num_ctx=data['num_ctx'],
        num_predict=data['num_predict'], **data['sampling'])
if data.get('bad_result') == 'options':
    response['request_options']['top_p'] = 0.99
if ('think' in data or 'timeout_seconds' in data) and not data.get('omit_controls'):
    response['request_controls'] = dict(think=data.get('think', False),
        timeout_seconds=data.get('timeout_seconds', 180))
if data.get('bad_result') == 'controls':
    response['request_controls']['timeout_seconds'] += 1
elif data.get('bad_result') == 'controls_type':
    response['request_controls']['think'] = int(response['request_controls']['think'])
if 'response_lengths' in data:
    response['response_lengths'] = data['response_lengths']
if 'metrics' in data:
    response['metrics'] = data['metrics']
result = {k:e[k] for k in ('version','job_id','attempt_id','input_sha256','worker_sha256')}
result.update(outcome=outcome, certainty=certainty, response=response)
if data.get('bad_result') == 'attempt':
    result['attempt_id'] = 'f' * 32
elif data.get('bad_result') == 'digest':
    result['response']['content_sha256'] = '0' * 64
elif data.get('bad_result') == 'empty':
    result['response'] = {}
elif data.get('bad_result') == 'version':
    result['version'] = True
temporary = a.output.with_suffix('.tmp')
raw = json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
with temporary.open('wb') as stream:
    stream.write(raw)
    stream.flush()
    os.fsync(stream.fileno())
os.replace(temporary, a.output)
fd = os.open(a.output.parent, os.O_RDONLY | os.O_DIRECTORY)
os.fsync(fd)
os.close(fd)
"""


def payload(**changes):
    return {
        "workspace": "local-bridge",
        "github_repo": "owner/local-bridge",
        "head": "a" * 40,
        "worker": "manual",
        "run": "l1-test",
        "model": "test-model:latest",
        "digest": "b" * 64,
        "context": [{"path": "README.md", "blob_sha": "c" * 40, "start_line": 1, "end_line": 2}],
        "objective": "Inspect the exact source",
        **changes,
    }


@pytest.fixture
def harness(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.setattr(local.LocalJobs, "_worker_source", lambda self: FIXTURE_WORKER)
    children = []
    popen = subprocess.Popen

    def tracked_popen(*args, **kwargs):
        child = popen(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(local.subprocess, "Popen", tracked_popen)
    yield repo, local.LocalJobs(repo)
    for child in children:
        if child.poll() is None:
            try:
                os.killpg(child.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            child.wait(timeout=3)


def wait_for(predicate, seconds=5):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("fixture worker did not reach the expected boundary")


def finish(store, job_id):
    def completed():
        store.tick()
        return store.status(job_id)["job"]["state"] in {"completed", "failed", "unknown"}

    wait_for(completed)
    return store.status(job_id)["job"]


def test_empty_reads_do_not_initialize(tmp_path):
    store = local.LocalJobs(tmp_path / "absent")
    assert store.replay(1) is None
    assert store.status()["total_jobs"] == 0
    store.tick()
    assert not (tmp_path / "absent").exists()


def test_acceptance_replays_edited_submission_after_restart_and_completion(harness):
    repo, store = harness
    receipt = store.submit(10, payload())
    assert receipt["accepted"] is True
    assert local.LocalJobs(repo).submit(10, {"completely": "changed"}) == receipt
    assert local.LocalJobs(repo).replay(10) == receipt
    assert store.status()["total_jobs"] == 1
    assert finish(store, receipt["job_id"])["state"] == "completed"
    assert local.LocalJobs(repo).submit(10, {}) == receipt
    assert store.status()["counts"]["completed"] == 1


def test_inference_nonblocking_adopted_and_preserves_source_and_ledger(harness, tmp_path):
    repo, store = harness
    (repo / "README.md").write_text("old source")
    ledger = repo / ".git" / "advisor-ledger.json"
    ledger.write_bytes(b'{"calls":7,"untouched":"financial evidence"}')
    gate = tmp_path / "gate"
    first = store.submit(11, payload(gate=str(gate)))
    second = store.submit(12, payload())
    start = time.monotonic()
    store.tick()
    assert time.monotonic() - start < 2
    row = store.status(first["job_id"])["job"]
    started = store.state / "attempts" / row["attempt_id"] / "started"
    wait_for(started.exists)
    (repo / "README.md").write_text("manual source advanced while inference ran")
    adopted = local.LocalJobs(repo)
    for _ in range(3):
        adopted.tick()
    assert adopted.status(first["job_id"])["job"]["state"] == "running"
    assert adopted.status(second["job_id"])["job"]["state"] == "queued"
    gate.touch()
    result = finish(adopted, first["job_id"])
    assert result["state"] == "completed"
    assert result["head"] == "a" * 40
    assert result["context"] == payload()["context"]
    assert result["worker"] == "manual"
    assert (repo / "README.md").read_text() == "manual source advanced while inference ran"
    assert ledger.read_bytes() == b'{"calls":7,"untouched":"financial evidence"}'
    assert not (repo.parent / "local-bridge-builder-a").exists()
    assert finish(adopted, second["job_id"])["state"] == "completed"


def test_durable_result_is_imported_once_after_owner_restart(harness):
    repo, store = harness
    receipt = store.submit(13, payload())
    store.tick()
    row = store.status(receipt["job_id"])["job"]
    result_file = store.state / "attempts" / row["attempt_id"] / "result.json"
    wait_for(result_file.exists)
    adopted = local.LocalJobs(repo)
    row = finish(adopted, receipt["job_id"])
    artifact = adopted.artifact(receipt["job_id"])
    assert artifact["sha256"] == hashlib.sha256(result_file.read_bytes()).hexdigest()
    for _ in range(3):
        adopted.tick()
    assert adopted.status(receipt["job_id"])["job"] == row
    body = json.loads(artifact["text"])
    assert set(body["response"]["environment"]) <= {"PATH", "LANG", "LC_CTYPE"}


@pytest.mark.parametrize(
    "changes",
    [
        {"exit_without_result": True},
        {"certainty": "unknown"},
        {"bad_result": "attempt"},
        {"bad_result": "digest"},
        {"bad_result": "empty"},
        {"bad_result": "version"},
    ],
)
def test_uncertainty_or_invalid_result_blocks_further_dispatch(harness, changes):
    _, store = harness
    first = store.submit(14, payload(**changes))
    second = store.submit(15, payload())
    assert finish(store, first["job_id"])["state"] == "unknown"
    assert store.status()["resource"] == "blocked"
    store.tick()
    assert store.status(second["job_id"])["job"]["state"] == "queued"
    with pytest.raises(local.LocalJobStateError, match="unknown"):
        store.submit(16, payload())
    assert store.replay(14) == first


def test_lost_child_is_unknown_and_cannot_be_replaced(harness, tmp_path):
    _, store = harness
    gate = tmp_path / "gate"
    receipt = store.submit(17, payload(gate=str(gate)))
    store.tick()
    row = store.status(receipt["job_id"])["job"]
    started = store.state / "attempts" / row["attempt_id"] / "started"
    wait_for(started.exists)
    os.kill(int(started.read_text()), signal.SIGKILL)
    assert finish(store, receipt["job_id"])["state"] == "unknown"


def test_oversized_worker_output_is_blocked_without_unbounded_read(harness):
    _, store = harness
    receipt = store.submit(171, payload(generate_bytes=local.MAX_ARTIFACT_BYTES + 1))
    assert finish(store, receipt["job_id"])["state"] == "unknown"


def test_late_result_cannot_rewrite_unknown_outcome(harness):
    _, store = harness
    receipt = store.submit(172, payload(exit_without_result=True))
    row = finish(store, receipt["job_id"])
    prior = store.artifact(receipt["job_id"])
    attempt = store.state / "attempts" / row["attempt_id"]
    (attempt / "result.json").write_text('{"late":"a completion after uncertainty"}')
    store.tick()
    assert store.status(receipt["job_id"])["job"]["state"] == "unknown"
    assert store.artifact(receipt["job_id"]) == prior


def test_launch_gap_is_conservatively_unknown(harness, monkeypatch):
    _, store = harness
    receipt = store.submit(18, payload())

    def crash(*args, **kwargs):
        raise SystemExit("simulated owner death after running commit, before Popen")

    monkeypatch.setattr(local.subprocess, "Popen", crash)
    with pytest.raises(SystemExit):
        store.tick()
    assert store.status(receipt["job_id"])["job"]["state"] == "running"
    store.tick()
    assert store.status(receipt["job_id"])["job"]["state"] == "unknown"


def test_preparing_gap_is_known_not_dispatched(harness, monkeypatch):
    _, store = harness
    receipt = store.submit(19, payload())

    def crash():
        raise SystemExit("simulated owner death before dispatch intent")

    monkeypatch.setattr(store, "_worker_source", crash)
    with pytest.raises(SystemExit):
        store.tick()
    assert store.status(receipt["job_id"])["job"]["state"] == "preparing"
    store.tick()
    job = store.status(receipt["job_id"])["job"]
    assert job["state"] == "failed"
    assert job["error"] == "worker_preparation_interrupted"
    assert store.status()["resource"] == "idle"


def test_artifact_utf8_byte_pagination_integrity(harness):
    _, store = harness
    text = "界é🙂\n" * 4000
    receipt = store.submit(20, payload(text=text))
    assert finish(store, receipt["job_id"])["state"] == "completed"
    offset, chunks = 0, []
    while True:
        chunk = store.artifact(receipt["job_id"], offset)
        assert len(chunk["text"].encode()) <= local.ARTIFACT_CHUNK_BYTES
        assert len(json.dumps(chunk).encode()) < 60000
        chunks.append(chunk["text"])
        if chunk["complete"]:
            break
        assert chunk["next_offset"] > offset
        offset = chunk["next_offset"]
    raw = "".join(chunks).encode()
    assert hashlib.sha256(raw).hexdigest() == chunk["sha256"]
    assert json.loads(raw)["response"]["content"] == text
    with pytest.raises(local.LocalJobStateError, match="UTF-8"):
        store.artifact(receipt["job_id"], raw.index("界".encode()) + 1)


def test_queue_and_retained_capacity_do_not_evict_receipts(harness, monkeypatch):
    _, store = harness
    receipts = [store.submit(n, payload()) for n in range(1, local.MAX_PENDING + 1)]
    with pytest.raises(local.LocalJobStateError, match="queue capacity"):
        store.submit(100, payload())
    assert store.replay(1) == receipts[0]
    for receipt in receipts:
        finish(store, receipt["job_id"])
    monkeypatch.setattr(local, "MAX_JOBS", local.MAX_PENDING)
    with pytest.raises(local.LocalJobStateError, match="retained-job"):
        store.submit(100, payload())
    assert store.status()["total_jobs"] == local.MAX_PENDING
    assert store.replay(1) == receipts[0]


def test_oversized_input_does_not_create_state(harness):
    _, store = harness
    with pytest.raises(local.LocalJobStateError, match="64 KiB"):
        store.submit(21, payload(objective="x" * local.MAX_INPUT_BYTES))
    assert not store.state.exists()


def test_oversized_provenance_is_rejected_before_state(harness):
    _, store = harness
    with pytest.raises(local.LocalJobStateError, match="provenance"):
        store.submit(21, payload(context=["x" * local.MAX_PROVENANCE_BYTES]))
    assert not store.state.exists()


@pytest.mark.parametrize(
    "field,value",
    [
        ("attempt_id", "../../outside"),
        ("job_id", "../outside"),
        ("pid", -1),
        ("state", "invented"),
        ("payload", b"{}"),
        ("acceptance", b"{}"),
    ],
)
def test_corrupt_database_rows_refuse_replay_before_any_path_or_process_use(harness, field, value):
    _, store = harness
    store.submit(22, payload())
    with sqlite3.connect(store.database) as db:
        db.execute(f"UPDATE jobs SET {field}=?", (value,))
    with pytest.raises(local.LocalJobStateError):
        store.replay(22)
    with pytest.raises(local.LocalJobStateError):
        store.tick()


def test_missing_initialized_database_is_not_recreated(harness):
    _, store = harness
    store.submit(23, payload())
    store.database.unlink()
    with pytest.raises(local.LocalJobStateError):
        store.replay(23)
    assert not store.database.exists()


def test_database_size_cap_refuses_oversized_file(harness):
    _, store = harness
    store.submit(24, payload())
    with store.database.open("ab") as stream:
        stream.truncate(local.MAX_DATABASE_BYTES + 1)
    with pytest.raises(local.LocalJobStateError, match="size"):
        store.status()


@pytest.mark.parametrize("target", ["database", "slot", "attempts", "workers"])
def test_state_symlinks_fail_closed(harness, tmp_path, target):
    _, store = harness
    store.submit(25, payload())
    path = getattr(store, target, store.state / target)
    outside = tmp_path / "outside"
    if path.is_dir():
        path.rmdir()
        outside.mkdir()
    else:
        path.unlink()
        outside.write_bytes(b"")
    path.symlink_to(outside)
    with pytest.raises(local.LocalJobStateError):
        store.tick()


def test_artifact_tampering_is_detected(harness):
    _, store = harness
    receipt = store.submit(26, payload())
    finish(store, receipt["job_id"])
    with sqlite3.connect(store.database) as db:
        db.execute("UPDATE jobs SET result=?", (b'{"forged":true}',))
    with pytest.raises(local.LocalJobStateError):
        store.artifact(receipt["job_id"])


def test_worker_snapshot_cannot_be_replaced_by_symlink(harness, tmp_path):
    _, store = harness
    receipt = store.submit(27, payload())
    outside = tmp_path / "outside-worker.py"
    outside.write_text("raise Exception('must not run')")
    (store.state / "workers" / f"{hashlib.sha256(FIXTURE_WORKER).hexdigest()}.py").symlink_to(
        outside
    )
    store.tick()
    assert store.status(receipt["job_id"])["job"]["state"] == "failed"
    assert store.status()["resource"] == "idle"


def test_actual_execv_reload_adopts_same_worker(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    fixture = tmp_path / "worker.py"
    fixture.write_bytes(FIXTURE_WORKER)
    gate = tmp_path / "gate"
    receipt_file = tmp_path / "receipt.json"
    reloaded = tmp_path / "reloaded"
    controller = tmp_path / "controller.py"
    controller.write_text(
        "import json,os,sys,time\nfrom pathlib import Path\n"
        f"sys.path.insert(0,{str(Path(__file__).parents[1])!r})\n"
        "from scripts.lbfast_local_jobs import LocalJobs\n"
        f"LocalJobs._worker_source=lambda self:Path({str(fixture)!r}).read_bytes()\n"
        f"store=LocalJobs(Path({str(repo)!r}))\n"
        "if len(sys.argv)==1:\n"
        f" receipt=store.submit(28,{payload(gate=str(gate))!r})\n"
        f" Path({str(receipt_file)!r}).write_text(json.dumps(receipt))\n"
        " store.tick()\n"
        " os.execv(sys.executable,[sys.executable,__file__,'adopt'])\n"
        f"receipt=json.loads(Path({str(receipt_file)!r}).read_text())\n"
        "store.tick()\n"
        "assert store.status(receipt['job_id'])['job']['state']=='running'\n"
        f"Path({str(reloaded)!r}).touch()\n"
        "deadline=time.monotonic()+10\n"
        "while time.monotonic()<deadline:\n"
        " store.tick()\n"
        " if store.status(receipt['job_id'])['job']['state']=='completed':break\n"
        " time.sleep(.02)\n"
        "assert store.status(receipt['job_id'])['job']['state']=='completed'\n"
    )
    process = subprocess.Popen(
        [sys.executable, str(controller)], stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    try:
        wait_for(reloaded.exists)
        gate.touch()
        stdout, stderr = process.communicate(timeout=10)
        assert process.returncode == 0, (stdout, stderr)
        store = local.LocalJobs(repo)
        assert store.status()["counts"]["completed"] == 1
        assert len(list((store.state / "attempts").iterdir())) == 1
    finally:
        gate.touch()
        if process.poll() is None:
            process.kill()
            process.wait(timeout=3)


def test_actual_owner_death_after_popen_before_pid_save_adopts_worker(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    fixture = tmp_path / "worker.py"
    fixture.write_bytes(FIXTURE_WORKER)
    gate = tmp_path / "gate"
    controller = tmp_path / "controller.py"
    controller.write_text(
        "import os,sys\nfrom pathlib import Path\n"
        f"sys.path.insert(0,{str(Path(__file__).parents[1])!r})\n"
        "from scripts.lbfast_local_jobs import LocalJobs\n"
        f"LocalJobs._worker_source=lambda self:Path({str(fixture)!r}).read_bytes()\n"
        "original=LocalJobs._connect\n"
        "class Connection:\n"
        " def __init__(self,db):self.db=db\n"
        " def __getattr__(self,key):return getattr(self.db,key)\n"
        " def execute(self,sql,*args):\n"
        "  if sql.startswith('UPDATE jobs SET pid='):os._exit(91)\n"
        "  return self.db.execute(sql,*args)\n"
        "def connect(self,**kwargs):\n"
        " db=original(self,**kwargs)\n"
        " return None if db is None else Connection(db)\n"
        "LocalJobs._connect=connect\n"
        f"store=LocalJobs(Path({str(repo)!r}))\n"
        f"store.submit(29,{payload(gate=str(gate))!r})\n"
        "store.tick()\n"
    )
    try:
        result = subprocess.run(
            [sys.executable, str(controller)], capture_output=True, timeout=5, check=False
        )
        assert result.returncode == 91, result.stderr
        store = local.LocalJobs(repo)
        receipt = store.replay(29)
        with sqlite3.connect(store.database) as db:
            assert db.execute("SELECT pid FROM jobs").fetchone()[0] is None
        store.tick()
        assert store.status(receipt["job_id"])["job"]["state"] == "running"
        gate.touch()
        assert finish(store, receipt["job_id"])["state"] == "completed"
        assert store.replay(29) == receipt
    finally:
        gate.touch()


def test_sampling_snapshot_survives_queue_restart_and_artifact(harness):
    repo, store = harness
    settings = {"temperature": 0.7, "top_p": 0.8, "seed": 42}
    original = dict(settings)
    first = store.submit(31, payload(num_ctx=8192, num_predict=2048, sampling=settings))
    settings["top_p"] = 0.1
    adopted = local.LocalJobs(repo)
    queued = adopted.status(first["job_id"])["job"]
    assert queued["sampling"] == original
    assert queued["num_ctx"] == 8192 and queued["num_predict"] == 2048
    assert adopted.replay(31) == first
    assert finish(adopted, first["job_id"])["state"] == "completed"
    envelope = json.loads(adopted.artifact(first["job_id"])["text"])
    assert envelope["response"]["request_options"] == {
        "num_ctx": 8192,
        "num_predict": 2048,
        **original,
    }


def test_completed_sampling_options_mismatch_is_uncertain(harness):
    _, store = harness
    receipt = store.submit(
        32,
        payload(
            num_ctx=8192,
            num_predict=2048,
            sampling={"temperature": 0.7, "top_p": 0.8},
            bad_result="options",
        ),
    )
    assert finish(store, receipt["job_id"])["state"] == "unknown"


def test_failed_before_dispatch_needs_no_generated_options(harness):
    _, store = harness
    receipt = store.submit(
        33,
        payload(
            num_ctx=8192,
            num_predict=2048,
            sampling={"temperature": 0},
            outcome="failed",
            certainty="not_dispatched",
            omit_options=True,
        ),
    )
    assert finish(store, receipt["job_id"])["state"] == "failed"
    assert store.status()["resource"] == "idle"


def test_invalid_sampling_cannot_enter_durable_queue(harness):
    _, store = harness
    with pytest.raises(local.LocalJobStateError, match="sampling"):
        store.submit(34, payload(sampling={"top_k": False}))
    assert not store.state.exists()


@pytest.mark.parametrize(
    "controls,expected",
    [
        ({"think": True, "timeout_seconds": 600}, {"think": True, "timeout_seconds": 600}),
        ({"think": "high"}, {"think": "high", "timeout_seconds": 180}),
        ({"timeout_seconds": 30}, {"think": False, "timeout_seconds": 30}),
    ],
)
def test_thinking_snapshot_survives_queue_restart_and_artifact(harness, controls, expected):
    repo, store = harness
    submitted = payload(**controls)
    receipt = store.submit(35, submitted)
    submitted.update(think=False, timeout_seconds=31)
    adopted = local.LocalJobs(repo)
    queued = adopted.status(receipt["job_id"])["job"]
    assert {key: queued[key] for key in expected} == expected
    assert adopted.replay(35) == receipt
    completed = finish(adopted, receipt["job_id"])
    assert completed["state"] == "completed"
    assert {key: completed[key] for key in expected} == expected
    envelope = json.loads(adopted.artifact(receipt["job_id"])["text"])
    assert envelope["response"]["request_controls"] == expected


@pytest.mark.parametrize(
    "changes",
    [{"bad_result": "controls"}, {"bad_result": "controls_type"}, {"omit_controls": True}],
)
def test_completed_thinking_controls_must_match_exactly_or_block_dispatch(harness, changes):
    _, store = harness
    receipt = store.submit(36, payload(think=True, timeout_seconds=600, **changes))
    second = store.submit(37, payload())
    assert finish(store, receipt["job_id"])["state"] == "unknown"
    assert store.status()["resource"] == "blocked"
    store.tick()
    assert store.status(second["job_id"])["job"]["state"] == "queued"


@pytest.mark.parametrize("certainty", ["not_dispatched", "complete"])
@pytest.mark.parametrize("answer", ["", "bounded partial answer"])
def test_known_failed_thinking_job_preserves_accounting_and_releases_resource(
    harness, certainty, answer
):
    _, store = harness
    lengths = {
        "thinking_characters": 7,
        "thinking_bytes": 9,
        "answer_characters": len(answer),
        "answer_bytes": len(answer.encode()),
    }
    metrics = {"eval_count": 8192, "eval_duration": 123456789}
    receipt = store.submit(
        38,
        payload(
            think=True,
            timeout_seconds=600,
            outcome="failed",
            certainty=certainty,
            omit_controls=True,
            text=answer,
            response_lengths=lengths,
            metrics=metrics,
        ),
    )
    assert finish(store, receipt["job_id"])["state"] == "failed"
    assert store.status()["resource"] == "idle"
    response = json.loads(store.artifact(receipt["job_id"])["text"])["response"]
    assert response["response_lengths"] == lengths
    assert response["metrics"] == metrics
    assert response["content"] == answer
    second = store.submit(39, payload())
    assert finish(store, second["job_id"])["state"] == "completed"


@pytest.mark.parametrize(
    "controls",
    [
        {"think": 1},
        {"think": "enabled"},
        {"think": []},
        {"timeout_seconds": False},
        {"timeout_seconds": 29},
        {"timeout_seconds": 601},
        {"timeout_seconds": 180.0},
    ],
)
def test_invalid_thinking_controls_cannot_enter_durable_queue(harness, controls):
    _, store = harness
    with pytest.raises(local.LocalJobStateError):
        store.submit(40, payload(**controls))
    assert not store.state.exists()


def test_legacy_queued_job_does_not_require_new_thinking_evidence(harness):
    repo, store = harness
    receipt = store.submit(41, payload())
    adopted = local.LocalJobs(repo)
    queued = adopted.status(receipt["job_id"])["job"]
    assert "think" not in queued
    assert "timeout_seconds" not in queued
    assert finish(adopted, receipt["job_id"])["state"] == "completed"
    response = json.loads(adopted.artifact(receipt["job_id"])["text"])["response"]
    assert "request_controls" not in response
