"""GitHub Issue transport mixin for LBFAST."""

from __future__ import annotations

import json
from typing import Any

from scripts.lbfast_base import PREFIX, AgentError, redact_diagnostic, run

# Includes the complete Markdown envelope and ASCII-escaped JSON. Keep headroom
# below the practical Issue/comment transport ceiling, shared with dashboard reads.
MAX_RESULT_BYTES = 60_000


def _safe_diagnostics(value: Any) -> Any:
    """Sanitize diagnostic fields while leaving command outcomes and identities intact."""
    diagnostic_keys = {
        "error",
        "cleanup_error",
        "coordination_error",
        "recovery_warning",
        "diagnostic_tail",
        "output",
        "launch_error",
    }
    if isinstance(value, dict):
        return {
            key: redact_diagnostic(item)
            if key in diagnostic_keys and isinstance(item, str)
            else _safe_diagnostics(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_safe_diagnostics(item) for item in value]
    return value


def _text_budget(value: str, budget: int, *, tail: bool = False) -> str:
    """Bound the ASCII JSON representation, including escaped Unicode and controls."""
    low, high = 0, min(len(value), budget)
    while low < high:
        middle = (low + high + 1) // 2
        text = value[-middle:] if tail else value[:middle]
        if len(json.dumps(text, ensure_ascii=True)) <= budget:
            low = middle
        else:
            high = middle - 1
    return (value[-low:] if tail else value[:low]) if low else ""


def _fields(value: Any, keys: tuple[str, ...], budget: int = 256) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    result = {}
    for key in keys:
        if key not in value:
            continue
        item = value[key]
        if isinstance(item, str):
            result[key] = _text_budget(item, budget)
        elif item is None or type(item) is bool or (type(item) is int and abs(item) < 2**63):
            result[key] = item
    return result


def result_body(result: dict[str, Any]) -> str:
    def encode(value: dict[str, Any]) -> str:
        return (
            "LBFAST RESULT\n```json\n"
            + json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
            + "\n```\n"
        )

    result = _safe_diagnostics(result)
    # Repository inspection errors are a list of diagnostic strings.
    repository = result.get("repository_after")
    if isinstance(repository, dict) and isinstance(repository.get("errors"), list):
        repository["errors"] = [
            redact_diagnostic(error) if isinstance(error, str) else error
            for error in repository["errors"]
        ]
    body = encode(result)
    if len(body.encode("utf-8")) <= MAX_RESULT_BYTES:
        return body
    keys = (
        "ok",
        "issue",
        "operation",
        "workspace",
        "github_repo",
        "branch",
        "parent",
        "head",
        "tree",
        "recipe",
        "recovered",
        "recovered_push",
        "recovery_pending",
        "consultation_pending",
        "local_job_pending",
        "workspace_unresolved",
        "stage",
    )
    summary = _fields(result, keys)
    for key, budget in (
        ("error", 2048),
        ("coordination_error", 1024),
        ("cleanup_error", 1024),
        ("recovery_warning", 1024),
    ):
        if isinstance(result.get(key), str):
            summary[key] = _text_budget(result[key], budget, tail=True)
    summary["result_truncated"] = True
    recovery = result.get("workspace_recovery")
    if isinstance(recovery, dict):
        # A successful diagnostic can still describe a blocked workspace. Keep
        # that state even when unrelated output exhausts the transport budget.
        summary["workspace_recovery"] = _fields(
            recovery, ("state", "stage", "observed_at", "issue", "checked_at")
        )
        if isinstance(recovery.get("error"), str):
            summary["workspace_recovery"]["error"] = _text_budget(
                recovery["error"], 2048, tail=True
            )
    verification = result.get("verification", {})
    if not isinstance(verification, dict):
        verification = {}
    summary["verification"] = _fields(
        verification,
        (
            "mode",
            "ok",
            "step",
            "returncode",
            "timed_out",
            "output_truncated",
            "verification_profile",
            "scope",
            "tested_head",
        ),
    )
    steps = verification.get("steps")
    if isinstance(steps, list):
        summary["verification"]["steps"] = [
            _fields(step, ("step", "returncode", "timed_out", "launch_error")) for step in steps[:3]
        ]
    for key in ("counts", "test_summary"):
        if isinstance(verification.get(key), dict):
            summary["verification"][key] = _fields(
                verification[key],
                (
                    "passed",
                    "failed",
                    "skipped",
                    "errors",
                    "collected",
                    "xfailed",
                    "xpassed",
                    "deselected",
                ),
                64,
            )
    if isinstance(repository, dict):
        summary["repository_after"] = _fields(repository, ("branch", "head", "clean"))
        errors = repository.get("errors")
        if isinstance(errors, list):
            summary["repository_after"]["errors"] = [
                _text_budget(error, 512, tail=True)
                for error in errors[:3]
                if isinstance(error, str)
            ]
    if isinstance(result.get("command"), dict):
        summary["command"] = _fields(
            result["command"], ("executable", "returncode", "timed_out", "launch_error")
        )
    if result.get("operation") == "consult":
        # A clipped advisory answer is not a completed review. Preserve paid-call
        # identity/accounting independently of the remaining answer-text budget.
        summary.update(
            _fields(
                result,
                (
                    "advisory",
                    "outcome",
                    "profile",
                    "model",
                    "requested_model",
                    "returned_model",
                    "provider_id",
                    "worker",
                    "run",
                    "replayed",
                    "finish_reason",
                    "usage_complete",
                    "estimated_cost_usd",
                    "accounted_usd",
                    "reservation_exceeded",
                    "text_truncated",
                    "error_kind",
                    "http_status",
                ),
            )
        )
        usage = result.get("usage")
        if "usage" in result:
            summary["usage"] = (
                _fields(
                    usage,
                    (
                        "prompt_tokens",
                        "completion_tokens",
                        "total_tokens",
                        "prompt_cache_hit_tokens",
                        "prompt_cache_miss_tokens",
                        "reasoning_tokens",
                    ),
                )
                if isinstance(usage, dict)
                else None
            )
        text = result.get("text")
        if isinstance(text, str):
            summary["text"] = text
        if len(encode(summary).encode("utf-8")) > MAX_RESULT_BYTES:
            summary["text_truncated"] = True
            if summary.get("outcome") == "completed":
                summary.update(ok=False, outcome="incomplete")
            low, high = 0, len(text) if isinstance(text, str) else 0
            while low < high:
                middle = (low + high + 1) // 2
                summary["text"] = text[:middle]
                if len(encode(summary).encode("utf-8")) <= MAX_RESULT_BYTES:
                    low = middle
                else:
                    high = middle - 1
            summary["text"] = text[:low] if isinstance(text, str) else ""
        if summary.get("outcome") == "completed" and not summary.get("text"):
            summary.update(ok=False, outcome="incomplete")
        body = encode(summary)
        if len(body.encode("utf-8")) > MAX_RESULT_BYTES:
            raise AgentError("result identity exceeds transport budget")
        return body
    # Keep the actual verification evidence even when the failure has a short error message.
    diagnostic = str(
        verification.get("output") or verification.get("diagnostic_tail") or result.get("error", "")
    )
    low, high = 0, min(len(diagnostic), MAX_RESULT_BYTES)
    while low < high:
        middle = (low + high + 1) // 2
        summary["diagnostic_tail"] = diagnostic[-middle:]
        if len(encode(summary).encode("utf-8")) <= MAX_RESULT_BYTES:
            low = middle
        else:
            high = middle - 1
    summary["diagnostic_tail"] = diagnostic[-low:] if low else ""
    body = encode(summary)
    if len(body.encode("utf-8")) > MAX_RESULT_BYTES:
        raise AgentError("result identity exceeds transport budget")
    return body


def is_final_result(body: str) -> bool:
    if not body.startswith("LBFAST RESULT"):
        return False
    try:
        result = json.loads(body.split("```json\n", 1)[1].split("\n```", 1)[0])
    except (ValueError, IndexError):
        return True  # Preserve the legacy completion rule for older result comments.
    return not (
        isinstance(result, dict)
        and (
            result.get("recovery_pending") is True
            or result.get("consultation_pending") is True
            or result.get("local_job_pending") is True
        )
    )


class GitHubMixin:
    def local_job_reservation_seen(self, number: int) -> bool:
        return getattr(self, "_local_job_reservation", None) == number

    def consultation_reservation_seen(self, number: int) -> bool:
        return getattr(self, "_consultation_reservation", None) == number

    def issues(self) -> list[dict[str, Any]]:
        owner, name = self.github_repo.split("/")
        query = """
        query($owner: String!, $name: String!) {
          viewer { login }
          repository(owner: $owner, name: $name) {
            nameWithOwner isPrivate
            issues(first: 100, states: OPEN, filterBy: {createdBy: $owner},
                   orderBy: {field: UPDATED_AT, direction: DESC}) {
              nodes { number title body viewerDidAuthor lastEditedAt }
            }
          }
        }
        """
        response = run(
            [
                "gh",
                "api",
                "--hostname",
                "github.com",
                "graphql",
                "-f",
                f"query={query}",
                "-f",
                f"owner={owner}",
                "-f",
                f"name={name}",
            ],
            timeout=30,
        )
        data = json.loads(response.stdout)["data"]
        mailbox = data["repository"]
        if (
            not mailbox
            or mailbox["isPrivate"] is not True
            or mailbox["nameWithOwner"].casefold() != self.github_repo.casefold()
            or data["viewer"]["login"].casefold() != owner.casefold()
        ):
            raise AgentError("Use a private mailbox repository owned by the signed-in account")
        return sorted(
            (
                item
                for item in mailbox["issues"]["nodes"]
                if item["viewerDidAuthor"] is True
                and item["lastEditedAt"] is None
                and item["title"].startswith(PREFIX)
            ),
            key=lambda item: item["number"],
        )

    def completed(self, number: int) -> bool:
        p = run(
            ["gh", "issue", "view", str(number), "--repo", self.github_repo, "--json", "comments"],
            timeout=30,
        )
        value = json.loads(p.stdout)
        comments = value.get("comments", []) if isinstance(value, dict) else []
        comments = [c for c in comments if isinstance(c, dict) and c.get("viewerDidAuthor") is True]
        self._consultation_reservation = None
        self._local_job_reservation = None
        for comment in comments:
            body = str(comment.get("body", "")) if isinstance(comment, dict) else ""
            if not body.startswith("LBFAST RESULT"):
                continue
            try:
                record = json.loads(body.split("```json\n", 1)[1].split("\n```", 1)[0])
            except (ValueError, IndexError):
                continue
            if (
                isinstance(record, dict)
                and record.get("issue") == number
                and record.get("operation") == "consult"
                and record.get("consultation_pending") is True
                and record.get("outcome") == "reserved"
            ):
                self._consultation_reservation = number
            if (
                isinstance(record, dict)
                and record.get("issue") == number
                and record.get("operation") == "ollama-submit"
                and record.get("local_job_pending") is True
            ):
                self._local_job_reservation = number
        return any(
            isinstance(c, dict) and is_final_result(str(c.get("body", ""))) for c in comments
        )

    def comment(self, number: int, result: dict[str, Any]) -> None:
        body = result_body(result)
        run(
            ["gh", "issue", "comment", str(number), "--repo", self.github_repo, "--body-file", "-"],
            input_text=body,
            timeout=30,
        )

    def comment_blocked(self, number: int, result: dict[str, Any]) -> None:
        body = result_body(result)
        p = run(
            ["gh", "issue", "view", str(number), "--repo", self.github_repo, "--json", "comments"],
            timeout=30,
        )
        comments = json.loads(p.stdout).get("comments", [])
        if not any(
            isinstance(c, dict) and c.get("viewerDidAuthor") is True and c.get("body") == body
            for c in comments
        ):
            self.comment(number, result)

    def close(self, number: int) -> None:
        run(
            [
                "gh",
                "issue",
                "close",
                str(number),
                "--repo",
                self.github_repo,
                "--reason",
                "completed",
            ],
            timeout=30,
        )
