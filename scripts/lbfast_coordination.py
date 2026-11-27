"""Durable cooperative coordination state for LBFAST scheduled agents."""

from __future__ import annotations

import errno
import json
import os
import re
import secrets
import stat
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from scripts.lbfast_base import AgentError

COORDINATION_STATE = "lbfast-coordination.json"
LEASE_SECONDS = 50 * 60
MAX_WORKER = 64
MAX_OBJECTIVE = 500
MAX_EVIDENCE = 12
MAX_EVIDENCE_TEXT = 300
MAX_PROPOSALS = 100
MAX_COORDINATION_BYTES = 16 * 1024
MAX_PROPOSAL_VIEW_BYTES = 6 * 1024
MAX_PENDING_RECEIPTS = 100
MAX_RECEIPT_BYTES = 8 * 1024
# Full Unicode proposals, pending receipts and workspace leases exceed 4 MiB.
MAX_COORDINATION_STATE_BYTES = 8 * 1024 * 1024
WORKER_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
TOKEN_RE = re.compile(r"^[0-9a-f]{24}$")
HEAD_RE = re.compile(r"^[0-9a-f]{40}$")
ISSUE_RE = re.compile(r"^[1-9][0-9]{0,18}$")
GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
PRIORITIES = frozenset({"low", "normal", "high"})


def bounded_text(value: Any, name: str, limit: int) -> str:
    if not isinstance(value, str):
        raise AgentError(f"{name} must be text")
    text = value.strip()
    if not text or len(text) > limit or "\x00" in text:
        raise AgentError(f"{name} must be 1-{limit} characters")
    return text


