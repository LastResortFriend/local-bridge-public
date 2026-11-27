"""Offline native-role scheduling and write-ahead action identity (N1 foundation).

This module opens no files, calls no provider and executes no workspace operation.
A future single-controller adapter must supply an exclusively owned, durable SQLite
connection, the existing spending ledger, workspace claims and validated tools.
New state starts paused. Reopening state NEVER implies replaying an action.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

ROLES = {
    "planner": "local-bridge",
    "builder-a": "local-bridge-builder-a",
    "builder-b": "local-bridge-builder-b",
    "builder-c": "local-bridge-builder-c",
    "bottlenecks": "local-bridge-bottlenecks",
}
KINDS = frozenset({"consult", "read", "test", "write", "review"})
RESULTS = frozenset({"completed", "refused", "unknown"})
SHA256 = re.compile(r"[0-9a-f]{64}")
EVIDENCE = re.compile(r"[a-z][a-z0-9_.:-]{0,127}")
MAX_CALLS = 3
MAX_STEPS = 24
MAX_HISTORY = 10000
SCHEMA = """
CREATE TABLE native_meta (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    version INTEGER NOT NULL CHECK(version=1),
    paused INTEGER NOT NULL CHECK(paused IN (0,1)),
    clock INTEGER NOT NULL CHECK(clock>=0)
);
INSERT INTO native_meta VALUES(1,1,1,0);
CREATE TABLE native_roles (
    role TEXT PRIMARY KEY, workspace TEXT NOT NULL UNIQUE,
    ordinal INTEGER NOT NULL UNIQUE, next_due INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE native_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    role TEXT NOT NULL REFERENCES native_roles(role),
    state TEXT NOT NULL CHECK(state IN ('active','blocked','completed','no_work')),
    started INTEGER NOT NULL, finished INTEGER,
    calls INTEGER NOT NULL DEFAULT 0 CHECK(calls BETWEEN 0 AND 3),
    steps INTEGER NOT NULL DEFAULT 0 CHECK(steps BETWEEN 0 AND 24)
);
CREATE UNIQUE INDEX native_one_live_role ON native_runs(role)
    WHERE state IN ('active','blocked');
