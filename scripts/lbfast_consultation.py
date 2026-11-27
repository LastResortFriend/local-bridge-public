"""Issue-bound advisory calls with conservative, durable spending accounting.

One serial LBFAST daemon owns this state. A durable reservation precedes network
access. An interrupted call is never automatically sent again, even if its
original Issue body changed. Accounting is an estimate, not a provider invoice.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import os
import re
import stat
import tempfile
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from scripts.lbfast_base import AgentError
from scripts.lbfast_consultation_async import (
    MAX_ACTIVE_JOBS,
    dispatch_consultation,
    poll_consultation,
)

STATE_NAME = "lbfast-advisor-state.json"
MAX_STATE_BYTES = 8 * 1024 * 1024
MAX_RECEIPTS = 100
# Retain both UTC days at the largest supported daily call allowance.
MAX_RUNS = 800
MAX_REPLY_BYTES = 48 * 1024
IDENTIFIER = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
ISSUE = re.compile(r"^[1-9][0-9]{0,18}$")
DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class ConsultationStateError(AgentError):
    """Advisor accounting must be repaired before another paid call."""


def _money(value: Any) -> Decimal:
    try:
        if not isinstance(value, str) or len(value) > 40:
            raise ValueError
        amount = Decimal(value)
        if not amount.is_finite() or not 0 <= amount <= 1_000_000:
            raise ValueError
        return amount
    except (InvalidOperation, ValueError):
        raise ConsultationStateError("invalid advisor accounting amount") from None


def _encoded(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()


def _valid_day(value: Any) -> bool:
    if not isinstance(value, str) or DAY.fullmatch(value) is None:
        return False
    try:
        return dt.date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _validate_state(state: Any) -> None:
    if (
        not isinstance(state, dict)
        or state.keys() != {"version", "day", "calls", "accounted_usd", "runs", "receipts"}
        or type(state["version"]) is not int
        or state["version"] != 1
        or not _valid_day(state["day"])
        or type(state["calls"]) is not int
        or not 0 <= state["calls"] <= 100_000
        or not isinstance(state["runs"], dict)
        or len(state["runs"]) > MAX_RUNS
        or not isinstance(state["receipts"], dict)
        or len(state["receipts"]) > MAX_RECEIPTS
    ):
        raise ConsultationStateError("invalid advisor accounting state")
    _money(state["accounted_usd"])
    for key, run in state["runs"].items():
        if (
            not isinstance(key, str)
            or len(key) > 200
            or not isinstance(run, dict)
            or run.keys() != {"day", "calls", "accounted_usd"}
            or not _valid_day(run["day"])
            or type(run["calls"]) is not int
            or not 0 <= run["calls"] <= 100_000
        ):
            raise ConsultationStateError("invalid advisor run accounting")
        _money(run["accounted_usd"])
    for number, receipt in state["receipts"].items():
        if (
            not isinstance(number, str)
            or not ISSUE.fullmatch(number)
            or int(number) > 2**63 - 1
            or not isinstance(receipt, dict)
            or receipt.keys() != {"day", "run_key", "reservation_usd", "phase", "reply"}
            or not _valid_day(receipt["day"])
            or not isinstance(receipt["run_key"], str)
            or len(receipt["run_key"]) > 200
            or not isinstance(receipt["phase"], str)
            or receipt["phase"] not in {"reserved", "finished"}
            or not isinstance(receipt["reply"], dict)
            or receipt["reply"].get("operation") != "consult"
            or receipt["reply"].get("advisory") is not True
            or type(receipt["reply"].get("ok")) is not bool
            or len(_encoded(receipt["reply"])) > MAX_REPLY_BYTES
        ):
            raise ConsultationStateError("invalid advisor receipt")
        _money(receipt["reservation_usd"])
    if len(_encoded(state)) > MAX_STATE_BYTES:
        raise ConsultationStateError("advisor state exceeds storage budget")


def _bounded_reply(reply: dict[str, Any]) -> dict[str, Any]:
    reply = copy.deepcopy(reply)
    if len(_encoded(reply)) <= MAX_REPLY_BYTES:
        return reply
    original = reply.pop("text", "")
    reply["text_truncated"] = True
    if reply.get("outcome") == "completed":
        reply.update(ok=False, outcome="incomplete")
    if len(_encoded(reply)) > MAX_REPLY_BYTES:
        raise AgentError("advisor result metadata exceeds transport budget")
    low, high = 0, len(original)
    while low < high:
        middle = (low + high + 1) // 2
        reply["text"] = original[:middle]
        if len(_encoded(reply)) <= MAX_REPLY_BYTES:
            low = middle
        else:
            high = middle - 1
    reply["text"] = original[:low]
    return reply


class ConsultationMixin:
    def load_consultation_config(self) -> dict[str, Any]:
        from scripts.lbfast_advisor import load_advisor_config

        path = self.repo / "config/advisors.json"
        if not path.parent.resolve().is_relative_to(self.repo):
            raise AgentError("advisor configuration directory escapes control checkout")
        return load_advisor_config(path)

    def consultation_day(self) -> str:
        return dt.datetime.now(dt.UTC).date().isoformat()

    def _advisor_directory(self) -> int:
        try:
            return os.open(self.repo / ".git", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as exc:
            raise ConsultationStateError("cannot open advisor control Git directory") from exc

    def load_consultation_state(self) -> dict[str, Any]:
        directory = self._advisor_directory()
        try:
            # A visible replacement is not yet a durable accounting outcome.
            # Retry the directory boundary before replaying or trusting absence.
            os.fsync(directory)
            try:
                descriptor = os.open(
                    STATE_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
                )
            except FileNotFoundError:
                return {
                    "version": 1,
                    "day": self.consultation_day(),
                    "calls": 0,
                    "accounted_usd": "0",
                    "runs": {},
                    "receipts": {},
                }
            try:
                info = os.fstat(descriptor)
                if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_STATE_BYTES:
                    raise ConsultationStateError("advisor state must be a bounded regular file")
                with os.fdopen(descriptor, "rb", closefd=False) as handle:
                    raw = handle.read(MAX_STATE_BYTES + 1)
            finally:
                os.close(descriptor)
            if len(raw) > MAX_STATE_BYTES:
                raise ConsultationStateError("advisor state exceeds read budget")
            state = json.loads(raw)
            _validate_state(state)
            return state
        except (OSError, ValueError, RecursionError) as exc:
            raise ConsultationStateError("cannot read advisor accounting state") from exc
        finally:
            os.close(directory)

    def save_consultation_state(self, state: dict[str, Any]) -> None:
        _validate_state(state)
        directory = self._advisor_directory()
        temporary: str | None = None
        try:
            try:
                info = os.stat(STATE_NAME, dir_fd=directory, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode):
                    raise ConsultationStateError("advisor state must remain a regular file")
            except FileNotFoundError:
                pass
            descriptor, temporary = tempfile.mkstemp(
                prefix="lbfast-advisor-", dir=self.repo / ".git"
            )
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(_encoded(state))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, STATE_NAME, dst_dir_fd=directory)
            temporary = None
            os.fsync(directory)
        except OSError as exc:
            raise ConsultationStateError("cannot durably save advisor accounting") from exc
        finally:
            if temporary is not None:
                Path(temporary).unlink(missing_ok=True)
            os.close(directory)

    @staticmethod
    def _consultation_key(number: int) -> str:
        if type(number) is not int or not 0 < number <= 2**63 - 1:
            raise AgentError("advisor Issue number must be a positive integer")
        return str(number)

    def _consultation_job_map(self) -> dict[int, Any]:
        jobs = getattr(self, "_consultation_jobs", None)
        if jobs is None:
            self._consultation_jobs = jobs = {}
        return jobs

    def consultation_job_active(self, number: int) -> bool:
        return number in self._consultation_job_map()

    def consultation_tick(self) -> None:
        """Settle completed provider children; only this parent mutates the ledger."""
        jobs = self._consultation_job_map()
        for number, job in list(jobs.items()):
            try:
                result = poll_consultation(job)
                if result is None:
                    continue
                self._settle_consultation(number, result)
            except Exception as exc:  # noqa: BLE001 -- preserve for same-Issue recovery
                self.observe("error", "consultation_settlement", exc)
                continue
            jobs.pop(number, None)

    def pending_consultation_result(self, number: int) -> dict[str, Any] | None:
        if self.consultation_job_active(number):
            return None
        receipt = self.load_consultation_state()["receipts"].get(self._consultation_key(number))
        if receipt is None:
            return None
        # A reservation may have reached the provider. Never resend on restart.
        return {**copy.deepcopy(receipt["reply"]), "replayed": True}

    def acknowledge_consultation(self, number: int) -> None:
        state = self.load_consultation_state()
        if state["receipts"].pop(self._consultation_key(number), None) is not None:
            self.save_consultation_state(state)

    def publish_pending_consultation(self, number: int, completed: bool) -> bool:
        reply = self.pending_consultation_result(number)
        if reply is None:
            return False
        if not completed:
            self.publish_result(number, {"issue": number, **reply})
        self.acknowledge_consultation(number)
        self.close_observed(number)
        return True

    def _reserve_consultation(
        self, number: int, identity: dict[str, Any], amount: str, limits: dict[str, Any]
    ) -> None:
        state = self.load_consultation_state()
        key = self._consultation_key(number)
        if key in state["receipts"]:
            raise AgentError("advisor Issue already has a saved outcome")
        day = self.consultation_day()
        if day < state["day"]:
            raise ConsultationStateError("advisor accounting clock moved backwards")
        if day > state["day"]:
            previous = (dt.date.fromisoformat(day) - dt.timedelta(days=1)).isoformat()
            state.update(day=day, calls=0, accounted_usd="0")
            # Keep one invocation's allowance across midnight. Scheduled runs
            # are bounded to 50 minutes and must use a new ID each invocation.
            state["runs"] = {
                key: value for key, value in state["runs"].items() if value["day"] >= previous
            }
        if len(state["receipts"]) >= MAX_RECEIPTS:
            raise AgentError("publish pending advisor outcomes before more consultations")
        run_key = f"{identity['workspace']}/{identity['worker']}/{identity['run']}"
        if run_key not in state["runs"] and len(state["runs"]) >= MAX_RUNS:
            raise AgentError("advisor daily run accounting limit reached")
        run = state["runs"].setdefault(run_key, {"day": day, "calls": 0, "accounted_usd": "0"})
        reservation = _money(amount)
        if (
            reservation > _money(limits["max_call_usd"])
            or state["calls"] >= limits["max_calls_per_day"]
            or run["calls"] >= limits["max_calls_per_run"]
            or _money(state["accounted_usd"]) + reservation > _money(limits["max_day_usd"])
            or _money(run["accounted_usd"]) + reservation > _money(limits["max_run_usd"])
        ):
            raise AgentError("advisor call or spending budget would be exceeded")
        run["calls"] += 1
        run["accounted_usd"] = str(_money(run["accounted_usd"]) + reservation)
        state["calls"] += 1
        state["accounted_usd"] = str(_money(state["accounted_usd"]) + reservation)
        reply = _bounded_reply(
            {
                **identity,
                "ok": False,
                "outcome": "unknown",
                "error": "Consultation outcome is unknown; do not retry with another Issue.",
                "usage_complete": False,
                "usage": None,
                "estimated_cost_usd": None,
                "accounted_usd": amount,
            }
        )
        state["receipts"][key] = {
            "day": day,
            "run_key": run_key,
            "reservation_usd": amount,
            "phase": "reserved",
            "reply": reply,
        }
        # No provider invocation occurs until this durable operation returns.
        self.save_consultation_state(state)

    def _settle_consultation(self, number: int, result: dict[str, Any]) -> dict[str, Any]:
        state = self.load_consultation_state()
        receipt = state["receipts"][self._consultation_key(number)]
        if receipt["phase"] == "finished":
            return copy.deepcopy(receipt["reply"])
        reserve = _money(receipt["reservation_usd"])
        actual = result.get("estimated_cost_usd")
        charge = reserve
        if result.get("usage_complete") is True and actual is not None:
            charge = _money(actual)
            if charge > reserve:
                # Keep the higher accounting and let subsequent budget gates stop calls.
                result = {**result, "reservation_exceeded": True}
        if receipt["day"] == state["day"]:
            adjustment = charge - reserve
            state["accounted_usd"] = str(_money(state["accounted_usd"]) + adjustment)
            run = state["runs"][receipt["run_key"]]
            run["accounted_usd"] = str(_money(run["accounted_usd"]) + adjustment)
        reply = _bounded_reply({**receipt["reply"], **result, "accounted_usd": str(charge)})
        if result.get("ok") is True:
            reply.pop("error", None)
        receipt.update(phase="finished", reply=reply)
        self.save_consultation_state(state)
        return reply

    def consultation_command(
        self, request: dict[str, Any], number: int, workspace: Any, target: Any
    ) -> dict[str, Any]:
        from scripts.lbfast_advisor import (
            load_api_key,
            prepare_consultation,
        )

        if self.consultation_job_active(number):
            return {"operation": "consult", "consultation_dispatched": True}
        saved = self.pending_consultation_result(number)
        if saved is not None:
            return saved
        if len(self._consultation_job_map()) >= MAX_ACTIVE_JOBS:
            raise AgentError("background consultation capacity reached")
        for name in ("worker", "run"):
            if not isinstance(request.get(name), str) or not IDENTIFIER.fullmatch(request[name]):
                raise AgentError(f"consult {name} must be a bounded worker/run identifier")
        config = self.load_consultation_config()
        if config["enabled"] is not True:
            raise AgentError("DeepSeek consultations are disabled in config/advisors.json")
        api_key = load_api_key()
        # Read immutable tracked blobs. No sync, checkout mutation or lease acquisition.
        target.require_branch()
        prepared = prepare_consultation(target.repo, request, config)
        identity = {
            "operation": "consult",
            "advisory": True,
            "workspace": workspace.name,
            "github_repo": workspace.github_repo,
            "worker": request["worker"],
            "run": request["run"],
            "head": prepared["head"],
            "profile": prepared["profile"],
            "context": prepared["context"],
        }
        self._reserve_consultation(
            number, identity, prepared["estimated_max_usd"], config["limits"]
        )
        # Independent, nonterminal provenance survives an unreadable local
        # ledger plus an edited Issue body. No paid call before confirmation.
        self.publish_result(
            number,
            {
                **identity,
                "issue": number,
                "ok": False,
                "consultation_pending": True,
                "outcome": "reserved",
                "accounted_usd": prepared["estimated_max_usd"],
            },
            blocked=True,
        )
        job = dispatch_consultation(prepared, api_key)
        self._consultation_job_map()[number] = job
        # Preserve synchronous semantics for an immediately available result,
        # while a real pending network child releases the mailbox loop.
        self.consultation_tick()
        if not self.consultation_job_active(number):
            saved = self.pending_consultation_result(number)
            if saved is None:
                raise ConsultationStateError("advisor result disappeared") from None
            return saved
        return {"operation": "consult", "consultation_dispatched": True}

    def advisor_status(self) -> dict[str, Any]:
        from scripts.lbfast_advisor import consultation_capacities

        config = self.load_consultation_config()
        state = self.load_consultation_state()
        today = self.consultation_day()
        return {
            "operation": "advisor-status",
            "provider": "deepseek",
            "enabled": config["enabled"],
            "credential_present": bool(os.environ.get("DEEPSEEK_API_KEY")),
            "profiles": sorted(config["profiles"]),
            "limits": config["limits"],
            "capacities": {
                **consultation_capacities(config),
                "max_receipt_bytes": MAX_REPLY_BYTES,
                "max_ledger_bytes": MAX_STATE_BYTES,
            },
            "accounting_day": state["day"],
            "current_day": today,
            "ledger_day_calls": state["calls"],
            "ledger_day_accounted_usd": state["accounted_usd"],
            "day_calls": state["calls"] if today == state["day"] else 0,
            "day_accounted_usd": state["accounted_usd"] if today == state["day"] else "0",
            "pending_outcomes": len(state["receipts"]),
            "accounting_clock_ok": today >= state["day"],
            "accounting_note": "Peak-rate estimates; unknown outcomes retain their reservation.",
        }
