"""Bounded local-only jobs with one database owner and one inherited worker slot."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from scripts.lbfast_base import AgentError, git
from scripts.lbfast_ollama_worker import OllamaFailure, request_controls, sampling_options

MAX_JOBS = 100
MAX_PENDING = 8
MAX_INPUT_BYTES = 64 * 1024
MAX_ARTIFACT_BYTES = 128 * 1024
MAX_DATABASE_BYTES = 32 * 1024 * 1024
MAX_WORKER_BYTES = 128 * 1024
MAX_PROVENANCE_BYTES = 16 * 1024
ARTIFACT_CHUNK_BYTES = 8 * 1024
JOB_ID = re.compile(r"[0-9a-f]{32}")
STATES = frozenset({"queued", "preparing", "running", "completed", "failed", "unknown"})


class LocalJobStateError(AgentError):
    """Local state cannot safely accept or reconcile more inference."""


def _json(value: Any) -> bytes:
    try:
        return json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
        raise LocalJobStateError("local job value must be valid JSON") from exc


def _directory(path: Path, *, create: bool = False) -> None:
    if create:
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            pass
    try:
        info = path.lstat()
    except OSError as exc:
        raise LocalJobStateError("local job directory is unavailable") from exc
    if not stat.S_ISDIR(info.st_mode):
        raise LocalJobStateError("local job directory must not be a symlink or non-directory")


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _read_file(path: Path, limit: int) -> bytes:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
                raise LocalJobStateError("local job file has invalid type, links or size")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                raw = stream.read(limit + 1)
            if len(raw) > limit:
                raise LocalJobStateError("local job file exceeds its size limit")
            return raw
        finally:
            os.close(fd)
    except OSError as exc:
        raise LocalJobStateError("local job file is unavailable or unsafe") from exc


def _check_file(path: Path, limit: int) -> None:
    """Validate SQLite files without copying their entire contents for every poll."""
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
            raise LocalJobStateError("local database file has invalid type, links or size")
    except OSError as exc:
        raise LocalJobStateError("local database file is unavailable") from exc


def _new_file(path: Path, raw: bytes) -> None:
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, "wb", closefd=False) as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(fd)
        finally:
            os.close(fd)
        _sync_directory(path.parent)
    except OSError as exc:
        raise LocalJobStateError("cannot durably prepare local worker input") from exc


def job_store_exists(repo: Path) -> bool:
    """No initialization side effect; dangling state links still count as existing."""
    state = Path(repo) / ".git" / "lbfast-local"
    try:
        state.lstat()
        return True
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise LocalJobStateError("local job state cannot be inspected") from exc


class LocalJobs:
    """SQLite mutations remain in the control process; child results are immutable files."""

    def __init__(self, repo: Path) -> None:
        self.repo = Path(repo)
        self.state = self.repo / ".git" / "lbfast-local"
        self.database = self.state / "jobs.sqlite3"
        self.slot = self.state / "ollama.lock"

    def _connect(self, *, create: bool = False) -> sqlite3.Connection | None:
        if not job_store_exists(self.repo) and not create:
            return None
        _directory(self.repo / ".git")
        fresh = not job_store_exists(self.repo)
        if fresh:
            _directory(self.state, create=True)
            _directory(self.state / "attempts", create=True)
            _directory(self.state / "workers", create=True)
            _new_file(self.slot, b"")
            _sync_directory(self.state.parent)
        _directory(self.state)
        _directory(self.state / "attempts")
        _directory(self.state / "workers")
        if not fresh:
            _check_file(self.database, MAX_DATABASE_BYTES)
            _read_file(self.slot, 0)
        for suffix in ("-journal", "-wal", "-shm"):
            extra = Path(str(self.database) + suffix)
            if extra.exists() or extra.is_symlink():
                _check_file(extra, MAX_DATABASE_BYTES)
        connection = None
        try:
            connection = sqlite3.connect(self.database, timeout=0.2, isolation_level=None)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA journal_mode=DELETE")
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute(f"PRAGMA max_page_count={MAX_DATABASE_BYTES // 4096}")
            if fresh:
                connection.executescript(
                    "BEGIN IMMEDIATE;"
                    "CREATE TABLE jobs ("
                    "job_id TEXT PRIMARY KEY, issue INTEGER NOT NULL UNIQUE,"
                    "state TEXT NOT NULL, created INTEGER NOT NULL,"
                    "payload BLOB NOT NULL, input_sha256 TEXT NOT NULL,"
                    "acceptance BLOB NOT NULL, attempt_id TEXT, worker_sha256 TEXT,"
                    "pid INTEGER, dispatched INTEGER, finished INTEGER,"
                    "result BLOB, result_sha256 TEXT, error TEXT);"
                    "CREATE UNIQUE INDEX one_attempt ON jobs ((1)) "
                    "WHERE state IN ('preparing','running');"
                    "PRAGMA user_version=1;COMMIT;"
                )
                os.chmod(self.database, 0o600)
                _sync_directory(self.state)
            if connection.execute("PRAGMA user_version").fetchone()[0] != 1:
                raise LocalJobStateError("local job database version is invalid")
            if connection.execute("PRAGMA page_size").fetchone()[0] != 4096:
                raise LocalJobStateError("local job database page size is invalid")
            if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise LocalJobStateError("local job database integrity check failed")
            counts = connection.execute(
                "SELECT count(*), coalesce(sum(length(payload)),0),"
                "coalesce(sum(length(result)),0) FROM jobs"
            ).fetchone()
            if counts[0] > MAX_JOBS or counts[1] > MAX_JOBS * MAX_INPUT_BYTES:
                raise LocalJobStateError("local job database exceeds its retained-job capacity")
            if counts[2] > MAX_JOBS * MAX_ARTIFACT_BYTES:
                raise LocalJobStateError("local job database exceeds its artifact capacity")
            for row in connection.execute("SELECT * FROM jobs"):
                self._validate_row(row)
            return connection
        except (sqlite3.Error, OSError) as exc:
            if connection is not None:
                connection.close()
            raise LocalJobStateError("local job database is unavailable or invalid") from exc
        except Exception:
            if connection is not None:
                connection.close()
            raise

    @contextlib.contextmanager
    def _db(self, *, create: bool = False):
        connection = self._connect(create=create)
        try:
            yield connection
        except sqlite3.Error as exc:
            raise LocalJobStateError("local job database operation failed") from exc
        finally:
            if connection is not None:
                connection.close()

    @staticmethod
    def _issue(issue: int) -> None:
        if type(issue) is not int or not 0 < issue < 2**63:
            raise LocalJobStateError("local submission requires a positive Issue number")

    @staticmethod
    def _id(job_id: str) -> None:
        if not isinstance(job_id, str) or JOB_ID.fullmatch(job_id) is None:
            raise LocalJobStateError("local job id is invalid")

    @staticmethod
    def _provenance(payload: dict[str, Any]) -> dict[str, Any]:
        result = {
            key: payload[key]
            for key in ("worker", "run", "context", "num_ctx", "num_predict")
            if key in payload
        }
        if "sampling" in payload:
            try:
                result["sampling"] = sampling_options(payload["sampling"])
            except OllamaFailure:
                raise LocalJobStateError("local job sampling settings are invalid") from None
        if "think" in payload or "timeout_seconds" in payload:
            try:
                result.update(request_controls(payload))
            except OllamaFailure:
                raise LocalJobStateError(
                    "local job thinking or timeout settings are invalid"
                ) from None
        if len(_json(result)) > MAX_PROVENANCE_BYTES:
            raise LocalJobStateError("local job source provenance exceeds 16 KiB")
        return result

    def _validate_row(self, row: sqlite3.Row) -> None:
        """Fail closed before corrupted state can become a receipt, path or waitpid target."""
        try:
            self._id(row["job_id"])
            self._issue(row["issue"])
            if row["state"] not in STATES:
                raise ValueError
            if row["attempt_id"] is not None:
                self._id(row["attempt_id"])
            if row["state"] in {"preparing", "running"} and row["attempt_id"] is None:
                raise ValueError
            if row["pid"] is not None and (type(row["pid"]) is not int or row["pid"] <= 0):
                raise ValueError
            if not isinstance(row["payload"], bytes) or len(row["payload"]) > MAX_INPUT_BYTES:
                raise ValueError
            if hashlib.sha256(row["payload"]).hexdigest() != row["input_sha256"]:
                raise ValueError
            payload = json.loads(row["payload"])
            if not isinstance(payload, dict):
                raise TypeError
            self._provenance(payload)
            if not isinstance(row["acceptance"], bytes) or len(row["acceptance"]) > 4096:
                raise ValueError
            receipt = json.loads(row["acceptance"])
            expected = {
                "operation": "ollama-submit",
                "accepted": True,
                "job_id": row["job_id"],
                "accepted_at": row["created"],
                **{
                    key: payload[key]
                    for key in ("workspace", "github_repo", "head", "model", "digest")
                },
            }
            if receipt != expected:
                raise ValueError
            if row["worker_sha256"] is not None and (
                not isinstance(row["worker_sha256"], str)
                or re.fullmatch(r"[0-9a-f]{64}", row["worker_sha256"]) is None
            ):
                raise ValueError
            if row["state"] == "running" and row["worker_sha256"] is None:
                raise ValueError
            if row["result"] is not None and (
                not isinstance(row["result"], bytes)
                or len(row["result"]) > MAX_ARTIFACT_BYTES
                or hashlib.sha256(row["result"]).hexdigest() != row["result_sha256"]
            ):
                raise ValueError
            if row["state"] in {"completed", "failed", "unknown"} and row["result"] is None:
                raise ValueError
        except (TypeError, ValueError, KeyError, UnicodeError, RecursionError) as exc:
            raise LocalJobStateError("local job row or submission receipt is invalid") from exc

    def replay(self, issue: int) -> dict[str, Any] | None:
        self._issue(issue)
        with self._db() as db:
            if db is None:
                return None
            row = db.execute("SELECT acceptance FROM jobs WHERE issue=?", (issue,)).fetchone()
            if row is None:
                return None
            try:
                value = json.loads(row[0])
                if not isinstance(value, dict) or value.get("accepted") is not True:
                    raise ValueError
                self._id(value.get("job_id"))
                return value
            except (TypeError, ValueError) as exc:
                raise LocalJobStateError("local submission receipt is invalid") from exc

    def submit(self, issue: int, payload: dict[str, Any]) -> dict[str, Any]:
        self._issue(issue)
        replay = self.replay(issue)
        if replay is not None:
            return replay
        if not isinstance(payload, dict):
            raise LocalJobStateError("local job payload must be a JSON object")
        raw = _json(payload)
        if len(raw) > MAX_INPUT_BYTES:
            raise LocalJobStateError("local job input exceeds 64 KiB")
        self._provenance(payload)
        for field in ("workspace", "github_repo", "head", "model", "digest"):
            value = payload.get(field)
            if not isinstance(value, str) or not 1 <= len(value.encode()) <= 256:
                raise LocalJobStateError(f"local job {field} is invalid")
        created = int(time.time())
        job_id = uuid.uuid4().hex
        receipt = {
            "operation": "ollama-submit",
            "accepted": True,
            "job_id": job_id,
            "workspace": payload["workspace"],
            "github_repo": payload["github_repo"],
            "head": payload["head"],
            "model": payload["model"],
            "digest": payload["digest"],
            "accepted_at": created,
        }
        with self._db(create=True) as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT acceptance FROM jobs WHERE issue=?", (issue,)).fetchone()
            if old is not None:
                db.rollback()
                return json.loads(old[0])
            if db.execute("SELECT 1 FROM jobs WHERE state='unknown'").fetchone():
                raise LocalJobStateError("Ollama resource is blocked by an unknown attempt")
            if db.execute("SELECT count(*) FROM jobs").fetchone()[0] >= MAX_JOBS:
                raise LocalJobStateError(
                    "local retained-job capacity is full; no evidence was evicted"
                )
            pending = db.execute(
                "SELECT count(*) FROM jobs WHERE state IN ('queued','preparing','running')"
            ).fetchone()[0]
            if pending >= MAX_PENDING:
                raise LocalJobStateError("local queue capacity is full")
            db.execute(
                "INSERT INTO jobs(job_id,issue,state,created,payload,input_sha256,acceptance)"
                " VALUES (?,?,'queued',?,?,?,?)",
                (job_id, issue, created, raw, hashlib.sha256(raw).hexdigest(), _json(receipt)),
            )
            db.commit()
        return receipt

    def _summary(self, row: sqlite3.Row, *, detail: bool = False) -> dict[str, Any]:
        result = json.loads(row["acceptance"])
        result.update(
            state=row["state"],
            issue=row["issue"],
            attempt_id=row["attempt_id"],
            input_sha256=row["input_sha256"],
            artifact_available=row["result"] is not None,
            artifact_sha256=row["result_sha256"],
            artifact_bytes=len(row["result"]) if row["result"] is not None else 0,
            dispatched_at=row["dispatched"],
            finished_at=row["finished"],
        )
        result.pop("operation", None)
        if row["error"]:
            result["error"] = row["error"]
        if detail:
            result.update(self._provenance(json.loads(row["payload"])))
        return result

    def status(self, job_id: str | None = None) -> dict[str, Any]:
        if job_id is not None:
            self._id(job_id)
        with self._db() as db:
            counts = {state: 0 for state in sorted(STATES)}
            if db is not None:
                for row in db.execute("SELECT state,count(*) FROM jobs GROUP BY state"):
                    counts[row[0]] = row[1]
            result: dict[str, Any] = {
                "operation": "ollama-job-status",
                "resource": "blocked"
                if counts["unknown"]
                else ("busy" if counts["running"] or counts["preparing"] else "idle"),
                "counts": counts,
                "limits": {
                    "retained_jobs": MAX_JOBS,
                    "pending_jobs": MAX_PENDING,
                    "input_bytes": MAX_INPUT_BYTES,
                    "artifact_bytes": MAX_ARTIFACT_BYTES,
                    "database_bytes": MAX_DATABASE_BYTES,
                    "artifact_chunk_bytes": ARTIFACT_CHUNK_BYTES,
                    "provenance_bytes": MAX_PROVENANCE_BYTES,
                },
                "retention": "retain all accepted jobs and artifacts; refuse new work at capacity",
            }
            if counts["unknown"]:
                result["blocker"] = (
                    "An uncertain local attempt requires explicit operator recovery."
                )
            if job_id is not None:
                row = (
                    None
                    if db is None
                    else db.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
                )
                if row is None:
                    raise LocalJobStateError("local job was not found")
                result["job"] = self._summary(row, detail=True)
            else:
                rows = (
                    []
                    if db is None
                    else db.execute(
                        "SELECT * FROM jobs ORDER BY created DESC,rowid DESC LIMIT 20"
                    ).fetchall()
                )
                result["jobs"] = [self._summary(row) for row in rows]
                result["returned_jobs"] = len(rows)
                result["total_jobs"] = sum(counts.values())
            return result

    def artifact(self, job_id: str, offset: int = 0) -> dict[str, Any]:
        self._id(job_id)
        if type(offset) is not int or offset < 0:
            raise LocalJobStateError("artifact offset must be a nonnegative byte offset")
        with self._db() as db:
            row = (
                None
                if db is None
                else db.execute(
                    "SELECT result,result_sha256,state FROM jobs WHERE job_id=?", (job_id,)
                ).fetchone()
            )
            if row is None or row[0] is None:
                raise LocalJobStateError("local artifact is not available")
            raw = bytes(row[0])
            if len(raw) > MAX_ARTIFACT_BYTES or hashlib.sha256(raw).hexdigest() != row[1]:
                raise LocalJobStateError("local artifact integrity check failed")
            if offset > len(raw) or (offset < len(raw) and raw[offset] & 0xC0 == 0x80):
                raise LocalJobStateError("artifact offset is outside a UTF-8 byte boundary")
            end = min(offset + ARTIFACT_CHUNK_BYTES, len(raw))
            while end < len(raw) and raw[end] & 0xC0 == 0x80:
                end -= 1
            try:
                content = raw[offset:end].decode("utf-8")
            except UnicodeError as exc:
                raise LocalJobStateError("local artifact is not UTF-8") from exc
            return {
                "operation": "ollama-artifact",
                "job_id": job_id,
                "state": row[2],
                "sha256": row[1],
                "bytes": len(raw),
                "offset": offset,
                "next_offset": end,
                "complete": end == len(raw),
                "text": content,
            }

    def _worker_source(self) -> bytes:
        # A manual edit or an interrupted write cannot become executable worker code.
        raw = git(self.repo, "show", "HEAD:scripts/lbfast_ollama_worker.py").stdout.encode("utf-8")
        if not raw or len(raw) > MAX_WORKER_BYTES:
            raise LocalJobStateError("committed Ollama worker exceeds its size limit")
        return raw

    def _slot_lock(self) -> int | None:
        try:
            fd = os.open(self.slot, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != 0:
                os.close(fd)
                raise LocalJobStateError("local worker slot lock is invalid")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                return None
            return fd
        except OSError as exc:
            raise LocalJobStateError("local worker slot lock is unavailable") from exc

    @staticmethod
    def _finish(
        db: sqlite3.Connection, job_id: str, outcome: str, raw: bytes, error: str | None
    ) -> None:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "UPDATE jobs SET state=?,result=?,result_sha256=?,finished=?,error=? WHERE job_id=?",
            (outcome, raw, hashlib.sha256(raw).hexdigest(), int(time.time()), error, job_id),
        )
        db.commit()

    def _failure(
        self, db: sqlite3.Connection, row: sqlite3.Row, kind: str, *, unknown: bool
    ) -> None:
        outcome = "unknown" if unknown else "failed"
        raw = _json(
            {
                "version": 1,
                "job_id": row["job_id"],
                "attempt_id": row["attempt_id"],
                "outcome": outcome,
                "certainty": "unknown" if unknown else "not_dispatched",
                "input_sha256": row["input_sha256"],
                "worker_sha256": row["worker_sha256"],
                "error": kind,
                "response": {},
            }
        )
        self._finish(db, row["job_id"], outcome, raw, kind)

    def _reconcile(self, db: sqlite3.Connection, row: sqlite3.Row) -> None:
        if row["state"] == "preparing":
            self._failure(db, row, "worker_preparation_interrupted", unknown=False)
            return
        attempt = self.state / "attempts" / row["attempt_id"]
        try:
            _directory(attempt)
            raw = _read_file(attempt / "result.json", MAX_ARTIFACT_BYTES)
            result = json.loads(raw)
            if not isinstance(result, dict) or any(
                result.get(key) != expected
                for key, expected in {
                    "version": 1,
                    "job_id": row["job_id"],
                    "attempt_id": row["attempt_id"],
                    "input_sha256": row["input_sha256"],
                    "worker_sha256": row["worker_sha256"],
                }.items()
            ):
                raise ValueError("result identity mismatch")
            if type(result.get("version")) is not int:
                raise ValueError("result version is invalid")
            outcome = result.get("outcome")
            if (outcome, result.get("certainty")) not in {
                ("completed", "complete"),
                ("failed", "not_dispatched"),
                ("failed", "complete"),
                ("unknown", "unknown"),
            } or not isinstance(result.get("response"), dict):
                raise ValueError("result outcome is invalid")
            response = result["response"]
            if (
                response.get("certainty") != result["certainty"]
                or type(response.get("ok")) is not bool
            ):
                raise ValueError("result response certainty is invalid")
            if outcome == "completed":
                payload = json.loads(row["payload"])
                content = response.get("content")
                if ("think" in payload or "timeout_seconds" in payload) and _json(
                    response.get("request_controls")
                ) != _json(request_controls(payload)):
                    raise ValueError("completed response thinking or timeout evidence is invalid")
                # Old snapshots had no sampling field or request-options evidence.
                # Only completed new jobs must prove the options frozen at admission.
                if "sampling" in payload and _json(response.get("request_options")) != _json(
                    {
                        "num_ctx": payload.get("num_ctx"),
                        "num_predict": payload.get("num_predict"),
                        **sampling_options(payload["sampling"]),
                    }
                ):
                    raise ValueError("completed response sampling evidence is invalid")
                if (
                    response["ok"] is not True
                    or not isinstance(content, str)
                    or not content.strip()
                    or response.get("content_sha256")
                    != hashlib.sha256(content.encode()).hexdigest()
                    or response.get("model") != payload["model"]
                    or response.get("returned_model") != payload["model"]
                    or response.get("digest") != payload["digest"]
                    or response.get("digest_checked_before_and_after") is not True
                ):
                    raise ValueError("completed response evidence is invalid")
            elif response["ok"] is not False:
                raise ValueError("failed response is contradictory")
            # Canonical encoding rejects NaN and malformed strings, while the artifact
            # digest identifies exactly the durable worker bytes we actually received.
            _json(result)
            error = (
                "worker_outcome_unknown"
                if outcome == "unknown"
                else ("worker_reported_failure" if outcome == "failed" else None)
            )
        except (LocalJobStateError, ValueError, TypeError, UnicodeError):
            self._failure(db, row, "worker_lost_or_result_invalid", unknown=True)
            return
        self._finish(db, row["job_id"], outcome, raw, error)

    def tick(self) -> None:
        """Reconcile or start at most one attempt without waiting for inference."""
        with self._db() as db:
            if db is None:
                return
            for row in db.execute("SELECT pid FROM jobs WHERE pid IS NOT NULL"):
                try:
                    os.waitpid(row[0], os.WNOHANG)
                except ChildProcessError:
                    pass
            slot_fd = self._slot_lock()
            if slot_fd is None:
                return  # The adopted child still owns this resource across daemon reload.
            try:
                active = db.execute(
                    "SELECT * FROM jobs WHERE state IN ('preparing','running')"
                ).fetchone()
                if active is not None:
                    self._reconcile(db, active)
                    return
                if db.execute("SELECT 1 FROM jobs WHERE state='unknown'").fetchone():
                    return
                row = db.execute(
                    "SELECT * FROM jobs WHERE state='queued' ORDER BY created,rowid LIMIT 1"
                ).fetchone()
                if row is None:
                    return
                attempt_id = uuid.uuid4().hex
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "UPDATE jobs SET state='preparing',attempt_id=? WHERE job_id=? AND state='queued'",
                    (attempt_id, row["job_id"]),
                )
                db.commit()
                row = db.execute("SELECT * FROM jobs WHERE job_id=?", (row["job_id"],)).fetchone()
                try:
                    source = self._worker_source()
                    worker_sha = hashlib.sha256(source).hexdigest()
                    worker = self.state / "workers" / f"{worker_sha}.py"
                    if worker.exists() or worker.is_symlink():
                        if _read_file(worker, MAX_WORKER_BYTES) != source:
                            raise LocalJobStateError("immutable worker snapshot changed")
                    else:
                        _new_file(worker, source)
                    attempt = self.state / "attempts" / attempt_id
                    _directory(attempt, create=True)
                    _sync_directory(attempt.parent)
                    payload = json.loads(row["payload"])
                    if hashlib.sha256(_json(payload)).hexdigest() != row["input_sha256"]:
                        raise LocalJobStateError("local input integrity check failed")
                    envelope = _json(
                        {
                            "version": 1,
                            "job_id": row["job_id"],
                            "attempt_id": attempt_id,
                            "input_sha256": row["input_sha256"],
                            "worker_sha256": worker_sha,
                            "payload": payload,
                        }
                    )
                    _new_file(attempt / "input.json", envelope)
                except (AgentError, OSError, TypeError, ValueError, UnicodeError, RecursionError):
                    self._failure(db, row, "worker_preparation_failed", unknown=False)
                    return
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "UPDATE jobs SET state='running',worker_sha256=?,dispatched=? WHERE job_id=?",
                    (worker_sha, int(time.time()), row["job_id"]),
                )
                db.commit()
                try:
                    process = subprocess.Popen(
                        [
                            sys.executable,
                            "-I",
                            str(worker),
                            "--input",
                            str(attempt / "input.json"),
                            "--output",
                            str(attempt / "result.json"),
                            "--lock-fd",
                            str(slot_fd),
                        ],
                        cwd=self.state,
                        env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        close_fds=True,
                        pass_fds=(slot_fd,),
                        start_new_session=True,
                    )
                except (OSError, ValueError, subprocess.SubprocessError):
                    current = db.execute(
                        "SELECT * FROM jobs WHERE job_id=?", (row["job_id"],)
                    ).fetchone()
                    self._failure(db, current, "worker_launch_uncertain", unknown=True)
                    return
                # Failure recording a PID cannot erase a successfully dispatched
                # child's result. Its inherited lock and durable attempt suffice
                # for adoption even when this optional diagnostic update fails.
                db.execute("UPDATE jobs SET pid=? WHERE job_id=?", (process.pid, row["job_id"]))
            finally:
                # Never LOCK_UN here: the child inherited this same open-file
                # description and must retain its lock when the parent closes.
                os.close(slot_fd)
