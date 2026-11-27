"""Deterministic exact-text edit primitives for LBFAST."""

from __future__ import annotations

from typing import Any


class EditError(ValueError):
    """Raised when an exact edit request is invalid or ambiguous."""


def apply_exact_edits(text: str, raw_edits: Any, *, max_edits: int = 100) -> tuple[str, int]:
    """Apply ordered exact replacements and return (new_text, payload_bytes)."""
    if not isinstance(raw_edits, list) or not raw_edits:
        raise EditError("edits must be a non-empty list")
    if len(raw_edits) > max_edits:
        raise EditError(f"too many edits; maximum is {max_edits}")

    current = text
    payload_bytes = 0
    for index, item in enumerate(raw_edits):
        if not isinstance(item, dict) or set(item) != {"old", "new"}:
            raise EditError(f"edit {index} must contain exactly old and new")
        old, new = item["old"], item["new"]
        if not isinstance(old, str) or not isinstance(new, str):
            raise EditError(f"edit {index} old and new must be text")
        if not old:
            raise EditError(f"edit {index} old must not be empty")
        if old == new:
            raise EditError(f"edit {index} must change text")

        matches = current.count(old)
        if matches != 1:
            raise EditError(f"edit {index} old text must match exactly once; found {matches}")
        payload_bytes += len(old.encode()) + len(new.encode())
        current = current.replace(old, new, 1)

    return current, payload_bytes
