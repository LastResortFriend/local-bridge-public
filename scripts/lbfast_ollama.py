"""Operator-controlled Ollama configuration and bounded read-only loopback inventory."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

from scripts.lbfast_base import AgentError
from scripts.lbfast_ollama_worker import (
    OllamaFailure,
    inventory,
    normalize_digest,
    request_controls,
    sampling_options,
    valid_model,
)

__all__ = ["inventory", "load_config", "validate_config"]


def validate_config(document: Any) -> dict[str, Any]:
    required = {"version", "enabled", "model", "digest", "num_ctx", "num_predict"}
    if (
        not isinstance(document, dict)
        or not required <= set(document)
        or not set(document) <= required | {"sampling", "think", "timeout_seconds"}
    ):
        raise AgentError("Ollama configuration fields are invalid")
    if type(document["version"]) is not int or document["version"] != 1:
        raise AgentError("Ollama configuration version must be 1")
    if type(document["enabled"]) is not bool:
        raise AgentError("Ollama enabled must be boolean")
    model, digest = document["model"], document["digest"]
    if (model is not None or digest is not None) and (
        not valid_model(model)
        or "cloud" in model.lower()
        or not isinstance(digest, str)
        or normalize_digest(digest) != digest
    ):
        raise AgentError("Ollama requires a local model name and pinned SHA256 digest")
    context, predict = document["num_ctx"], document["num_predict"]
    if (
        type(context) is not int
        or not 512 <= context <= 32768
        or type(predict) is not int
        or not 64 <= predict <= 8192
        or predict + 512 > context
    ):
        raise AgentError("Ollama context and prediction limits are invalid")
    result = dict(document)
    try:
        request_controls(document)
    except OllamaFailure:
        raise AgentError("Ollama thinking or timeout settings are invalid") from None
    if "sampling" in document:
        try:
            result["sampling"] = sampling_options(document["sampling"])
        except OllamaFailure:
            raise AgentError("Ollama sampling settings are invalid") from None
    return result


def load_config(repo: Path) -> dict[str, Any]:
    try:
        directory_fd = os.open(repo / "config", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fd = os.open(
                "ollama.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd
            )
        finally:
            os.close(directory_fd)
    except OSError:
        raise AgentError("Ollama configuration unavailable") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise AgentError("Ollama configuration must be a regular file")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(4097)
        if len(raw) > 4096:
            raise AgentError("Ollama configuration exceeds size limit")
        return validate_config(json.loads(raw))
    except (OSError, ValueError, RecursionError):
        raise AgentError("Cannot load Ollama configuration") from None
    finally:
        os.close(fd)
