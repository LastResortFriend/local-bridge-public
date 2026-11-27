"""Native help detection reads the upstream stderr channel, never broad logs."""

from types import SimpleNamespace

import pytest

from scripts import lbfast_opencode_deepseek as ds
from scripts.lbfast_base import AgentError


@pytest.mark.parametrize("stdout,stderr", [("", "--provider provider id"), ("--provider", "")])
def test_fixed_native_login_help_accepts_either_output_channel(monkeypatch, stdout, stderr):
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout=stdout, stderr=stderr)

    monkeypatch.setattr(ds, "run", run)
    code, text = ds.command("opencode", "auth", "login", "--help")
    assert code == 0 and "--provider" in text
    assert calls[0][-4:] == ["opencode", "auth", "login", "--help"]


def test_other_commands_do_not_return_stderr(monkeypatch):
    monkeypatch.setattr(
        ds,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=0, stdout="metadata", stderr="private diagnostic"
        ),
    )
    assert ds.command("opencode", "models", "deepseek") == (0, "metadata")


def test_help_output_remains_bounded(monkeypatch):
    monkeypatch.setattr(
        ds,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(returncode=0, stdout="", stderr="x" * 65537),
    )
    with pytest.raises(AgentError, match="bound"):
        ds.command("opencode", "auth", "login", "--help")
