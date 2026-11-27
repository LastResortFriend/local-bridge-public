#!/usr/bin/env python3
"""Local Bridge fast-agent compatibility entrypoint."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.lbfast_base import (
    ACTIVE_MARKER,
    MAX_BYTES,
    MAX_FILES,
    PREFIX,
    AgentError,
    git,
    issue_trailer,
    run,
    valid_path,
)
from scripts.lbfast_runtime import Agent, main

__all__ = [
    "ACTIVE_MARKER",
    "MAX_BYTES",
    "MAX_FILES",
    "PREFIX",
    "Agent",
    "AgentError",
    "git",
    "issue_trailer",
    "main",
    "run",
    "valid_path",
]

if __name__ == "__main__":
    raise SystemExit(main())
