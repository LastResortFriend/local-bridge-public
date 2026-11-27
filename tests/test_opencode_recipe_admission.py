"""The existing controller remains the authority for container lifecycle."""

from types import SimpleNamespace

import pytest

from scripts import lbfast_runtime as runtime
from scripts.lbfast_base import AgentError


@pytest.mark.parametrize("recipe", ["opencode-up", "opencode-stop", "opencode-deepseek-setup"])
def test_lifecycle_requires_current_control_claim_before_any_effect(monkeypatch, recipe):
    spec = SimpleNamespace(name="local-bridge", recipes={recipe}, github_repo="owner/repo")
    target = SimpleNamespace(head=lambda: "a" * 40)
    calls = []

    def require(*args):
        calls.append(args)
        raise AgentError("live claim required")

    control = SimpleNamespace(
        target_agent=lambda _request: (spec, target),
        recovery_blocker=lambda _workspace: None,
        require_write_claim=require,
    )
    monkeypatch.setattr(runtime, "run_recipe", lambda *_args: pytest.fail("unauthorized effect"))
    with pytest.raises(AgentError, match="live claim"):
        runtime.Agent.execute(control, {"version": 3, "op": "recipe", "recipe": recipe}, 1)
    assert calls == [("local-bridge", None, "a" * 40)]


def test_status_needs_no_claim(monkeypatch):
    spec = SimpleNamespace(
        name="local-bridge", recipes={"opencode-status"}, github_repo="owner/repo"
    )
    control = SimpleNamespace(
        target_agent=lambda _request: (spec, object()),
        recovery_blocker=lambda _workspace: None,
        require_write_claim=lambda *_args: pytest.fail("status is read-only"),
    )
    monkeypatch.setattr(runtime, "run_recipe", lambda *_args: {"state": "not_created"})
    result = runtime.Agent.execute(
        control, {"version": 3, "op": "recipe", "recipe": "opencode-status"}, 1
    )
    assert result["workspace"] == "local-bridge"
