from typing import Any

import pytest

from scripts.lbfast_base import AgentError
from scripts.lbfast_recipes import RECIPE_NAMES, run_recipe


class FakeTarget:
    def __init__(self, verification_profile: str = "local-bridge") -> None:
        self.test_request: dict[str, Any] | None = None
        self.verification_profile = verification_profile

    def status(self) -> dict[str, Any]:
        return {"operation": "status", "head": "abc", "working_tree": ""}

    def test(self, request: dict[str, Any]) -> dict[str, Any]:
        self.test_request = request
        return {
            "operation": "test",
            "verification": {
                "ok": True,
                "verification_profile": self.verification_profile,
            },
        }


def test_recipe_names_are_fixed() -> None:
    assert RECIPE_NAMES == {
        "inspect-status",
        "full-verify",
        "opencode-status",
        "opencode-up",
        "opencode-stop",
        "opencode-deepseek-setup",
        "opencode-deepseek-check",
        "opencode-job-start",
        "opencode-job-status",
        "opencode-job-stop",
    }


def test_inspect_status_recipe_uses_status_only() -> None:
    target = FakeTarget()
    result = run_recipe(target, "inspect-status")
    assert result["operation"] == "recipe"
    assert result["recipe"] == "inspect-status"
    assert result["head"] == "abc"
    assert target.test_request is None


def test_full_verify_recipe_supplies_fixed_verify_request() -> None:
    target = FakeTarget()
    result = run_recipe(target, "full-verify")
    assert result["operation"] == "recipe"
    assert result["recipe"] == "full-verify"
    assert result["verification"]["ok"] is True
    assert target.test_request == {"verify": "full"}
    assert result["verification"]["verification_profile"] == "local-bridge"


def test_full_verify_recipe_preserves_selected_workspace_profile() -> None:
    target = FakeTarget("python-project")
    result = run_recipe(target, "full-verify")
    assert result["verification"]["verification_profile"] == "python-project"
    assert target.test_request == {"verify": "full"}


def test_unknown_recipe_rejects_request_supplied_command_shape() -> None:
    target = FakeTarget()
    with pytest.raises(AgentError, match="unknown recipe"):
        run_recipe(target, {"argv": ["sh", "-c", "anything"]})
