"""Tiny real subprocesses exercise watchdogs; no Docker, models or host projects."""

import copy
import json
import os
import sys

import pytest

from scripts import opencode_job_runner as runner


def spec():
    return {
        "version": 1,
        "id": "pilot",
        "prompt": "Fix the regression and run tests.",
        "edit_paths": ["scripts/example.py", "tests/test_example.py"],
        "tests": ["tests/test_example.py"],
        "session": None,
        "steps": 24,
        "wall_seconds": 1800,
        "stall_seconds": 300,
    }


def test_native_configuration_avoids_approval_and_subagent_loops():
    config = runner.configuration(runner.validate(spec()))
    agent = config["agent"][runner.AGENT]
    assert agent["steps"] == 24 and agent["model"] == runner.MODEL
    assert agent["permission"]["bash"] == "allow"
    assert agent["permission"]["edit"]["/workspace/scripts/example.py"] == "allow"
    assert agent["permission"]["edit"]["*"] == "deny"
    for key in ("doom_loop", "task", "question", "external_directory"):
        assert agent["permission"][key] == "deny"
    assert config["provider"]["deepseek"]["options"]["timeout"] == 180000
    assert "budget" not in json.dumps(config).lower()


@pytest.mark.parametrize(
    "key,value",
    [
        ("id", "../other"),
        ("id", ""),
        ("session", "ses_x;whoami"),
        ("version", True),
        ("steps", 0),
        ("steps", 49),
        ("steps", True),
        ("wall_seconds", 999999),
        ("stall_seconds", 0),
        ("prompt", ""),
        ("edit_paths", ["../private.py"]),
        ("edit_paths", [".git/config.py"]),
        ("tests", ["scripts/admin.py"]),
        ("edit_paths", [{}]),
        ("edit_paths", ["/etc/passwd.py"]),
    ],
)
def test_bad_specifications_refuse(key, value):
    item = spec()
    item[key] = value
    with pytest.raises(ValueError):
        runner.validate(item)


def test_extra_fields_cannot_supply_commands():
    item = spec()
    item["command"] = "whoami"
    with pytest.raises(ValueError):
        runner.validate(item)


def execute(tmp_path, script, **limits):
    request = spec()
    request.update(limits)
    records = []
    code = "import sys,json,time; sys.stdin.read(); " + script
    result = runner.supervise(
        [sys.executable, "-c", code],
        request,
        dict(os.environ),
        tmp_path,
        tmp_path / "stop",
        lambda state: records.append(copy.deepcopy(state)),
        str,
    )
    return result, records


def test_completed_output_excludes_private_reasoning(tmp_path):
    result, records = execute(
        tmp_path,
        "print(json.dumps({'type':'reasoning','part':{'text':'PRIVATE-REASONING'}})); "
        "print(json.dumps({'type':'text','sessionID':'ses_test123','part':{'text':'Done'}}))",
    )
    assert result["state"] == "finished" and result["session"] == "ses_test123"
    assert result["last_text"] == "Done"
    assert "PRIVATE-REASONING" not in json.dumps(records)


def test_silent_thinking_stops_without_gpt(tmp_path):
    result, _ = execute(tmp_path, "time.sleep(30)", stall_seconds=0.2, wall_seconds=2)
    assert result["state"] == "stalled" and result["returncode"] != 0
    assert result["elapsed_seconds"] < 3


def test_wall_deadline_is_independent_of_progress(tmp_path):
    result, _ = execute(tmp_path, "time.sleep(30)", stall_seconds=2, wall_seconds=0.2)
    assert result["state"] == "time_limit" and result["returncode"] != 0


def test_operator_stop_terminates_owned_process(tmp_path):
    (tmp_path / "stop").write_text("stop")
    result, _ = execute(tmp_path, "time.sleep(30)")
    assert result["state"] == "stopped"


def test_repeated_identical_tools_stop(tmp_path):
    event = {
        "type": "tool_use",
        "part": {
            "tool": "bash",
            "state": {
                "input": {"command": "echo repeat"},
                "status": "completed",
                "output": "repeat",
            },
        },
    }
    script = (
        f"event={event!r}; [print(json.dumps(event),flush=True) for _ in range(3)]; time.sleep(30)"
    )
    result, _ = execute(tmp_path, script)
    assert result["state"] == "repeated_tool" and result["tools_seen"] == 3


def test_watchdog_also_enforces_step_limit(tmp_path):
    result, _ = execute(
        tmp_path,
        "[print(json.dumps({'type':'step_start','part':{}}),flush=True) for _ in range(3)]; time.sleep(30)",
        steps=2,
    )
    assert result["state"] == "step_limit"


def test_provider_error_stops_without_retry_or_raw_diagnostic(tmp_path):
    result, _ = execute(
        tmp_path,
        "print(json.dumps({'type':'error','error':{'message':'secret-not-copied'}}),flush=True); time.sleep(30)",
    )
    assert result["state"] == "failed" and result["provider_error"]
    assert "secret-not-copied" not in json.dumps(result)


def test_excessive_provider_output_is_stopped(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "MAX_CAPTURE", 1000)
    result, _ = execute(tmp_path, "sys.stderr.write('x'*5000); sys.stderr.flush(); time.sleep(30)")
    assert result["state"] == "output_limit"


def test_durable_state_is_private(tmp_path):
    path = tmp_path / "status.json"
    runner.atomic(path, {"state": "running"})
    runner.atomic(path, {"state": "finished"})
    assert json.loads(path.read_text())["state"] == "finished"
    assert path.stat().st_mode & 0o777 == 0o600


def test_verification_returns_actual_exit_and_timeout(tmp_path):
    result = runner.captured(
        [sys.executable, "-c", "print('actual check'); raise SystemExit(3)"],
        tmp_path,
        dict(os.environ),
        2,
    )
    assert result["returncode"] == 3 and not result["timed_out"]
    assert "actual check" in result["output"]
    timeout = runner.captured(
        [sys.executable, "-c", "import time; time.sleep(30)"], tmp_path, dict(os.environ), 0.1
    )
    assert timeout["timed_out"] and timeout["returncode"] != 0


def test_credentials_scrubbed_before_public_record(tmp_path, monkeypatch):
    from pathlib import Path

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    auth = tmp_path / ".local/share/opencode"
    auth.mkdir(parents=True)
    (auth / "auth.json").write_text(
        json.dumps({"deepseek": {"type": "api", "key": "test-private-api-key"}})
    )
    monkeypatch.setenv("OPENCODE_SERVER_PASSWORD", "test-private-server-password")
    clean = runner.redactor()
    assert (
        clean("test-private-api-key and test-private-server-password")
        == "[REDACTED] and [REDACTED]"
    )
