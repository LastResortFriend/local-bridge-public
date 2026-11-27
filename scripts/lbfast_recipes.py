"""Fixed named LBFAST recipes with no request-supplied command text."""

from __future__ import annotations

from typing import Any

from scripts.lbfast_base import AgentError
from scripts.lbfast_opencode import RECIPES as OPENCODE_RECIPES
from scripts.lbfast_opencode import operate as opencode_operate

RECIPE_NAMES = frozenset({"inspect-status", "full-verify"}) | OPENCODE_RECIPES


def run_recipe(target: Any, name: Any) -> dict[str, Any]:
    if not isinstance(name, str) or name not in RECIPE_NAMES:
        raise AgentError(f"unknown recipe: {name!r}")
    if name in OPENCODE_RECIPES:
        result = opencode_operate(target, name)
    elif name == "inspect-status":
        result = target.status()
    elif name == "full-verify":
        result = target.test({"verify": "full"})
    else:  # pragma: no cover - guarded by the fixed allowlist
        raise AgentError(f"unimplemented recipe: {name}")
    return {**result, "operation": "recipe", "recipe": name}
