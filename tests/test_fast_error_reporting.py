import json
import subprocess

import pytest

from scripts import lbfast_base
from scripts.lbfast_base import CommandError, redact_diagnostic, run
from scripts.lbfast_github import MAX_RESULT_BYTES, is_final_result, result_body


def payload(body):
    assert len(body.encode("utf-8")) <= MAX_RESULT_BYTES
    return json.loads(body.split("```json\n", 1)[1].split("\n```", 1)[0])


@pytest.mark.parametrize("noise", ["界" * 12000, "\x00" * 12000, "\ud800" * 12000])
def test_large_failure_retains_assertion_and_repository_evidence(noise):
    result = {
        "ok": False,
        "issue": 701,
        "operation": "test",
        "head": "a" * 40,
        "error": "verification step pytest failed (1)",
        "verification": {
            "mode": "full",
            "ok": False,
            "step": "pytest",
            "returncode": 1,
            "timed_out": False,
            "output": noise + "\nAssertionError: owned child still alive",
            "output_truncated": True,
            "steps": [
                {"step": "ruff-format", "returncode": 0, "timed_out": False},
                {"step": "ruff-check", "returncode": 0, "timed_out": False},
                {"step": "pytest", "returncode": 1, "timed_out": False},
            ],
            "counts": {"passed": 246, "failed": 1, "errors": 0, "skipped": 0, "collected": 247},
        },
        "repository_after": {
            "branch": "changed",
            "head": "b" * 40,
            "clean": False,
            "errors": ["dirty"],
        },
    }
    actual = payload(result_body(result))
    assert actual["result_truncated"] is True
    assert actual["error"] == result["error"]
    assert actual["diagnostic_tail"].endswith("AssertionError: owned child still alive")
    assert actual["repository_after"] == result["repository_after"]
    for key in ("steps", "counts", "output_truncated", "timed_out", "returncode"):
        assert actual["verification"][key] == result["verification"][key]


def test_large_recovery_failure_retains_both_causes_and_nonterminal_state():
    result = {
        "ok": False,
        "issue": 702,
        "operation": "write",
        "head": "a" * 40,
        "error": "verification failed",
        "cleanup_error": "fetch unavailable; state preserved",
        "stage": "rollback",
        "recovery_pending": True,
        "command": {
            "executable": "git",
            "returncode": None,
            "timed_out": True,
            "launch_error": False,
        },
        "verification": {"ok": False, "output": "🦉" * 12000 + "\noriginal verification evidence"},
    }
    body = result_body(result)
    actual = payload(body)
    assert not is_final_result(body)
    for key in ("error", "cleanup_error", "stage", "command", "recovery_pending"):
        assert actual[key] == result[key]
    assert actual["diagnostic_tail"].endswith("original verification evidence")


def test_compact_metadata_and_extreme_errors_stay_bounded():
    noise = "\x00" * 20000
    result = {
        "ok": False,
        "issue": 703,
        **dict.fromkeys(
            ("error", "cleanup_error", "coordination_error", "operation", "workspace", "branch"),
            noise,
        ),
        "verification": {
            "ok": False,
            "output": noise + "evidence",
            "steps": [{"step": noise, "launch_error": noise}] * 100,
            "counts": {"passed": 1, "failed": 0, "collected": 1},
        },
        "repository_after": {
            "branch": noise,
            "head": "a" * 40,
            "clean": False,
            "errors": [noise] * 100,
        },
    }
    actual = payload(result_body(result))
    assert actual["ok"] is False
    assert actual["repository_after"]["clean"] is False
    assert actual["diagnostic_tail"].endswith("evidence")
    assert len(actual["verification"]["steps"]) == 3
    assert len(actual["repository_after"]["errors"]) == 3