def serialized_size(value: Any) -> int:
    # Match the ASCII-escaped JSON used by the Issue transport, including emoji.
    return len(json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8"))


def valid_identifier(value: Any, pattern: re.Pattern[str]) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def valid_timestamp(value: Any) -> bool:
    return type(value) is int and 0 <= value <= 2**63 - 1


def validate_coordination_state(state: Any) -> None:
    if (
        not isinstance(state, dict)
        or type(state.get("version")) is not int
        or state["version"] != 1
        or not isinstance(state.get("leases"), dict)
        or not isinstance(state.get("proposals"), list)
        or len(state["proposals"]) > MAX_PROPOSALS
    ):
        raise AgentError("invalid coordination state")
    lease_fields = {
        "claim",
        "worker",
        "workspace",
        "objective",
        "head",
        "acquired_at",
        "expires_at",
        "state",
    }
    for workspace, lease in state["leases"].items():
        if (
            not valid_identifier(workspace, WORKER_RE)
            or not isinstance(lease, dict)
            or not lease_fields <= lease.keys() <= lease_fields | {"released_at"}
            or lease["workspace"] != workspace
            or not valid_identifier(lease["claim"], TOKEN_RE)
            or not valid_identifier(lease["worker"], WORKER_RE)
            or not valid_identifier(lease["head"], HEAD_RE)
            or not valid_timestamp(lease["acquired_at"])
            or not valid_timestamp(lease["expires_at"])
            or lease["expires_at"] <= lease["acquired_at"]
            or lease["state"] not in ("active", "expired", "released")
            or (
                "released_at" in lease
                and (
                    not valid_timestamp(lease["released_at"])
                    or lease["released_at"] < lease["acquired_at"]
                )
            )
            or (lease["state"] == "released" and "released_at" not in lease)
        ):
            raise AgentError("invalid coordination lease")
        if lease["objective"] != bounded_text(
            lease["objective"], "stored lease objective", MAX_OBJECTIVE
        ):
            raise AgentError("invalid coordination lease objective")
    proposal_fields = {
        "proposal",
        "worker",
        "workspace",
        "objective",
        "evidence",
        "priority",
        "created_at",
    }
    for proposal in state["proposals"]:
        if (
            not isinstance(proposal, dict)
            or not proposal_fields <= proposal.keys() <= proposal_fields | {"issue"}
            or not valid_identifier(proposal["proposal"], TOKEN_RE)
            or not valid_identifier(proposal["worker"], WORKER_RE)
            or not valid_identifier(proposal["workspace"], WORKER_RE)
            or not valid_timestamp(proposal["created_at"])
            or (
                "issue" in proposal
                and (type(proposal["issue"]) is not int or not 0 < proposal["issue"] <= 2**63 - 1)
            )
            or proposal["priority"] not in ("low", "normal", "high")
            or not isinstance(proposal["evidence"], list)
            or len(proposal["evidence"]) > MAX_EVIDENCE
        ):
            raise AgentError("invalid coordination proposal")
        if proposal["objective"] != bounded_text(
            proposal["objective"], "stored proposal objective", MAX_OBJECTIVE
        ):
            raise AgentError("invalid coordination proposal objective")
        for item in proposal["evidence"]:
            if item != bounded_text(item, "stored proposal evidence", MAX_EVIDENCE_TEXT):
                raise AgentError("invalid coordination proposal evidence")
    receipts = state.get("pending_receipts", {})
    if not isinstance(receipts, dict) or len(receipts) > MAX_PENDING_RECEIPTS:
        raise AgentError("invalid pending coordination receipts")
    for number, payload in receipts.items():
        if not valid_identifier(number, ISSUE_RE) or int(number) > 2**63 - 1:
            raise AgentError("invalid coordination receipt issue")
        validate_coordination_receipt(payload)


def validate_coordination_receipt(payload: Any) -> None:
    """Validate bounded original outcomes, independently of current authority."""
    if not isinstance(payload, dict):
        raise AgentError("invalid coordination receipt")
    operation = payload.get("operation")
    workspace = payload.get("workspace")
    if (
        not isinstance(operation, str)
        or operation not in {"claim", "release", "proposal", "resolve-proposal"}
        or not valid_identifier(workspace, WORKER_RE)
        or not valid_identifier(payload.get("github_repo"), GITHUB_REPO_RE)
        or len(payload["github_repo"]) > 200
    ):
        raise AgentError("invalid coordination receipt identity")
    if operation == "resolve-proposal":
        if payload.keys() != {
            "operation",
            "workspace",
            "github_repo",
            "resolved_proposal",
        } or not valid_identifier(payload.get("resolved_proposal"), TOKEN_RE):
            raise AgentError("invalid proposal resolution receipt")
        if serialized_size(payload) > MAX_RECEIPT_BYTES:
            raise AgentError("coordination receipt exceeds result budget")
        return
    key = "proposal" if operation == "proposal" else "lease"
    if payload.keys() != {"operation", "workspace", "github_repo", key}:
        raise AgentError("invalid coordination receipt fields")
    record = payload[key]
    if not isinstance(record, dict) or record.get("workspace") != workspace:
        raise AgentError("invalid coordination receipt workspace")
    if key == "lease":
        expected_state = "active" if operation == "claim" else "released"
        if record.get("state") != expected_state:
            raise AgentError("invalid coordination receipt lease state")
        nested = {"version": 1, "leases": {workspace: record}, "proposals": []}
    else:
        # Proposal replies contain a bounded view plus its original eviction count.
        proposal = dict(record)
        evicted = proposal.pop("evicted", None)
        truncated = proposal.pop("details_truncated", None)
        if type(evicted) is not int or not 0 <= evicted <= 1:
            raise AgentError("invalid coordination receipt eviction count")
        if truncated is not None and truncated is not True:
            raise AgentError("invalid coordination receipt truncation flag")
        if truncated:
            # A view may end at a space even though its full source text was trimmed.
            if isinstance(proposal.get("objective"), str):
                proposal["objective"] = proposal["objective"].strip()
            if isinstance(proposal.get("evidence"), list):
                proposal["evidence"] = [
                    item.strip() if isinstance(item, str) else item for item in proposal["evidence"]
                ]
        nested = {"version": 1, "leases": {}, "proposals": [proposal]}
    validate_coordination_state(nested)
    if serialized_size(payload) > MAX_RECEIPT_BYTES:
        raise AgentError("coordination receipt exceeds result budget")


def proposal_view(proposal: dict[str, Any]) -> dict[str, Any]:
    """Bound escaped transport text without changing the durable advisory record."""
    view = dict(proposal)
    if serialized_size(view) <= MAX_PROPOSAL_VIEW_BYTES:
        return view
    view["details_truncated"] = True
    lower, upper = 0, MAX_OBJECTIVE
    while lower < upper:
        limit = (lower + upper + 1) // 2
        view["objective"] = proposal["objective"][:limit]
        view["evidence"] = [item[:limit] for item in proposal["evidence"]]
        if serialized_size(view) <= MAX_PROPOSAL_VIEW_BYTES:
            lower = limit
        else:
            upper = limit - 1
    view["objective"] = proposal["objective"][:lower]
    view["evidence"] = [item[:lower] for item in proposal["evidence"]]
    return view


class CoordinationMixin:
    def coordination_path(self) -> Path:
        return self.repo / ".git" / COORDINATION_STATE

    def coordination_now(self) -> int:
        return int(time.time())

    def coordination_token(self) -> str:
        return secrets.token_hex(12)

    @staticmethod
    def coordination_issue_key(number: int) -> str:
        if type(number) is not int or not 0 < number <= 2**63 - 1:
            raise AgentError("coordination issue must be a positive integer")
        return str(number)

    def pending_coordination_result(self, number: int) -> dict[str, Any] | None:
        key = self.coordination_issue_key(number)
        state = self.load_coordination_state()
        payload = state.get("pending_receipts", {}).get(key)
        if payload is None:
            return None
        result = {**payload, "replayed": True}
        if payload["operation"] in {"claim", "release"}:
            # The saved lease is a historical result, never renewed authority.
            result["current_lease"] = self.lease_view(state["leases"].get(payload["workspace"]))
        return result

    def acknowledge_coordination(self, number: int) -> None:
        key = self.coordination_issue_key(number)
        state = self.load_coordination_state()
        receipts = state.get("pending_receipts", {})
        if key in receipts:
            del receipts[key]
            self.save_coordination_state(state)

    def coordination_command(
        self,
        number: int,
        workspace: str,
        github_repo: str,
        request: dict[str, Any],
        get_head: Callable[[], str],
    ) -> dict[str, Any]:
        """Atomically retain an effect and its reply until terminal publication."""
        key = self.coordination_issue_key(number)
        pending = self.pending_coordination_result(number)
        if pending is not None:
            return pending
        state = self.load_coordination_state()
        receipts = state.setdefault("pending_receipts", {})
        if len(receipts) >= MAX_PENDING_RECEIPTS:
            raise AgentError(
                "pending coordination receipt limit reached; publish older results first"
            )
        operation = request.get("op")
        if operation == "claim":
            lease = self.claim_workspace(
                workspace, request.get("worker"), request.get("objective"), get_head(), _state=state
            )
            payload = {"operation": operation, "lease": lease}
        elif operation == "release":
            lease = self.release_workspace(workspace, request.get("claim"), _state=state)
            payload = {"operation": operation, "lease": lease}
        elif operation == "proposal":
            proposal = self.add_proposal(
                workspace,
                request.get("worker"),
                request.get("objective"),
                request.get("evidence", []),
                request.get("priority", "normal"),
                issue=number,
                _state=state,
            )
            payload = {"operation": operation, "proposal": proposal}
        elif operation == "resolve-proposal":
            proposal_id = request.get("proposal")
            if not isinstance(proposal_id, str) or TOKEN_RE.fullmatch(proposal_id) is None:
                raise AgentError("proposal must be a valid proposal id")
            self.require_write_claim(workspace, request.get("claim"), get_head(), _state=state)
            matches = [
                item
                for item in state["proposals"]
                if item["workspace"] == workspace and item["proposal"] == proposal_id
            ]
            if len(matches) != 1:
                raise AgentError("proposal is not active in selected workspace")
            state["proposals"] = [
                item
                for item in state["proposals"]
                if not (item["workspace"] == workspace and item["proposal"] == proposal_id)
            ]
            payload = {"operation": operation, "resolved_proposal": proposal_id}
        else:
            raise AgentError(
                "coordination command must be claim, release, proposal, or resolve-proposal"
            )
        payload.update(workspace=workspace, github_repo=github_repo)
        receipts[key] = payload
        self.save_coordination_state(state)
        return payload

    @staticmethod
    def empty_coordination_state() -> dict[str, Any]:
        return {"version": 1, "leases": {}, "proposals": []}

    def load_coordination_state(self) -> dict[str, Any]:
        path = self.coordination_path()
        try:
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as exc:
            raise AgentError("cannot open coordination Git directory") from exc
        try:
            try:
                descriptor = os.open(
                    path.name,
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=directory,
                )
            except FileNotFoundError:
                return self.empty_coordination_state()
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise AgentError("coordination state must not be a symlink") from exc
                raise
            try:
                info = os.fstat(descriptor)
                if not stat.S_ISREG(info.st_mode):
                    raise AgentError("coordination state must be a regular file")
                if info.st_size > MAX_COORDINATION_STATE_BYTES:
                    raise AgentError("coordination state exceeds read budget")
                with os.fdopen(descriptor, "rb", closefd=False) as handle:
                    raw = handle.read(MAX_COORDINATION_STATE_BYTES + 1)
            finally:
                os.close(descriptor)
            if len(raw) > MAX_COORDINATION_STATE_BYTES:
                raise AgentError("coordination state exceeds read budget")
            state = json.loads(raw.decode("utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError, RecursionError) as exc:
            raise AgentError("cannot load coordination state") from exc
        finally:
            os.close(directory)
        validate_coordination_state(state)
        return state

    def save_coordination_state(self, state: dict[str, Any]) -> None:
        validate_coordination_state(state)
        path = self.coordination_path()
        try:
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as exc:
            raise AgentError("cannot open coordination Git directory") from exc
        try:
            if path.is_symlink():
                raise AgentError("coordination state must not be a symlink")
            fd, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
            tmp = Path(name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(state, handle, sort_keys=True, separators=(",", ":"))
                    handle.write("\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp, path)
                try:
                    os.fsync(directory)
                except OSError as exc:
                    raise AgentError("cannot sync coordination Git directory") from exc
            finally:
                tmp.unlink(missing_ok=True)
        finally:
            os.close(directory)

    def lease_view(self, lease: Any) -> dict[str, Any] | None:
        if lease is None:
            return None
        if not isinstance(lease, dict):
            raise AgentError("invalid coordination lease")
        view = dict(lease)
        if (
            view.get("state") == "active"
            and int(view.get("expires_at", 0)) <= self.coordination_now()
        ):
            view["state"] = "expired"
        return view

    def coordination_status(self, workspace: str, offset: Any = 0) -> dict[str, Any]:
        if not valid_identifier(workspace, WORKER_RE):
            raise AgentError("workspace must use bounded identifier characters")
        if type(offset) is not int or not 0 <= offset <= MAX_PROPOSALS:
            raise AgentError(f"offset must be an integer from 0 to {MAX_PROPOSALS}")
        state = self.load_coordination_state()
        lease = self.lease_view(state["leases"].get(workspace))
        proposals = [
            proposal for proposal in state["proposals"] if proposal["workspace"] == workspace
        ]
        result = {
            "operation": "coordination",
            "workspace": workspace,
            "lease": lease,
            "proposals": [],
            "total": len(proposals),
            "offset": offset,
            "next_offset": None,
            "omitted": len(proposals),
        }
        for proposal in proposals[offset:]:
            candidate = {**result, "proposals": result["proposals"] + [proposal_view(proposal)]}
            next_offset = offset + len(candidate["proposals"])
            candidate["next_offset"] = next_offset if next_offset < len(proposals) else None
            candidate["omitted"] = len(proposals) - len(candidate["proposals"])
            if serialized_size(candidate) > MAX_COORDINATION_BYTES:
                break
            result = candidate
        return result

    def claim_workspace(
        self,
        workspace: str,
        worker: Any,
        objective: Any,
        observed_head: str,
        *,
        _state: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(worker, str) or WORKER_RE.fullmatch(worker) is None:
            raise AgentError("worker must use bounded identifier characters")
        objective_text = bounded_text(objective, "objective", MAX_OBJECTIVE)
        state = self.load_coordination_state() if _state is None else _state
        existing = self.lease_view(state["leases"].get(workspace))
        if existing is not None and existing.get("state") == "active":
            raise AgentError(
                f"workspace is already leased by {existing.get('worker')} until {existing.get('expires_at')}"
            )
        now = self.coordination_now()
        lease = {
            "claim": self.coordination_token(),
            "worker": worker,
            "workspace": workspace,
            "objective": objective_text,
            "head": observed_head,
            "acquired_at": now,
            "expires_at": now + LEASE_SECONDS,
            "state": "active",
        }
        state["leases"][workspace] = lease
        if _state is None:
            self.save_coordination_state(state)
        return dict(lease)

    def release_workspace(
        self, workspace: str, claim: Any, *, _state: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        if not isinstance(claim, str) or TOKEN_RE.fullmatch(claim) is None:
            raise AgentError("claim must be a valid claim id")
        state = self.load_coordination_state() if _state is None else _state
        lease = self.lease_view(state["leases"].get(workspace))
        if lease is None or lease.get("claim") != claim or lease.get("state") != "active":
            raise AgentError("claim is not the active workspace lease")
        lease["state"] = "released"
        lease["released_at"] = self.coordination_now()
        state["leases"][workspace] = lease
        if _state is None:
            self.save_coordination_state(state)
        return dict(lease)

    def require_write_claim(
        self,
        workspace: str,
        claim: Any,
        current_head: str,
        *,
        _state: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(claim, str) or TOKEN_RE.fullmatch(claim) is None:
            raise AgentError("an active workspace write claim is required")
        state = self.load_coordination_state() if _state is None else _state
        lease = self.lease_view(state["leases"].get(workspace))
        if lease is None or lease.get("claim") != claim or lease.get("state") != "active":
            raise AgentError("claim is not the active workspace lease")
        if lease.get("head") != current_head:
            raise AgentError("workspace head changed since claim acquisition")
        return lease

    def advance_write_claim(self, workspace: str, claim: str, new_head: str) -> None:
        state = self.load_coordination_state()
        lease = self.lease_view(state["leases"].get(workspace))
        if lease is None or lease.get("claim") != claim or lease.get("state") != "active":
            raise AgentError("claim is not the active workspace lease")
        lease["head"] = new_head
        state["leases"][workspace] = lease
        self.save_coordination_state(state)

    def reconcile_write_claim(self, workspace: str, claim: Any, parent: str, head: str) -> None:
        if not isinstance(claim, str) or TOKEN_RE.fullmatch(claim) is None:
            return
        state = self.load_coordination_state()
        stored = state["leases"].get(workspace)
        if not isinstance(stored, dict) or stored.get("claim") != claim:
            return
        lease = self.lease_view(stored)
        if lease is None or lease.get("state") not in {"active", "expired"}:
            return
        if lease.get("head") == head:
            return
        if lease.get("head") != parent:
            raise AgentError("claim head cannot reconcile recovered write")
        lease["head"] = head
        state["leases"][workspace] = lease
        self.save_coordination_state(state)

    def add_proposal(
        self,
        workspace: str,
        worker: Any,
        objective: Any,
        evidence: Any,
        priority: Any,
        *,
        issue: Any = None,
        _state: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(worker, str) or WORKER_RE.fullmatch(worker) is None:
            raise AgentError("worker must use bounded identifier characters")
        objective_text = bounded_text(objective, "objective", MAX_OBJECTIVE)
        if not isinstance(priority, str) or priority not in PRIORITIES:
            raise AgentError("priority must be low, normal, or high")
        if not isinstance(evidence, list) or len(evidence) > MAX_EVIDENCE:
            raise AgentError(f"evidence must contain at most {MAX_EVIDENCE} text items")
        evidence_text = [
            bounded_text(item, "evidence item", MAX_EVIDENCE_TEXT) for item in evidence
        ]
        if issue is not None and (type(issue) is not int or not 0 < issue <= 2**63 - 1):
            raise AgentError("proposal issue must be a positive integer")
        proposal = {
            "proposal": self.coordination_token(),
            "worker": worker,
            "workspace": workspace,
            "objective": objective_text,
            "evidence": evidence_text,
            "priority": priority,
            "created_at": self.coordination_now(),
        }
        if issue is not None:
            proposal["issue"] = issue
        state = self.load_coordination_state() if _state is None else _state
        proposals = list(state["proposals"])
        proposals.append(proposal)
        evicted = max(0, len(proposals) - MAX_PROPOSALS)
        state["proposals"] = proposals[-MAX_PROPOSALS:]
        if _state is None:
            self.save_coordination_state(state)
        return {**proposal_view(proposal), "evicted": evicted}