CREATE TABLE native_actions (
    run_id INTEGER NOT NULL REFERENCES native_runs(id),
    step INTEGER NOT NULL,
    kind TEXT NOT NULL,
    digest TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('prepared','dispatched','completed','refused','unknown')),
    evidence TEXT,
    PRIMARY KEY(run_id,step)
);
"""


class NativeStateError(ValueError):
    """Fixed, credential-free local state refusal."""


def integer(value: Any, low: int, high: int, label: str) -> int:
    if type(value) is not int or not low <= value <= high:
        raise NativeStateError(f"invalid native {label}")
    return value


class NativeState:
    """Durable scheduler bookkeeping, NOT provider or workspace authorization.

    The owner supplies a dedicated connection in autocommit mode. File ownership,
    singleton process admission, recovery reconciliation, history archival and the
    API/executor adapters belong to the later runtime integration, not this core.
    """

    def __init__(self, connection: sqlite3.Connection, *, cooldown: int = 60, capacity: int = 3):
        self.cooldown = integer(cooldown, 1, 86400, "cooldown")
        self.capacity = integer(capacity, 1, 5, "capacity")
        self.db = connection
        if self.db.in_transaction or self.db.isolation_level is not None:
            raise NativeStateError("native connection must be dedicated and autocommit")
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA busy_timeout=1000")
        tables = {
            row[0]
            for row in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")
            if not row[0].startswith("sqlite_")
        }
        expected = {"native_meta", "native_roles", "native_runs", "native_actions"}
        if not tables:
            # One transaction: partial schema creation must not become usable state.
            try:
                self.db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
                self.db.executemany(
                    "INSERT INTO native_roles(role,workspace,ordinal) VALUES(?,?,?)",
                    [(role, workspace, n) for n, (role, workspace) in enumerate(ROLES.items())],
                )
                self.db.execute("COMMIT")
            except sqlite3.Error:
                if self.db.in_transaction:
                    self.db.execute("ROLLBACK")
                raise NativeStateError("native schema initialization failed") from None
        elif tables != expected:
            raise NativeStateError("unrecognized native state schema")
        try:
            rows = self.db.execute(
                "SELECT role,workspace,ordinal FROM native_roles ORDER BY ordinal"
            ).fetchall()
            if [tuple(row) for row in rows] != [
                (role, workspace, n) for n, (role, workspace) in enumerate(ROLES.items())
            ]:
                raise NativeStateError("native role identity mismatch")
            metadata = self.db.execute("SELECT * FROM native_meta").fetchall()
            if len(metadata) != 1 or metadata[0]["version"] != 1:
                raise NativeStateError("unrecognized native state version")
        except sqlite3.Error:
            raise NativeStateError("invalid native state schema") from None

    @contextmanager
    def transaction(self, now: int) -> Iterator[None]:
        integer(now, 0, 2**53 - 1, "clock")
        try:
            self.db.execute("BEGIN IMMEDIATE")
            previous = self.db.execute("SELECT clock FROM native_meta").fetchone()[0]
            if now < previous:
                raise NativeStateError("native clock moved backwards")
            self.db.execute("UPDATE native_meta SET clock=?", (now,))
            yield
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    def pause(self, *, now: int) -> None:
        with self.transaction(now):
            self.db.execute("UPDATE native_meta SET paused=1")

    def resume(self, *, now: int) -> None:
        """Trusted operator action; MUST NOT be exposed as a model tool."""
        with self.transaction(now):
            self.db.execute("UPDATE native_meta SET paused=0")

    def start_next(self, *, now: int) -> dict[str, Any] | None:
        """Admit one due role; do not enqueue a burst of missed historical runs."""
        with self.transaction(now):
            if self.db.execute("SELECT paused FROM native_meta").fetchone()[0]:
                return None
            active = self.db.execute(
                "SELECT count(*) FROM native_runs WHERE state='active'"
            ).fetchone()[0]
            if active >= self.capacity:
                return None
            if self.db.execute("SELECT count(*) FROM native_runs").fetchone()[0] >= MAX_HISTORY:
                raise NativeStateError("native history requires archival before more runs")
            row = self.db.execute(
                "SELECT role,workspace FROM native_roles r WHERE next_due<=? "
                "AND NOT EXISTS(SELECT 1 FROM native_runs n WHERE n.role=r.role "
                "AND n.state IN ('active','blocked')) ORDER BY next_due,ordinal LIMIT 1",
                (now,),
            ).fetchone()
            if row is None:
                return None
            cursor = self.db.execute(
                "INSERT INTO native_runs(role,state,started) VALUES(?,'active',?)",
                (row["role"], now),
            )
            self.db.execute(
                "UPDATE native_roles SET next_due=? WHERE role=?",
                (now + self.cooldown, row["role"]),
            )
            return {"run_id": cursor.lastrowid, "role": row["role"], "workspace": row["workspace"]}

    def _active(self, run_id: int) -> sqlite3.Row:
        integer(run_id, 1, 2**63 - 1, "run identity")
        row = self.db.execute("SELECT * FROM native_runs WHERE id=?", (run_id,)).fetchone()
        if row is None or row["state"] != "active":
            raise NativeStateError("native run is not active")
        return row

    def prepare(self, run_id: int, *, kind: str, digest: str, now: int) -> int:
        """Persist one action identity before dispatch, never a prompt/key/payload.

        This reserves only a local action slot. A consult must ALSO reserve through
        the existing shared monetary ledger before any provider request is sent.
        """
        if not isinstance(kind, str) or kind not in KINDS:
            raise NativeStateError("unsupported native action")
        if not isinstance(digest, str) or SHA256.fullmatch(digest) is None:
            raise NativeStateError("invalid native action digest")
        with self.transaction(now):
            if self.db.execute("SELECT paused FROM native_meta").fetchone()[0]:
                raise NativeStateError("native controller is paused")
            run = self._active(run_id)
            pending = self.db.execute(
                "SELECT 1 FROM native_actions WHERE run_id=? "
                "AND state IN ('prepared','dispatched','unknown')",
                (run_id,),
            ).fetchone()
            if pending:
                raise NativeStateError("original native action needs reconciliation")
            if run["steps"] >= MAX_STEPS or (kind == "consult" and run["calls"] >= MAX_CALLS):
                raise NativeStateError("native run action allowance exhausted")
            step = run["steps"] + 1
            self.db.execute(
                "INSERT INTO native_actions VALUES(?,?,?,?,'prepared',NULL)",
                (run_id, step, kind, digest),
            )
            self.db.execute(
                "UPDATE native_runs SET steps=?,calls=calls+? WHERE id=?",
                (step, int(kind == "consult"), run_id),
            )
            return step

    def mark_dispatched(self, run_id: int, step: int, *, now: int) -> None:
        """Call immediately BEFORE the external effect; a crash is conservative."""
        integer(step, 1, MAX_STEPS, "action step")
        with self.transaction(now):
            self._active(run_id)
            if self.db.execute("SELECT paused FROM native_meta").fetchone()[0]:
                raise NativeStateError("native controller is paused")
            changed = self.db.execute(
                "UPDATE native_actions SET state='dispatched' WHERE run_id=? AND step=? "
                "AND state='prepared'",
                (run_id, step),
            ).rowcount
            if changed != 1:
                raise NativeStateError("native action cannot be dispatched twice")

    def settle(self, run_id: int, step: int, *, outcome: str, evidence: str, now: int) -> None:
        """Record a validated adapter result, not a model's claim of execution."""
        integer(run_id, 1, 2**63 - 1, "run identity")
        integer(step, 1, MAX_STEPS, "action step")
        if not isinstance(outcome, str) or outcome not in RESULTS:
            raise NativeStateError("invalid native action outcome")
        if not isinstance(evidence, str) or EVIDENCE.fullmatch(evidence) is None:
            raise NativeStateError("invalid native evidence reference")
        with self.transaction(now):
            action = self.db.execute(
                "SELECT state,evidence FROM native_actions WHERE run_id=? AND step=?",
                (run_id, step),
            ).fetchone()
            if action and action["state"] == outcome and action["evidence"] == evidence:
                return  # Saved terminal result may be replayed without another effect.
            if action is None or action["state"] != "dispatched":
                raise NativeStateError("native action result conflicts with original state")
            self.db.execute(
                "UPDATE native_actions SET state=?,evidence=? WHERE run_id=? AND step=?",
                (outcome, evidence, run_id, step),
            )
            if outcome == "unknown":
                self.db.execute("UPDATE native_runs SET state='blocked' WHERE id=?", (run_id,))

    def finish(self, run_id: int, *, no_work: bool = False, now: int) -> None:
        if type(no_work) is not bool:
            raise NativeStateError("invalid native no-work flag")
        with self.transaction(now):
            run = self._active(run_id)
            if self.db.execute(
                "SELECT 1 FROM native_actions WHERE run_id=? "
                "AND state IN ('prepared','dispatched','unknown')",
                (run_id,),
            ).fetchone():
                raise NativeStateError("original native action needs reconciliation")
            self.db.execute(
                "UPDATE native_runs SET state=?,finished=? WHERE id=?",
                ("no_work" if no_work else "completed", now, run_id),
            )
            self.db.execute(
                "UPDATE native_roles SET next_due=? WHERE role=?",
                (now + self.cooldown, run["role"]),
            )

    def recover_interrupted(self, *, now: int) -> int:
        """Exclusive startup only: freeze original identities, never retry effects.

        Later reconciliation must consult original executor/provider receipts.
        This foundation intentionally supplies no model-accessible unblock tool.
        """
        with self.transaction(now):
            self.db.execute(
                "UPDATE native_actions SET state='unknown',evidence='restart:unresolved' "
                "WHERE state IN ('prepared','dispatched')"
            )
            return self.db.execute(
                "UPDATE native_runs SET state='blocked' WHERE state='active'"
            ).rowcount

    def snapshot(self) -> dict[str, Any]:
        """Small observation; no source, credentials, claims or provider reasoning."""
        meta = dict(self.db.execute("SELECT * FROM native_meta").fetchone())
        return {
            "version": meta["version"],
            "paused": bool(meta["paused"]),
            "clock": meta["clock"],
            "runs": [
                dict(row)
                for row in self.db.execute(
                    "SELECT id,role,state,started,finished,calls,steps FROM native_runs ORDER BY id DESC LIMIT 20"
                )
            ],
            "roles": [
                dict(row)
                for row in self.db.execute(
                    "SELECT role,workspace,next_due FROM native_roles ORDER BY ordinal"
                )
            ],
        }