def test_recovered_success_retains_redacted_transport_warning():
    result = {
        "ok": True,
        "issue": 705,
        "operation": "write",
        "parent": "a" * 40,
        "head": "b" * 40,
        "recovered": True,
        "recovery_warning": "password=example-password; lost push reply",
        "verification": {"ok": True, "output": "🦉" * 12000 + "passed"},
    }
    body = result_body(result)
    actual = payload(body)
    assert is_final_result(body)
    assert actual["ok"] is True
    assert actual["head"] == result["head"]
    assert actual["recovered"] is True
    assert "example-password" not in body
    assert actual["recovery_warning"].endswith("lost push reply")


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("https://username:example-password@github.com/owner/repo", "example-password"),
        ("failed: ghp_" + "X" * 40, "ghp_" + "X" * 40),
        ("failed: github_pat_" + "X" * 40, "github_pat_" + "X" * 40),
        ("failed: sk-proj-" + "X" * 40, "sk-proj-" + "X" * 40),
        ("Authorization: Bearer bearer-credential", "bearer-credential"),
        ('"Authorization": "Basic basic-credential"', "basic-credential"),
        ("password=example-password", "example-password"),
        ('"api_key": "example-key"', "example-key"),
        ("--token flag-credential", "flag-credential"),
        ("-----BEGIN PRIVATE KEY-----\nkey-material\n-----END PRIVATE KEY-----", "key-material"),
    ],
)
def test_known_credentials_are_redacted(text, secret):
    safe = redact_diagnostic(text)
    assert secret not in safe
    assert "[REDACTED" in safe


def test_redaction_preserves_diagnostic_context_and_does_not_change_original_result():
    text = "authentication failed: invalid token format; checkout is dirty"
    assert redact_diagnostic(text) == text
    result = {
        "ok": False,
        "issue": 704,
        "error": "password=example-password; authentication failed",
        "verification": {"output": "Authorization: Bearer bearer-credential"},
        "repository_after": {"errors": ["https://user:password@github.com/owner/repo"]},
    }
    original = json.dumps(result)
    body = result_body(result)
    assert "example-password" not in body
    assert "bearer-credential" not in body
    assert "user:password" not in body
    assert json.dumps(result) == original


