"""Bounded GET-only GitHub observations and strict browser-safe projections."""

from __future__ import annotations

import copy
import json
import os
import re
import selectors
import signal
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from scripts.lbfast_base import redact_diagnostic
from scripts.lbfast_github import MAX_RESULT_BYTES

SHA = re.compile(r"[0-9a-f]{40}")
OPERATIONS = frozenset(
    {
        "status",
        "consult",
        "advisor-status",
        "ollama-status",
        "ollama-submit",
        "ollama-job-status",
        "ollama-artifact",
        "test",
        "write",
        "coordination",
        "recovery-check",
        "claim",
        "release",
        "proposal",
        "resolve-proposal",
        "recipe",
    }
)
ISSUE_QUERY = "{count:length,items:[.[] | select(.pull_request == null) | {number,title,state,updated_at,created_at,closed_at,comments,request:(try (.body | fromjson | {op,workspace,worker,objective,recipe,base}) catch null)}]}"
# Keep the raw page count for race detection, but only transport the last result.
# Oversized or malformed later results still override an earlier success.
COMMAND_COMMENT_QUERY = (
    '{count:length,items:([.[] | select((.body|type)=="string") | '
    'select(.body|startswith("LBFAST RESULT"))] | .[-1:] | map('
    "{created_at,body:(if (.body|utf8bytelength)>"
    + str(MAX_RESULT_BYTES)
    + ' then "LBFAST RESULT" else .body end),'
    "body_truncated:((.body|utf8bytelength)>" + str(MAX_RESULT_BYTES) + ")}))}"
)
SECRET = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+|sk-[A-Za-z0-9_-]{12,}|[0-9a-f]{24})\b"
)


class ObservationError(Exception):
    """A bounded observation failed; previous evidence must remain visible."""


def safe_text(value: Any, limit: int = 500, *, tail: bool = False) -> str | None:
    if not isinstance(value, str):
        return None
    result = SECRET.sub("[redacted]", redact_diagnostic(value)).replace("\x00", "")
    result = result[-limit:] if tail else result[:limit]
    low, high = 0, len(result)
    while low < high:
        width = (low + high + 1) // 2
        candidate = result[-width:] if tail else result[:width]
        if len(json.dumps(candidate, ensure_ascii=True).encode()) - 2 <= limit:
            low = width
        else:
            high = width - 1
    return (result[-low:] if tail else result[:low]) if low else ""


def epoch(value: Any) -> float | None:
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value).timestamp()
        except ValueError:
            return None
    if type(value) in (int, float) and 0 <= value < 2**53:
        return float(value)
    return None


def head(value: Any) -> str | None:
    return value if isinstance(value, str) and SHA.fullmatch(value) else None


