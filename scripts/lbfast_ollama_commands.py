"""Read-only local inference admission and original-Issue job receipts."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from scripts.lbfast_advisor import SHA, _git, _source
from scripts.lbfast_base import AgentError, redact_diagnostic

IDENTIFIER = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
LOCAL_OPS = {"ollama-status", "ollama-submit", "ollama-job-status", "ollama-artifact"}


def prepare_local_job(repo, request: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    """Freeze exact tracked source without depending on paid advisor configuration."""
    required = {
        "version",
        "op",
        "workspace",
        "worker",
        "run",
        "head",
        "profile",
        "objective",
        "excerpts",
    }
    if set(request) != required or type(request["version"]) is not int or request["version"] != 3:
        raise AgentError("ollama-submit fields are invalid")
    if request["op"] != "ollama-submit" or request["profile"] != "local":
        raise AgentError("ollama-submit requires the local profile")
    if not config["enabled"] or config["model"] is None:
        raise AgentError("Ollama local profile is disabled or not pinned to an installed model")
    for key in ("workspace", "worker", "run"):
        if not isinstance(request[key], str) or IDENTIFIER.fullmatch(request[key]) is None:
            raise AgentError(f"ollama-submit {key} is invalid")
    head = request["head"]
    if not isinstance(head, str) or SHA.fullmatch(head) is None:
        raise AgentError("ollama-submit head must be an exact commit SHA")
    if _git(repo, "rev-parse", "HEAD").decode().strip() != head:
        raise AgentError("ollama-submit head does not match the current checkout")
    objective = request["objective"]
    if not isinstance(objective, str) or not objective.strip() or len(objective.encode()) > 8192:
        raise AgentError("ollama-submit objective must contain 1 to 8192 UTF-8 bytes")
    excerpts = request["excerpts"]
    if not isinstance(excerpts, list) or not 1 <= len(excerpts) <= 8:
        raise AgentError("ollama-submit requires one to eight tracked excerpts")
    evidence, sources, seen = [], [], set()
    for excerpt in excerpts:
        item, content = _source(repo, head, excerpt)
        key = (item["path"], item["start_line"], item["end_line"])
        if key in seen:
            raise AgentError("ollama-submit contains duplicate excerpts")
        seen.add(key)
        evidence.append(item)
        sources.append(dict(item, content=content))
        if sum(len(source["content"].encode()) for source in sources) > 32768:
            raise AgentError("Ollama source context exceeds 32768 bytes")
    safe = redact_diagnostic(objective)
    source_input = {"head": head, "objective": safe, "excerpts": sources}
    input_sha = hashlib.sha256(
        json.dumps(source_input, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()
    from scripts.lbfast_ollama_worker import (
        OllamaFailure,
        prepare_body,
        request_controls,
        sampling_options,
    )

    try:
        sampling = sampling_options(config.get("sampling", {}))
    except OllamaFailure:
        raise AgentError("Ollama sampling settings are invalid") from None
    try:
        controls = request_controls(config)
    except OllamaFailure:
        raise AgentError("Ollama thinking or timeout settings are invalid") from None
    prepared = {
        **source_input,
        **{key: request[key] for key in ("workspace", "worker", "run")},
        **{key: config[key] for key in ("model", "digest", "num_ctx", "num_predict")},
        "input_sha": input_sha,
        "sampling": sampling,
        **controls,
        "context": evidence,
        "objective_redacted": safe != objective,
    }
    # Conservative byte-based allowance leaves room for output and chat framing;
    # the worker checks its actual serialized messages before contacting Ollama.
    if (
        len(json.dumps(source_input, ensure_ascii=False).encode())
        > config["num_ctx"] - config["num_predict"] - 512
    ):
        raise AgentError(
            "Ollama excerpts exceed the configured context allowance; select fewer lines"
        )
    try:
        prepare_body(prepared)
    except OllamaFailure as exc:
        raise AgentError(str(exc)) from None
    return prepared


class OllamaMixin:
    def local_jobs(self):
        from scripts.lbfast_local_jobs import LocalJobs

        return LocalJobs(self.repo)

    def publish_pending_local_job(self, number: int, completed: bool) -> bool:
        from scripts.lbfast_local_jobs import job_store_exists

        # Never initialize a local store just to inspect an unrelated Issue.
        try:
            if not job_store_exists(self.repo):
                return False
            receipt = self.local_jobs().replay(number)
        except OSError as exc:
            raise AgentError("local job state is unavailable") from exc
        if receipt is None:
            return False
        if not completed:
            self.publish_result(number, {"ok": True, "issue": number, **receipt, "replayed": True})
        self.close_observed(number)
        return True

    def local_job_tick(self) -> None:
        try:
            from scripts.lbfast_local_jobs import job_store_exists

            if not job_store_exists(self.repo):
                return
            self.local_jobs().tick()
        except Exception as exc:  # noqa: BLE001 -- local faults cannot stop control operations.
            self.observe("error", "local_jobs", exc)

    def ollama_command(self, request, number, workspace, target):
        from scripts.lbfast_ollama import inventory, load_config

        op = request["op"]
        if type(request.get("version")) is not int:
            raise AgentError("Ollama commands require protocol version 3")
        if op != "ollama-submit":
            fields = {"version", "op", "workspace"}
            if op in {"ollama-job-status", "ollama-artifact"}:
                fields.add("job_id")
            if op == "ollama-artifact":
                fields.add("offset")
            if not set(request) <= fields:
                raise AgentError("Ollama query fields are invalid")
        if op == "ollama-status":
            result = {"operation": op, "inventory": inventory()}
            try:
                result["configuration"] = load_config(self.repo)
            except AgentError as exc:
                result["configuration_error"] = redact_diagnostic(str(exc))[:1000]
            try:
                result["jobs"] = self.local_jobs().status(None)
            except AgentError as exc:
                result["jobs"] = {
                    "resource": "blocked",
                    "error": redact_diagnostic(str(exc))[:1000],
                }
            return result
        if op == "ollama-submit":
            target.require_branch()
            config = load_config(self.repo)
            prepared = prepare_local_job(target.repo, request, config)
            prepared["github_repo"] = workspace.github_repo
            # This public anchor prevents an edited Issue from changing operation
            # if the durable local store later becomes unreadable.
            self.publish_result(
                number,
                {
                    "ok": False,
                    "issue": number,
                    "operation": op,
                    "workspace": workspace.name,
                    "github_repo": workspace.github_repo,
                    "local_job_pending": True,
                },
                blocked=True,
            )
            return self.local_jobs().submit(number, prepared)
        if op == "ollama-job-status":
            return {"operation": op, **self.local_jobs().status(request.get("job_id"))}
        return {
            "operation": op,
            **self.local_jobs().artifact(request.get("job_id"), request.get("offset", 0)),
        }