def test_command_failure_reports_status_without_full_arguments_or_input(monkeypatch):
    argv = ["git", "commit", "-m", "private user message"]
    calls = []

    def fail(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(
            command, 128, "ordinary output", "password=example-password; denied"
        )

    monkeypatch.setattr(lbfast_base, "_capture_command", fail)
    with pytest.raises(CommandError) as raised:
        run(argv, input_text="private request document")
    assert "private user message" not in str(raised.value)
    assert "private request document" not in str(raised.value)
    assert "example-password" not in str(raised.value)
    assert "denied" in str(raised.value)
    assert raised.value.payload == {
        "command": {
            "executable": "git",
            "returncode": 128,
            "timed_out": False,
            "launch_error": False,
        }
    }
    assert calls[0][0] == argv
    assert calls[0][1]["input"] == "private request document"


def test_timeout_drops_exception_arguments_and_retains_partial_diagnostics(monkeypatch):
    def timeout(argv, **_kwargs):
        raise subprocess.TimeoutExpired(
            argv, 30, output=b"before timeout", stderr=b"token=example-token"
        )

    monkeypatch.setattr(lbfast_base, "_capture_command", timeout)
    with pytest.raises(CommandError) as raised:
        run(["gh", "private-argument"], timeout=30)
    assert "private-argument" not in str(raised.value)
    assert "example-token" not in str(raised.value)
    assert "before timeout" in str(raised.value)
    assert raised.value.payload["command"]["timed_out"] is True
    assert raised.value.payload["command"]["returncode"] is None


def test_launch_failure_drops_sensitive_path_and_reports_os_error(monkeypatch):
    def missing(_argv, **_kwargs):
        raise FileNotFoundError(2, "No such file or directory", "/private/path/git")

    monkeypatch.setattr(lbfast_base, "_capture_command", missing)
    with pytest.raises(CommandError) as raised:
        run(["/private/path/git", "private-argument"])
    assert "/private/path" not in str(raised.value)
    assert "private-argument" not in str(raised.value)
    assert "OS error 2" in str(raised.value)
    assert raised.value.payload["command"]["launch_error"] is True


def test_checked_false_retains_raw_command_output_for_callers(monkeypatch):
    expected = subprocess.CompletedProcess(["gh"], 1, "token=raw-caller-data", "error")
    monkeypatch.setattr(lbfast_base, "_capture_command", lambda *_args, **_kwargs: expected)
    assert run(["gh"], check=False) is expected


def test_command_diagnostics_redact_before_clipping_long_tokens(monkeypatch):
    raw = "ghp_" + "X" * 20000
    monkeypatch.setattr(
        lbfast_base,
        "_capture_command",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(["gh"], 1, "", raw + " denied"),
    )
    with pytest.raises(CommandError) as raised:
        run(["gh"])
    assert "X" * 20 not in str(raised.value)
    assert "[REDACTED] denied" in str(raised.value)


def test_truncation_preserves_tested_head_and_existing_verification_tail():
    result = {
        "ok": False,
        "issue": 706,
        "error": "verification failed",
        "head": "b" * 40,
        "verification": {
            "ok": False,
            "tested_head": "a" * 40,
            "diagnostic_tail": "🦉" * 12000 + "preserved assertion evidence",
        },
    }
    actual = payload(result_body(result))
    assert actual["head"] == "b" * 40
    assert actual["verification"]["tested_head"] == "a" * 40
    assert actual["diagnostic_tail"].endswith("preserved assertion evidence")
    assert actual["error"] == "verification failed"


@pytest.fixture
def observer(tmp_path, monkeypatch):
    from scripts import lbfast_observation

    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(
        lbfast_observation,
        "git",
        lambda *_args, **_kwargs: subprocess.CompletedProcess([], 0, "a" * 40, ""),
    )
    return lbfast_observation.Observation(tmp_path)


def test_observation_errors_redact_before_tail_clipping(observer):
    from scripts.lbfast_observation import read_observation

    observer.begin_issue(707)
    observer.error("publication", RuntimeError("password=" + "X" * 2000 + "; denied"))
    actual = read_observation(observer.path.parent.parent)
    assert actual["last_error"]["message"] == "password=[REDACTED]; denied"
    assert actual["last_error"]["issue"] == 707


def test_observation_result_diagnostics_redact_without_changing_identity(observer):
    from scripts.lbfast_observation import read_observation

    observer.result(
        708,
        {
            "ok": True,
            "head": "b" * 40,
            "coordination_error": "https://user:example-password@github.com/owner/repo failed",
            "error": "Authorization: Bearer example-bearer",
        },
        "published",
    )
    actual = read_observation(observer.path.parent.parent)
    raw = json.dumps(actual)
    assert "example-password" not in raw
    assert "example-bearer" not in raw
    assert actual["last_result"]["head"] == "b" * 40
    assert actual["last_result"]["ok"] is True
    assert actual["last_result"]["publication"] == "published"


def test_observation_warning_redacts_credentials(capsys):
    from scripts.lbfast_observation import observation_warning

    observation_warning(RuntimeError("password=" + "X" * 2000 + "; unavailable"))
    actual = json.loads(capsys.readouterr().err)
    assert actual["error"] == "password=[REDACTED]; unavailable"


@pytest.mark.parametrize(
    "text",
    [
        "https://user:example-credential@github.com/owner/repo failed",
        "password=example-credential; denied",
        "Authorization: Bearer example-credential",
    ],
)
def test_dashboard_projection_redacts_common_credentials(text):
    from scripts.lbfast_dashboard_github import safe_text

    actual = safe_text(text, 80)
    assert "example-credential" not in actual
    assert "[REDACTED]" in actual
    assert len(json.dumps(actual, ensure_ascii=True).encode()) - 2 <= 80


def test_verification_projection_redacts_long_credential_before_tail_boundary():
    from scripts.lbfast_dashboard_github import verification_view

    result = verification_view({"ok": False, "output": "password=" + "X" * 4000 + "; denied"})
    assert result["diagnostic_tail"] == "password=[REDACTED]; denied"


def test_verification_projection_uses_existing_unicode_tail_and_keeps_final_evidence():
    from scripts.lbfast_dashboard_github import verification_view

    result = verification_view(
        {"ok": False, "diagnostic_tail": "🦉" * 4000 + "\nAssertionError: preserved evidence"}
    )
    assert result["diagnostic_tail"].endswith("AssertionError: preserved evidence")
    assert len(json.dumps(result["diagnostic_tail"], ensure_ascii=True).encode()) - 2 <= 2000