def read_command(
    argv: list[str], *, cwd: Path, timeout: float = 5, limit: int = 1024 * 1024
) -> str:
    """Read bounded stdout; discard credential-bearing stderr and kill owned children."""
    env = {
        **os.environ,
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "GH_PROMPT_DISABLED": "1",
        "GH_PAGER": "cat",
        "PAGER": "cat",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    deadline = time.monotonic() + timeout
    output = bytearray()
    try:
        process = subprocess.Popen(
            argv,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )
    except OSError as exc:
        raise ObservationError(f"{argv[0]} could not start") from exc
    try:
        assert process.stdout is not None
        os.set_blocking(process.stdout.fileno(), False)
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ObservationError(f"{argv[0]} observation timed out")
                for key, _events in selector.select(min(remaining, 0.1)):
                    chunk = os.read(key.fd, 8192)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    output.extend(chunk)
                    if len(output) > limit:
                        raise ObservationError(f"{argv[0]} response exceeded size limit")
            process.wait(timeout=max(0.01, deadline - time.monotonic()))
        if process.returncode:
            raise ObservationError(f"{argv[0]} observation failed (exit {process.returncode})")
        return output.decode("utf-8")
    except (UnicodeError, subprocess.TimeoutExpired) as exc:
        raise ObservationError(f"{argv[0]} response unavailable") from exc
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait(timeout=1)
        if process.stdout is not None:
            process.stdout.close()


def test_counts(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    result = {}
    for name in (
        "passed",
        "failed",
        "skipped",
        "errors",
        "collected",
        "xfailed",
        "xpassed",
        "deselected",
    ):
        item = value.get(name)
        result[name] = item if type(item) is int and 0 <= item <= 10**9 else None
    return result


def verification_view(value: Any, depth: int = 0) -> dict[str, Any] | None:
    if not isinstance(value, dict) or depth > 2:
        return None
    if any(
        name in value and type(value[name]) is not bool
        for name in ("ok", "timed_out", "output_truncated")
    ):
        return None
    result = {
        name: value[name]
        for name in ("ok", "timed_out", "output_truncated")
        if type(value.get(name)) is bool
    }
    for name in ("mode", "step", "scope"):
        if isinstance(value.get(name), str):
            result[name] = safe_text(value[name], 80)
    if head(value.get("tested_head")) is not None:
        result["tested_head"] = value["tested_head"]
    if type(value.get("returncode")) is int:
        result["returncode"] = value["returncode"]
    result["counts"] = test_counts(value.get("counts", value.get("test_summary")))
    steps = value.get("steps", [])
    if depth == 0 and isinstance(steps, list):
        result["steps"] = [
            view for item in steps[:8] if (view := verification_view(item, depth + 1)) is not None
        ]
        if result["counts"] is None:
            result["counts"] = next(
                (
                    step["counts"]
                    for step in reversed(result["steps"])
                    if step.get("counts") is not None
                ),
                None,
            )
    # Keep diagnostic text bounded; never publish whole verifier/result dictionaries.
    diagnostic = value.get("output") or value.get("diagnostic_tail")
    if depth == 0 and isinstance(diagnostic, str):
        result["diagnostic_tail"] = safe_text(diagnostic, 2000, tail=True)
    return result


def project_result(body: Any, number: int) -> tuple[dict[str, Any] | None, bool]:
    """Malformed legacy completion text never becomes a green dashboard result."""
    if not isinstance(body, str) or not body.startswith("LBFAST RESULT"):
        return None, False
    if len(body.encode("utf-8", errors="replace")) > MAX_RESULT_BYTES:
        return None, True
    match = re.fullmatch(r"LBFAST RESULT\n```json\n(.*)\n```\n?", body, re.DOTALL)
    if match is None:
        return None, True
    try:
        value = json.loads(match[1])
    except (ValueError, RecursionError):
        return None, True
    if (
        not isinstance(value, dict)
        or type(value.get("ok")) is not bool
        or type(value.get("issue")) is not int
        or value["issue"] != number
    ):
        return None, True
    result: dict[str, Any] = {"ok": value["ok"], "issue": number}
    # This comes from a historical daemon result, never the sidecar's environment.
    # Do not copy arbitrary advisor fields (or provider bodies) into the cache.
    if value.get("operation") == "advisor-status" and "credential_present" in value:
        if type(value["credential_present"]) is not bool:
            return None, True
        result["credential_present"] = value["credential_present"]
    if "error_kind" in value:
        if value["error_kind"] not in (
            "network_timeout",
            "network_deadline",
            "network_connect_timeout",
            "network_send_timeout",
            "network_headers_timeout",
            "network_body_timeout",
            "network_error",
            "response_invalid",
            "response_too_large",
            "response_encoding",
            "response_protocol",
            "worker_error",
            "http_error",
        ):
            return None, True
        result["error_kind"] = value["error_kind"]
    if "workspace_recovery" in value:
        recovery = value["workspace_recovery"]
        if not isinstance(recovery, dict):
            return None, True
        if recovery.get("state") == "blocked":
            if (
                not isinstance(recovery.get("stage"), str)
                or not isinstance(recovery.get("error"), str)
                or epoch(recovery.get("observed_at")) is None
                or (
                    "issue" in recovery
                    and (type(recovery["issue"]) is not int or not 0 < recovery["issue"] < 2**63)
                )
            ):
                return None, True
            result["workspace_recovery"] = {
                "state": "blocked",
                "stage": safe_text(recovery["stage"], 100),
                "error": safe_text(recovery["error"], 1000),
                "observed_at": epoch(recovery["observed_at"]),
            }
            if "issue" in recovery:
                result["workspace_recovery"]["issue"] = recovery["issue"]
        elif recovery.get("state") == "clear" and epoch(recovery.get("checked_at")) is not None:
            result["workspace_recovery"] = {
                "state": "clear",
                "checked_at": epoch(recovery["checked_at"]),
            }
        else:
            return None, True
    for name in ("head", "parent", "tree"):
        if name in value:
            if head(value[name]) is None:
                return None, True
            result[name] = value[name]
    for name in (
        "recovery_pending",
        "result_truncated",
        "recovered",
        "recovered_push",
        "replayed",
        "advisory",
        "usage_complete",
        "consultation_pending",
        "local_job_pending",
    ):
        if name in value:
            if type(value[name]) is not bool:
                return None, True
            result[name] = value[name]
    for name in (
        "operation",
        "profile",
        "workspace",
        "recipe",
        "branch",
        "error",
        "coordination_error",
        "diagnostic_tail",
        "cleanup_error",
        "recovery_warning",
        "stage",
    ):
        if name in value:
            if not isinstance(value[name], str):
                return None, True
            result[name] = safe_text(
                value[name], 2000 if name in ("error", "diagnostic_tail") else 500
            )
    if "worker" in value:
        if not isinstance(value["worker"], str) or not re.fullmatch(
            r"[A-Za-z0-9_.:-]{1,64}", value["worker"]
        ):
            return None, True
        result["worker"] = safe_text(value["worker"], 64)
    if "outcome" in value:
        if value["outcome"] not in ("completed", "incomplete", "unknown", "rejected", "reserved"):
            return None, True
        if value["outcome"] == "reserved" and not (
            value.get("operation") == "consult"
            and value.get("advisory") is True
            and value.get("consultation_pending") is True
            and value["ok"] is False
        ):
            return None, True
        result["outcome"] = value["outcome"]
    if "usage" in value:
        usage = value["usage"]
        if usage is not None and not isinstance(usage, dict):
            return None, True
        result["usage"] = None if usage is None else {}
        for name in (
            "prompt_tokens",
            "completion_tokens",
            "total_tokens",
            "prompt_cache_hit_tokens",
            "prompt_cache_miss_tokens",
            "reasoning_tokens",
        ):
            if isinstance(usage, dict) and name in usage:
                count = usage[name]
                if count is not None and (type(count) is not int or not 0 <= count <= 10**12):
                    return None, True
                result["usage"][name] = count
    for name in ("estimated_cost_usd", "accounted_usd"):
        if name in value:
            cost = value[name]
            if cost is None and name == "estimated_cost_usd":
                result[name] = None
            elif isinstance(cost, str) and re.fullmatch(
                r"(?:0|[1-9][0-9]{0,12})(?:\.[0-9]{1,12})?", cost
            ):
                result[name] = cost
            else:
                return None, True
    if "verification" in value:
        result["verification"] = verification_view(value["verification"])
        if result["verification"] is None:
            return None, True
    command = value.get("command")
    if isinstance(command, dict):
        result["command"] = {
            "executable": safe_text(command.get("executable"), 80),
            "returncode": command.get("returncode")
            if type(command.get("returncode")) is int
            else None,
            "timed_out": command.get("timed_out")
            if type(command.get("timed_out")) is bool
            else None,
            "launch_error": command.get("launch_error")
            if type(command.get("launch_error")) is bool
            else None,
        }
    after = value.get("repository_after")
    if isinstance(after, dict):
        result["repository_after"] = {
            "head": head(after.get("head")),
            "branch": safe_text(after.get("branch"), 200),
            "clean": after.get("clean") if type(after.get("clean")) is bool else None,
            "errors": [
                safe_text(item, 300)
                for item in after.get("errors", [])[:3]
                if isinstance(item, str)
            ]
            if isinstance(after.get("errors"), list)
            else [],
        }
    # A proposal id identifies advisory work; unlike a lease claim it grants no authority.
    proposal = value.get("proposal")
    if (
        isinstance(proposal, dict)
        and isinstance(proposal.get("proposal"), str)
        and re.fullmatch(r"[0-9a-f]{24}", proposal["proposal"])
    ):
        result["proposal_id"] = proposal["proposal"]
    return result, False


def request_view(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {"operation": None, "workspace": "local-bridge", "worker": None, "objective": None}
    operation = value.get("op")
    return {
        "operation": operation if isinstance(operation, str) and operation in OPERATIONS else None,
        "workspace": safe_text(value.get("workspace"), 64) or "local-bridge",
        "worker": safe_text(value.get("worker"), 64),
        "objective": safe_text(value.get("objective"), 500),
    }


def command_identity(request: Any, result: dict[str, Any] | None) -> dict[str, Any]:
    """Established result identity survives an edited original Issue request."""
    identity = request_view(request)
    recorded = {}
    if result:
        if result.get("operation") in OPERATIONS:
            recorded["operation"] = result["operation"]
        workspace = result.get("workspace")
        if isinstance(workspace, str) and re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", workspace):
            recorded["workspace"] = workspace
        if "worker" in result:
            recorded["worker"] = result["worker"]
    if any(identity[key] != value for key, value in recorded.items()):
        # A changed request's objective/worker cannot describe the old effect.
        identity.update(worker=None, objective=None)
    identity.update(recorded)
    return identity


def trim_diagnostics(items: list[dict[str, Any]]) -> None:
    """Keep at most 64KiB escaped diagnostic text across the retained command window."""
    references = []
    for row in items:
        result = row.get("result")
        if not isinstance(result, dict):
            continue
        for container in (
            result,
            result.get("verification", {}),
            result.get("workspace_recovery", {}),
        ):
            for field in (
                "error",
                "coordination_error",
                "cleanup_error",
                "recovery_warning",
                "diagnostic_tail",
            ):
                if isinstance(container.get(field), str):
                    references.append((row, container, field))
        for index, _error in enumerate(result.get("repository_after", {}).get("errors", [])):
            references.append((row, result["repository_after"]["errors"], index))
    remaining = 64 * 1024
    # Reserve a nonempty marker for every later field, including committed warnings.
    for index, (row, container, field) in enumerate(references):
        value = container[field]
        allowance = max(11, remaining - 11 * (len(references) - index - 1))
        if len(json.dumps(value, ensure_ascii=True).encode()) > allowance:
            low, high = 0, len(value)
            while low < high:
                width = (low + high + 1) // 2
                candidate = "[partial] " + value[-width:]
                if len(json.dumps(candidate, ensure_ascii=True).encode()) <= allowance:
                    low = width
                else:
                    high = width - 1
            value = "[partial] " + value[-low:] if low else "[omitted]"
            container[field] = value
            row["result"]["diagnostic_truncated"] = True
            row["partial"] = True
        remaining -= len(json.dumps(value, ensure_ascii=True).encode())


def command_window(items: list[dict[str, Any]]) -> tuple[dict[str, Any], bool]:
    """Keep every bounded open identity; omit old closed details before active work."""
    limit = 1024 * 1024

    def size(value: Any) -> int:
        return len(json.dumps(value, ensure_ascii=True).encode())

    def compact(row: dict[str, Any]) -> dict[str, Any]:
        if size(row) <= 3 * 1024:
            return row
        result = copy.deepcopy(row)

        def shorten(value: Any) -> Any:
            if isinstance(value, str):
                return safe_text(value, 64)
            if isinstance(value, list):
                return [shorten(item) for item in value]
            if isinstance(value, dict):
                return {key: shorten(item) for key, item in value.items() if key != "steps"}
            return value

        result = shorten(result)
        # Evidence URLs and exact SHA/Issue identity are never abbreviated.
        result["url"] = row["url"]
        result["partial"] = True
        if isinstance(result.get("result"), dict):
            result["result"]["diagnostic_truncated"] = True
            if "proposal_id" in row["result"]:
                result["result"]["proposal_id"] = row["result"]["proposal_id"]
        if size(result) > 3 * 1024:
            raise ObservationError("Open command identity exceeded dashboard bound")
        return result

    opened = [compact(row) for row in items if row["state"] == "open"]
    retained = list(opened)
    used = size({"items": retained, "omitted_closed": 400})
    if used > limit:
        raise ObservationError("Open mailbox exceeded dashboard view bound")
    omitted = 0
    for row in items:
        if row["state"] == "open":
            continue
        required = size(row) + 2
        if used + required > limit:
            omitted += 1
        else:
            retained.append(row)
            used += required
    retained.sort(key=lambda row: (row["updated_at"] or 0, row["number"]), reverse=True)
    return {"items": retained, "omitted_closed": omitted}, bool(
        omitted or any(row["partial"] for row in retained)
    )


# Work-item comments are observations of explicit records, never assignment authority.
WORK_ITEM_BODY_LIMIT = 16 * 1024
WORK_ITEM_LIMIT = 50
WORK_ITEM_QUERY = (
    "{count:.total_count,incomplete:.incomplete_results,items:[.items[] | "
    "{number,title,state,updated_at,comments,body:(.body[:16384]),"
    "body_truncated:((.body|length)>16384)}]}"
)
WORK_COMMENT_QUERY = (
    "[.[] | {id,created_at,updated_at,body:(.body[:16384]),body_truncated:((.body|length)>16384)}]"
)
BUILDER_IDENTITIES = {
    "selfdev.builder-a": ("local-bridge-builder-a", "builders/local-bridge-a"),
    "selfdev.builder-b": ("local-bridge-builder-b", "builders/local-bridge-b"),
}
REVISION = r"[A-Za-z0-9][A-Za-z0-9._-]{0,159}"


def record_fields(body: str) -> dict[str, str]:
    """Recognize single field lines; ambiguous duplicate fields are not evidence."""
    fields = {}
    for line in body.replace("`", "").replace("**", "").splitlines():
        match = re.fullmatch(r"([A-Za-z][A-Za-z /→-]+):\s*(.*)", line)
        if match:
            key, value = match[1].lower(), match[2].strip()
            if key in fields:
                raise ObservationError("Duplicate work-item record field")
            fields[key] = value
    return fields


def field_alias(fields: dict[str, str], *names: str, paired: bool = False) -> str | None:
    values = [fields[name] for name in names if name in fields]
    if paired:
        values = [re.sub(r" / ", "; ", value) for value in values]
    if len(set(values)) > 1:
        raise ObservationError("Conflicting work-item record aliases")
    return values[0] if values else None


def record_heads(fields: dict[str, str], *, candidate: bool = False) -> tuple[str, str | None]:
    legacy = field_alias(fields, "starting feature head", "starting feature sha")
    if legacy is not None and head(legacy) is None:
        raise ObservationError("Invalid starting feature head")
    initial = fields.get("initial feature head", legacy)
    implementation = fields.get("implementation starting head", legacy)
    if legacy is not None and implementation != legacy:
        raise ObservationError("Conflicting implementation starting heads")
    if head(initial) is None or (candidate and head(implementation) is None):
        raise ObservationError("Missing initial or implementation starting head")
    # A combined assignment may leave implementation start pending until alignment.
    return initial, head(implementation)


def work_event(comment: Any, repo: str, number: int) -> dict[str, Any] | None:
    """Project current field-line records, including the two observed Review key styles."""
    if not isinstance(comment, dict):
        raise ObservationError("Invalid work-item comment")
    body = comment.get("body")
    if not isinstance(body, str):
        raise ObservationError("Missing work-item comment body")
    if comment.get("body_truncated") or len(body.encode()) > WORK_ITEM_BODY_LIMIT:
        raise ObservationError("Work-item comment exceeded size limit")
    clean = body.replace("`", "").replace("**", "")
    first = clean.strip().split("\n", 1)[0]
    kind = (
        "candidate"
        if first == "Candidate ready"
        else "review"
        if first == "Optimizer review" or first.startswith("Review key:")
        else "integration"
        if first
        in (
            "Accepted integration",
            "Accepted by selfdev.integrator",
            "Accepted by selfdev.integrator.",
        )
        else None
    )
    if kind is None:
        return None
    identifier, observed = (
        comment.get("id"),
        epoch(comment.get("updated_at", comment.get("created_at"))),
    )
    if type(identifier) is not int or identifier <= 0 or observed is None:
        raise ObservationError("Missing work-item comment identity or time")
    fields = record_fields(body)
    event = {
        "kind": kind,
        "url": f"https://github.com/{repo}/issues/{number}#issuecomment-{identifier}",
        "observed_at": observed,
        "revision": None,
    }
    key = fields.get("review key", "")
    review = re.fullmatch(rf"({REVISION}) / ({SHA.pattern}) / (selfdev\.[a-z-]+)", key)
    alternate = re.fullmatch(
        rf"assignment revision ({REVISION})[;,] candidate ({SHA.pattern})[;,] "
        r"(?:requested )?reviewer (selfdev\.[a-z-]+)\.?",
        key,
    )
    review = review or alternate
    if key and review is None:
        raise ObservationError("Unsupported explicit review key")
    if kind == "candidate":
        assignment = fields.get("work item and assignment revision", "")
        revision = re.fullmatch(
            rf"(?:#{number}|https://github\.com/{re.escape(repo)}/issues/{number});\s*({REVISION})",
            assignment,
        )
        if assignment and revision is None:
            raise ObservationError("Candidate work-item reference or revision is invalid")
        recorded_revision = revision[1] if revision else review[1] if review else None
        if (review and review[1] != recorded_revision) or (
            "assignment revision" in fields and fields["assignment revision"] != recorded_revision
        ):
            raise ObservationError("Conflicting candidate assignment revisions")
        candidate_values = [
            fields[name] for name in ("candidate", "candidate sha/tree") if name in fields
        ]
        matches = [
            re.fullmatch(
                rf"({SHA.pattern})(?: / ({SHA.pattern})| \(tree ({SHA.pattern})\))?", value
            )
            for value in candidate_values
        ]
        if not matches or any(match is None for match in matches):
            raise ObservationError("Candidate SHA is incomplete or unsupported")
        if (
            len({match[1] for match in matches}) > 1
            or len({match[2] or match[3] for match in matches if match[2] or match[3]}) > 1
        ):
            raise ObservationError("Conflicting candidate SHA aliases")
        worker = re.fullmatch(
            r"(selfdev\.builder-[ab]); .+",
            field_alias(fields, "builder and run", "worker/run", paired=True) or "",
        )
        identity = field_alias(
            fields, "workspace and fixed branch", "workspace/branch", paired=True
        )
        initial, implementation = record_heads(fields, candidate=True)
        event.update(
            sha=matches[0][1],
            revision=recorded_revision,
            worker=worker[1] if worker else None,
            identity=safe_text(identity, 300),
            initial_head=initial,
            starting_head=implementation,
            integration_base=head(
                field_alias(
                    fields, "integration base", "pinned integration base", "integration target"
                )
            ),
        )
        if not all(
            event[name]
            for name in ("sha", "revision", "worker", "starting_head", "integration_base")
        ):
            raise ObservationError("Candidate identity is incomplete or unsupported")
        if review and review[2] != event["sha"]:
            raise ObservationError("Candidate record contains conflicting SHAs")
    elif kind == "review":
        disposition = re.fullmatch(
            r"(APPROVED|CHANGES REQUESTED)(?: \(advisory; Integrator alone accepts/integrates\))?",
            fields.get("disposition", ""),
        )
        if (
            review
            and "assignment revision" in fields
            and fields["assignment revision"] != review[1]
        ):
            raise ObservationError("Conflicting review assignment revisions")
        if not review or not disposition or review[3] != "selfdev.optimizer":
            raise ObservationError("Independent review identity or disposition is unsupported")
        event.update(
            revision=review[1],
            sha=review[2],
            worker=review[3],
            disposition=disposition[1].lower().replace(" ", "_"),
        )
    else:
        mapping = fields.get("candidate → integration", "")
        modern = re.fullmatch(rf"({SHA.pattern}) → ({SHA.pattern}) via #(\d+)(?:[;,].*)?", mapping)
        if mapping and modern is None:
            raise ObservationError("Unsupported explicit integration mapping")
        mappings = re.findall(
            rf"^Candidate ({SHA.pattern})(?: \(tree {SHA.pattern}\))? -> integration "
            rf"({SHA.pattern}) through #(\d+)(?:[;,.].*)?$",
            clean,
            re.MULTILINE,
        )
        if modern:
            mappings.append((modern[1], modern[2], modern[3]))
        if len(set(mappings)) > 1:
            raise ObservationError("Conflicting integration mapping aliases")
        match = (None, *mappings[0]) if mappings else None
        revision = fields.get("assignment revision")
        if modern or revision is not None:
            if not isinstance(revision, str) or not re.fullmatch(REVISION, revision):
                raise ObservationError("Integration assignment revision is missing")
            event["revision"] = revision
        if not match or int(match[3]) <= 0:
            raise ObservationError("Integration candidate mapping is incomplete or unsupported")
        event.update(
            candidate_sha=match[1],
            sha=match[2],
            worker="selfdev.integrator",
            command_url=f"https://github.com/{repo}/issues/{int(match[3])}",
        )
    event["revision"] = safe_text(event["revision"], 160)
    return event


def work_item_view(
    item: dict[str, Any], events: list[dict[str, Any]], repo: str, error: str | None = None
) -> dict[str, Any]:
    number = item["number"]
    row = {
        "number": number,
        "title": safe_text(item.get("title"), 200),
        "url": f"https://github.com/{repo}/issues/{number}",
        "state": item["state"],
        "updated_at": epoch(item.get("updated_at")),
        "workspace": None,
        "worker": None,
        "branch": None,
        "assignment_revision": None,
        "assignment_state": None,
        "objective": None,
        "initial_head": None,
        "starting_head": None,
        "integration_base": None,
        "status": "unknown",
        "candidate": None,
        "review": None,
        "integration": None,
        "partial": bool(error),
        "error": safe_text(error, 300),
    }
    try:
        body = item.get("body")
        if (
            not isinstance(body, str)
            or item.get("body_truncated")
            or len(body.encode()) > WORK_ITEM_BODY_LIMIT
        ):
            raise ObservationError("Work-item body missing or exceeded size limit")
        if body.split("\n", 1)[0] != "Local Bridge work item":
            raise ObservationError("Unsupported work-item assignment record")
        fields = record_fields(body)
        worker, workspace, branch = (fields.get(key) for key in ("builder", "workspace", "branch"))
        revision = fields.get("assignment revision", "")
        initial, implementation = record_heads(fields)
        row.update(
            workspace=safe_text(workspace, 64),
            worker=safe_text(worker, 64),
            branch=safe_text(branch, 200),
            assignment_revision=safe_text(revision, 160),
            assignment_state=safe_text(fields.get("state"), 64),
            objective=safe_text(fields.get("objective"), 500),
            initial_head=initial,
            starting_head=implementation,
            integration_base=head(
                field_alias(
                    fields, "integration base", "pinned integration base", "integration target"
                )
            ),
        )
        if (
            fields.get("assignment owner") != "selfdev.integrator"
            or worker not in BUILDER_IDENTITIES
            or (workspace, branch) != BUILDER_IDENTITIES[worker]
            or not re.fullmatch(REVISION, revision)
            or not row["initial_head"]
            or not row["integration_base"]
        ):
            raise ObservationError("Assignment identity is incomplete or unsupported")
        events = list(events)
        accepted = head(fields.get("accepted candidate"))
        mapping = re.fullmatch(
            rf"LBFAST #(\d+) .* produced integration SHA ({SHA.pattern}),.*",
            fields.get("integration", ""),
        )
        if accepted and mapping:
            events.append(
                {
                    "kind": "integration",
                    "revision": revision,
                    "candidate_sha": accepted,
                    "sha": mapping[2],
                    "worker": "selfdev.integrator",
                    "url": row["url"],
                    "command_url": f"https://github.com/{repo}/issues/{int(mapping[1])}",
                    "observed_at": row["updated_at"],
                }
            )
        current = [event for event in events if event["revision"] == revision]
        candidates = [event for event in current if event["kind"] == "candidate"]
        if candidates:
            unique = {}
            for event in sorted(candidates, key=lambda event: event["observed_at"]):
                identity = {
                    key: value for key, value in event.items() if key not in ("url", "observed_at")
                }
                previous = unique.get(event["sha"])
                if previous is None:
                    unique[event["sha"]] = event
                elif identity != {
                    key: value
                    for key, value in previous.items()
                    if key not in ("url", "observed_at")
                }:
                    raise ObservationError("Conflicting repeated candidate identity")
            candidates = list(unique.values())
            candidate = max(candidates, key=lambda event: event["observed_at"])
            if any(
                event["observed_at"] == candidate["observed_at"]
                and event["sha"] != candidate["sha"]
                for event in candidates
            ):
                raise ObservationError("Ambiguous candidate order")
            row["candidate"] = copy.deepcopy(candidate)
            if (
                candidate["worker"] != worker
                or candidate["identity"]
                not in (f"{workspace}; {branch}", f"{workspace} / {branch}")
                or candidate["initial_head"] != row["initial_head"]
                or (
                    row["starting_head"] is not None
                    and candidate["starting_head"] != row["starting_head"]
                )
                or candidate["integration_base"] != row["integration_base"]
            ):
                raise ObservationError("Candidate does not match the current assignment")
            reviews = [
                event
                for event in current
                if event["kind"] == "review" and event["sha"] == candidate["sha"]
            ]
            if reviews:
                review = max(reviews, key=lambda event: event["observed_at"])
                row["review"] = copy.deepcopy(review)
                if review["observed_at"] < candidate["observed_at"]:
                    raise ObservationError("Review predates the current candidate record")
                if any(
                    event["observed_at"] == review["observed_at"]
                    and event["disposition"] != review["disposition"]
                    for event in reviews
                ):
                    raise ObservationError("Ambiguous review disposition")
            integrations = [
                event
                for event in events
                if event["kind"] == "integration"
                and event["candidate_sha"] == candidate["sha"]
                and event["revision"] in (None, revision)
            ]
            if integrations:
                integration = max(integrations, key=lambda event: event["observed_at"])
                row["integration"] = {**integration, "revision": safe_text(revision, 160)}
                if len({event["sha"] for event in integrations}) != 1:
                    raise ObservationError("Conflicting integration mappings")
                if (
                    not row["review"]
                    or row["review"]["disposition"] != "approved"
                    or integration["observed_at"] < row["review"]["observed_at"]
                ):
                    raise ObservationError("Integration lacks matching prior independent approval")
        if error:
            raise ObservationError(error)
        row["status"] = (
            "integrated"
            if row["integration"]
            else row["review"]["disposition"]
            if row["review"]
            else "candidate"
            if row["candidate"]
            else "assigned"
            if item["state"] == "open" and fields.get("state", "").startswith("assigned")
            else "unknown"
        )
        if item["state"] == "closed" and row["status"] != "integrated":
            row["status"] = "unknown"
            row["error"] = "Closed Issue has no complete accepted-integration evidence"
    except ObservationError as exc:
        row.update(status="unknown", partial=True, error=safe_text(str(exc), 300))
    return row


class GitHubReader:
    def __init__(self, repo: Path, github_repo: str, branch: str) -> None:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9_.-]+", github_repo):
            raise ValueError("invalid GitHub repository")
        if (
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}", branch)
            or ".." in branch
            or "//" in branch
        ):
            raise ValueError("invalid branch")
        self.repo, self.github_repo, self.branch = repo, github_repo, branch
        self.cache: dict[int, tuple[str, dict[str, Any]]] = {}
        self.attempts: dict[int, float] = {}
        self.work_cache: dict[int, tuple[str, dict[str, Any]]] = {}
        self.work_attempts: dict[int, float] = {}
        self.deadline = 0.0

    def get(self, endpoint: str, query: str | None = None) -> Any:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise ObservationError("GitHub refresh budget exhausted")
        path = (
            endpoint
            if endpoint.startswith("search/issues?")
            else f"repos/{self.github_repo}/{endpoint}"
        )
        argv = ["gh", "api", "--method", "GET", path]
        if query:
            argv.extend(["--jq", query])
        raw = read_command(argv, cwd=self.repo, timeout=min(5, remaining))
        try:
            return json.loads(raw)
        except (ValueError, RecursionError) as exc:
            raise ObservationError("GitHub returned malformed JSON") from exc

    def refs(self) -> tuple[dict[str, Any], bool]:
        self.deadline = time.monotonic() + 10
        result = {"branch": self.branch}
        for name, branch in (("main", "main"), ("runtime", self.branch)):
            value = self.get(f"git/ref/heads/{quote(branch, safe='/')}", ".object.sha")
            if head(value) is None:
                raise ObservationError("GitHub returned invalid ref identity")
            result[name] = value
        return result, False

    def details(self, item: dict[str, Any]) -> dict[str, Any]:
        number, count = item["number"], item.get("comments", 0)
        if type(count) is not int or count < 0:
            raise ObservationError("GitHub returned invalid comment count")
        if not count:
            return {"result": None, "result_at": None, "partial": False, "malformed": False}
        page = max(1, (count + 99) // 100)
        response = self.get(
            f"issues/{number}/comments?per_page=100&page={page}", COMMAND_COMMENT_QUERY
        )
        if (
            not isinstance(response, dict)
            or type(response.get("count")) is not int
            or not 0 <= response["count"] <= 100
            or not isinstance(response.get("items"), list)
            or len(response["items"]) > min(1, response["count"])
        ):
            raise ObservationError("GitHub returned invalid comments")
        incomplete = response["count"] != min(100, count - (page - 1) * 100)
        result, result_at, malformed = None, None, False
        for comment in response["items"]:
            if (
                not isinstance(comment, dict)
                or type(comment.get("body_truncated")) is not bool
                or not isinstance(comment.get("body"), str)
                or not comment["body"].startswith("LBFAST RESULT")
            ):
                raise ObservationError("GitHub returned invalid result projection")
            projected, invalid = project_result(comment.get("body"), number)
            if comment["body_truncated"]:
                projected, invalid = None, True
            if projected is not None or invalid:
                result, result_at, malformed = projected, epoch(comment.get("created_at")), invalid
        return {
            "result": result,
            "result_at": result_at,
            "partial": page > 1 or incomplete,
            "malformed": malformed,
            "retry": incomplete,
            "error": "Comment count changed during collection" if incomplete else None,
        }

    def work_details(self, item: dict[str, Any]) -> dict[str, Any]:
        count = item.get("comments")
        if type(count) is not int or count < 0:
            raise ObservationError("Invalid work-item comment count")
        events, errors = [], []
        retry = False
        last_page = max(1, (count + 49) // 50)
        pages = sorted({1, last_page}) if count else []
        if count > 100:
            errors.append("Comment history exceeds 100-comment observation window")
        seen = set()
        for page in pages:
            comments = self.get(
                f"issues/{item['number']}/comments?per_page=50&page={page}", WORK_COMMENT_QUERY
            )
            expected = min(50, count - (page - 1) * 50)
            if not isinstance(comments, list) or len(comments) > 50:
                raise ObservationError("Invalid work-item comment response")
            if len(comments) != expected:
                errors.append("Comment count changed during collection")
                retry = True
            for comment in comments:
                try:
                    event = work_event(comment, self.github_repo, item["number"])
                except ObservationError as exc:
                    errors.append(str(exc))
                    continue
                if event is not None and event["url"] not in seen:
                    events.append(event)
                    seen.add(event["url"])
        return {"events": events, "error": errors[0] if errors else None, "retry": retry}

    def work_items(self) -> tuple[dict[str, Any], bool]:
        """A separate title search retains work evidence beyond the noisy command window."""
        self.deadline = time.monotonic() + 20
        issues, partial, omitted = {}, False, 0
        for state, limit in (("open", 30), ("closed", 20)):
            query = quote(
                f'repo:{self.github_repo} is:issue in:title "Local Bridge work item" state:{state}',
                safe="",
            )
            page = self.get(
                f"search/issues?q={query}&sort=updated&order=desc&per_page={limit}&page=1",
                WORK_ITEM_QUERY,
            )
            if (
                not isinstance(page, dict)
                or not isinstance(page.get("items"), list)
                or type(page.get("count")) is not int
                or page["count"] < 0
                or type(page.get("incomplete")) is not bool
                or len(page["items"]) > min(limit, page["count"])
            ):
                raise ObservationError("Invalid work-item search response")
            omitted += max(0, page["count"] - len(page["items"]))
            partial |= page["incomplete"] or page["count"] > len(page["items"])
            for item in page["items"]:
                if (
                    not isinstance(item, dict)
                    or type(item.get("number")) is not int
                    or not 0 < item["number"] < 2**63
                    or item.get("state") not in ("open", "closed")
                    or epoch(item.get("updated_at")) is None
                ):
                    raise ObservationError("Invalid work-item Issue identity")
                if not str(item.get("title", "")).startswith("Local Bridge work item"):
                    partial = True
                    continue
                issues[item["number"]] = item
        self.work_cache = {
            number: cached for number, cached in self.work_cache.items() if number in issues
        }
        self.work_attempts = {
            number: stamp for number, stamp in self.work_attempts.items() if number in issues
        }
        ordered = sorted(
            issues.values(),
            key=lambda item: (
                item["number"] in self.work_cache,
                self.work_cache.get(item["number"], (None, {}))[0] == item["updated_at"]
                and not self.work_cache.get(item["number"], (None, {}))[1].get("retry"),
                self.work_attempts.get(item["number"], 0),
                item["state"] != "open",
                -item["number"],
            ),
        )
        output, detail_reads = [], 0
        for item in ordered:
            number, updated = item["number"], item["updated_at"]
            cached = self.work_cache.get(number)
            error = None
            if cached is None or cached[0] != updated or cached[1].get("retry"):
                if detail_reads < 8 and time.monotonic() < self.deadline:
                    detail_reads += 1
                    self.work_attempts[number] = time.monotonic()
                    try:
                        self.work_cache[number] = (updated, self.work_details(item))
                    except ObservationError as exc:
                        error = str(exc)
                else:
                    error = "Work-item comments deferred by refresh budget"
            cached = self.work_cache.get(number)
            detail = cached[1] if cached else {"events": [], "error": "Comments unavailable"}
            if cached is not None and cached[0] != updated:
                error = error or "Comment evidence is stale"
            row = work_item_view(item, detail["events"], self.github_repo, error or detail["error"])
            output.append(row)
            partial |= row["partial"]
        output.sort(key=lambda row: (row["updated_at"], row["number"]), reverse=True)
        value = {"items": output, "omitted": omitted}
        if (
            len(output) > WORK_ITEM_LIMIT
            or len(json.dumps(value, ensure_ascii=True).encode()) > 256 * 1024
        ):
            raise ObservationError("Work-item view exceeded size limit")
        return value, partial

    def commands(self) -> tuple[dict[str, Any], bool]:
        self.deadline = time.monotonic() + 20
        issues: dict[int, dict[str, Any]] = {}
        partial = False
        for state, pages, per_page in (("open", 2, 100), ("closed", 2, 100)):
            for page in range(1, pages + 1):
                page_data = self.get(
                    f"issues?state={state}&sort=updated&direction=desc&per_page={per_page}&page={page}",
                    ISSUE_QUERY,
                )
                if (
                    not isinstance(page_data, dict)
                    or not isinstance(page_data.get("items"), list)
                    or type(page_data.get("count")) is not int
                    or not 0 <= page_data["count"] <= per_page
                ):
                    raise ObservationError("GitHub returned invalid issue list")
                values = page_data["items"]
                if len(values) > page_data["count"]:
                    raise ObservationError("GitHub returned invalid projected issue count")
                partial |= page_data["count"] == per_page and page == pages
                for item in values:
                    if not isinstance(item, dict) or not str(item.get("title", "")).startswith(
                        "LBFAST "
                    ):
                        continue
                    if (
                        type(item.get("number")) is not int
                        or not 0 < item["number"] < 2**63
                        or item.get("state") not in {"open", "closed"}
                    ):
                        raise ObservationError("GitHub returned invalid Issue identity")
                    issues[item["number"]] = item
                if page_data["count"] < per_page:
                    break
        self.cache = {number: cached for number, cached in self.cache.items() if number in issues}
        self.attempts = {
            number: stamp for number, stamp in self.attempts.items() if number in issues
        }
        # Fair retries: never let unreadable new entries starve changed cached outcomes.
        ordered = sorted(
            issues.values(),
            key=lambda item: (
                self.cache.get(item["number"], (None, {}))[0] == str(item.get("updated_at", ""))
                and not self.cache.get(item["number"], (None, {}))[1].get("retry"),
                self.attempts.get(item["number"], 0),
                item.get("state") != "open",
                -item["number"],
            ),
        )
        detail_reads = 0
        output = []
        for item in ordered:
            number = item["number"]
            updated = str(item.get("updated_at", ""))
            cached = self.cache.get(number)
            detail_error = None
            if cached is None or cached[0] != updated or cached[1].get("retry"):
                if detail_reads < 20 and time.monotonic() < self.deadline:
                    detail_reads += 1
                    self.attempts[number] = time.monotonic()
                    try:
                        self.cache[number] = (updated, self.details(item))
                    except ObservationError as exc:
                        detail_error = str(exc)
                else:
                    detail_error = "Result collection deferred by refresh budget"
            cached = self.cache.get(number)
            current = cached is not None and cached[0] == updated and detail_error is None
            detail = (
                cached[1]
                if cached
                else {"result": None, "result_at": None, "partial": True, "malformed": False}
            )
            if detail.get("retry"):
                current = False
                detail_error = detail_error or detail.get("error")
            result = detail["result"]
            identity = command_identity(item.get("request"), result)
            status = "unknown"
            if current and not detail["malformed"]:
                if result:
                    status = (
                        "blocked"
                        if result.get("recovery_pending")
                        or result.get("consultation_pending")
                        or result.get("local_job_pending")
                        or result.get("workspace_recovery", {}).get("state") == "blocked"
                        else "succeeded"
                        if result["ok"]
                        else "failed"
                    )
                    if identity["operation"] == "consult" and (
                        (result.get("outcome") == "unknown" and status != "blocked")
                        or (status == "succeeded" and result.get("outcome") != "completed")
                    ):
                        status = "unknown"
                elif (
                    item["state"] == "open"
                    and not detail["partial"]
                    and identity["operation"] is not None
                ):
                    status = "queued"
            view = {
                "number": number,
                "title": safe_text(item.get("title"), 200),
                "url": f"https://github.com/{self.github_repo}/issues/{number}",
                **identity,
                "state": item["state"],
                "status": status,
                "result": result,
                "result_at": detail["result_at"],
                "partial": detail["partial"]
                or not current
                or bool(
                    result
                    and (result.get("result_truncated") or result.get("diagnostic_truncated"))
                ),
                "error": detail_error,
                "malformed": detail["malformed"],
            }
            for field in ("created_at", "updated_at", "closed_at"):
                view[field] = epoch(item.get(field))
            output.append(view)
            partial |= view["partial"]
        output.sort(key=lambda item: (item["updated_at"] or 0, item["number"]), reverse=True)
        trim_diagnostics(output)
        window, window_partial = command_window(output)
        return window, partial or window_partial
