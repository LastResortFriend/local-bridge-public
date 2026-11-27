import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

import scripts.lbfast_execution as execution
import scripts.lbfast_verify as verify_module
from scripts.lbfast_execution import OUTPUT_LIMIT, CommandResult, VerificationError, run_diagnostic
from scripts.lbfast_github import MAX_RESULT_BYTES, result_body
from scripts.lbfast_runtime import Agent
from tests.fast_remote_support import configure_remote


def run_python(tmp_path: Path, code: str, timeout: float = 5) -> CommandResult:
    return run_diagnostic([sys.executable, "-c", code], cwd=tmp_path, timeout=timeout)


def child_identity(tmp_path: Path) -> tuple[int, str]:
    # /proc can expose an outer PID namespace. Use the child's own proc identity,
    # not the namespace-local PID returned to its parent by Popen.
    stat = (tmp_path / "child.stat").read_text()
    return int(stat.split(" ", 1)[0]), stat.rsplit(") ", 1)[1].split()[19]


def stopped(identity: tuple[int, str]) -> bool:
    proc_pid, started = identity
    try:
        fields = Path(f"/proc/{proc_pid}/stat").read_text().rsplit(") ", 1)[1].split()
    except (FileNotFoundError, ProcessLookupError):
        return True
    # A reused PID is no longer the child we launched.
    return fields[19] != started or fields[0] == "Z"


def assert_stopped(identity: tuple[int, str]) -> None:
    deadline = time.monotonic() + 2
    while not stopped(identity) and time.monotonic() < deadline:
        time.sleep(0.01)
    if not stopped(identity):
        stat = Path(f"/proc/{identity[0]}/stat").read_text()
        pytest.fail(f"owned child still alive: expected identity={identity}, stat={stat[:512]}")


@pytest.fixture
def observed_child_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    original = execution._stop_group
    observations = []
    descriptors = []

    def observe(process):
        try:
            identity = child_identity(tmp_path)
            pid = int((tmp_path / "child.pid").read_text())
            # Hold the exact child for failure cleanup without risking PID reuse.
            descriptors.append(os.pidfd_open(pid))
            observations.append((identity, not stopped(identity)))
        finally:
            original(process)

    monkeypatch.setattr(execution, "_stop_group", observe)
    try:
        yield observations
    finally:
        for descriptor in descriptors:
            try:
                signal.pidfd_send_signal(descriptor, signal.SIGKILL)
            except ProcessLookupError:
                pass
            finally:
                os.close(descriptor)


def test_large_combined_output_keeps_bounded_unicode_tail(tmp_path: Path) -> None:
    result = run_python(
        tmp_path,
        "import os; os.write(1, b'a' * 3000000); os.write(2, ('界' * 300000).encode()); print('TAIL')",
    )
    assert result.returncode == 0
    assert result.timed_out is False
    assert result.output_truncated is True
    assert len(result.output.encode()) <= OUTPUT_LIMIT
    assert result.output.endswith("TAIL\n")
    assert "界" in result.output


def child_code() -> str:
    return (
        "import pathlib, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "pathlib.Path('child.stat').write_text(pathlib.Path('/proc/self/stat').read_text()); "
        "pathlib.Path('ready').write_text('yes'); time.sleep(60)"
    )


def parent_code(*, wait: bool) -> str:
    return (
        "import pathlib, subprocess, sys, time; "
        f"child = subprocess.Popen([sys.executable, '-c', {child_code()!r}]); "
        "pathlib.Path('child.pid').write_text(str(child.pid)); "
        "exec(\"while not pathlib.Path('ready').exists(): time.sleep(0.01)\"); "
        "print('child ready', flush=True); " + ("time.sleep(60)" if wait else "sys.exit(0)")
    )


@pytest.mark.parametrize("wait", [True, False])
def test_owned_child_is_stopped_on_timeout_and_normal_exit(
    tmp_path: Path, wait: bool, observed_child_cleanup
) -> None:
    started = time.monotonic()
    result = run_python(tmp_path, parent_code(wait=wait), timeout=1)
    assert result.timed_out is wait
    assert "child ready" in result.output
    assert time.monotonic() - started < 4
    identity = child_identity(tmp_path)
    assert observed_child_cleanup == [(identity, True)]
    assert_stopped(identity)


def test_cancel_stops_owned_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, observed_child_cleanup
) -> None:
    original = execution.selectors.DefaultSelector

    class InterruptingSelector(original):
        def select(self, timeout: float | None = None):
            if (tmp_path / "ready").exists():
                raise KeyboardInterrupt("cancel verification")
            return super().select(timeout)

    monkeypatch.setattr(execution.selectors, "DefaultSelector", InterruptingSelector)
    with pytest.raises(KeyboardInterrupt, match="cancel verification"):
        run_python(tmp_path, parent_code(wait=True))
    identity = child_identity(tmp_path)
    assert observed_child_cleanup == [(identity, True)]
    assert_stopped(identity)


def test_exited_parent_cannot_leave_pipe_drain_unbounded(tmp_path: Path) -> None:
    # An escaped child is outside the cooperative process-group boundary. Even then,
    # its inherited pipe must not hold the daemon's diagnostic drain open forever.
    code = (
        "import pathlib, subprocess, sys; "
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True); "
        "pathlib.Path('child.pid').write_text(str(child.pid))"
    )
    started = time.monotonic()
    try:
        result = run_python(tmp_path, code)
        assert result.returncode == 0
        assert time.monotonic() - started < 2
    finally:
        pid_file = tmp_path / "child.pid"
        if pid_file.exists():
            os.killpg(int(pid_file.read_text()), signal.SIGKILL)


@pytest.fixture
def agent(tmp_path: Path) -> Agent:
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    repo = tmp_path / "repo"
    subprocess.run(["git", "clone", str(remote), str(repo)], check=True, capture_output=True)
    for argv in (
        ["switch", "-c", "test"],
        ["config", "user.name", "Test"],
        ["config", "user.email", "test@example.invalid"],
    ):
        subprocess.run(["git", *argv], cwd=repo, check=True, capture_output=True)
    (repo / "tracked.txt").write_text("original\n")
    subprocess.run(["git", "add", "tracked.txt"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "base"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "push", "-u", "origin", "test"], cwd=repo, check=True, capture_output=True
    )
    configure_remote(repo, remote, "owner/repo", "test")
    result = Agent(repo, "owner/repo", "test", 5)
    result.test_python = Path(sys.executable)
    return result


@pytest.mark.parametrize("returncode", [0, 7])
def test_test_preserves_unexpected_changes_and_reports_post_state(
    agent: Agent, monkeypatch: pytest.MonkeyPatch, returncode: int
) -> None:
    def mutate(_argv, *, cwd, timeout):
        return run_diagnostic(
            [
                sys.executable,
                "-c",
                f"from pathlib import Path; Path('tracked.txt').write_text('changed'); raise SystemExit({returncode})",
            ],
            cwd=cwd,
            timeout=timeout,
        )

    monkeypatch.setattr(verify_module, "run_diagnostic", mutate)
    before = agent.head()
    with pytest.raises(VerificationError) as raised:
        agent.test({"verify": "tests"})
    payload = raised.value.payload
    assert payload["operation"] == "test"
    assert payload["workspace"] == "local-bridge"
    assert payload["head"] == before
    assert payload["repository_after"]["head"] == before
    assert payload["repository_after"]["clean"] is False
    assert (agent.repo / "tracked.txt").read_text() == "changed"
    if returncode:
        assert payload["verification"]["returncode"] == 7
        assert payload["verification"]["step"] == "pytest"


@pytest.mark.parametrize("change", ["head", "branch"])
def test_test_rejects_head_or_branch_movement(
    agent: Agent, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    def mutate(_argv, *, cwd, timeout):
        argv = (
            ["commit", "--allow-empty", "-m", "unexpected"]
            if change == "head"
            else ["switch", "-c", "other"]
        )
        return run_diagnostic(["git", *argv], cwd=cwd, timeout=timeout)

    monkeypatch.setattr(verify_module, "run_diagnostic", mutate)
    with pytest.raises(VerificationError, match="changed repository state") as raised:
        agent.test({"verify": "tests"})
    after = raised.value.payload["repository_after"]
    assert after["clean"] is True
    if change == "head":
        assert after["head"] != raised.value.payload["head"]
    else:
        assert after["branch"] == "other"


@pytest.mark.parametrize("failure_step", ["ruff-format", "ruff-check", "pytest"])
def test_each_verification_failure_retains_step_and_exit_status(
    agent: Agent, monkeypatch: pytest.MonkeyPatch, failure_step: str
) -> None:
    names = iter(["ruff-format", "ruff-check", "pytest"])

    def invoke(_argv, *, cwd, timeout):
        name = next(names)
        return run_python(cwd, "raise SystemExit(23)" if name == failure_step else "pass")

    monkeypatch.setattr(verify_module, "run_diagnostic", invoke)
    with pytest.raises(VerificationError) as raised:
        agent.test({"verify": "full"})
    payload = raised.value.payload
    assert payload["verification"]["step"] == failure_step
    assert payload["verification"]["returncode"] == 23
    assert payload["verification"]["output"] == ""
    assert payload["repository_after"]["clean"] is True
    assert failure_step in str(raised.value)


def test_verify_retains_timeout_diagnostics(agent: Agent, monkeypatch: pytest.MonkeyPatch) -> None:
    def invoke(_argv, *, cwd, timeout):
        return run_python(
            cwd, "import time; print('before timeout', flush=True); time.sleep(60)", 0.2
        )

    monkeypatch.setattr(verify_module, "run_diagnostic", invoke)
    with pytest.raises(VerificationError, match="timed out") as raised:
        agent.test({"verify": "tests"})
    verification = raised.value.payload["verification"]
    assert verification["timed_out"] is True
    assert "before timeout" in verification["output"]
    assert raised.value.payload["repository_after"]["clean"] is True


def test_verify_aggregate_budget_and_fixed_commands(
    agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    called = []

    def invoke(argv, *, cwd, timeout):
        called.append((argv, cwd, timeout))
        return CommandResult(0, False, "界" * (OUTPUT_LIMIT // 3), False)

    monkeypatch.setattr(verify_module, "run_diagnostic", invoke)
    result = agent.test({"verify": "full", "argv": ["sh"], "cwd": "/", "timeout": 99999})
    verification = result["verification"]
    assert len(verification["output"].encode()) <= OUTPUT_LIMIT
    assert verification["output_truncated"] is True
    assert len(verification["steps"]) == 3
    assert verification["verification_profile"] == "local-bridge"
    assert verification["scope"] == "scripts-and-tests"
    assert [argv[1:] for argv, _cwd, _timeout in called] == [
        ["-m", "ruff", "format", "--check", "scripts", "tests"],
        ["-m", "ruff", "check", "scripts", "tests"],
        ["-m", "pytest", "-q", "tests"],
    ]
    assert all(cwd == agent.repo for _argv, cwd, _timeout in called)
    assert all(0 < timeout <= limit for (*_rest, timeout), limit in zip(called, [120, 120, 900]))


def test_python_project_profile_uses_fixed_project_root_commands(
    agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    called = []

    def invoke(argv, *, cwd, timeout):
        called.append((argv, cwd, timeout))
        return CommandResult(0, False, "", False)

    monkeypatch.setattr(verify_module, "run_diagnostic", invoke)
    agent.verification_profile = "python-project"
    result = agent.test(
        {"verify": "full", "argv": ["sh"], "cwd": "/", "root": "sampleapp", "timeout": 99999}
    )
    verification = result["verification"]
    assert verification["verification_profile"] == "python-project"
    assert verification["scope"] == "project-root"
    assert [argv[1:] for argv, _cwd, _timeout in called] == [
        ["-m", "ruff", "format", "--check", "."],
        ["-m", "ruff", "check", "."],
        ["-m", "pytest", "-q", "tests"],
    ]
    assert all(cwd == agent.repo for _argv, cwd, _timeout in called)


def commit_project_files(agent: Agent, files: dict[str, str]) -> None:
    for relative, content in files.items():
        path = agent.repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    subprocess.run(["git", "add", "."], cwd=agent.repo, check=True)
    subprocess.run(
        ["git", "commit", "-m", "project fixture"],
        cwd=agent.repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "push"], cwd=agent.repo, check=True, capture_output=True)


@pytest.mark.parametrize("application_path", ["sampleapp/broken.py", "src/package/broken.py"])
def test_python_project_profile_catches_application_undefined_name(
    agent: Agent, application_path: str
) -> None:
    commit_project_files(
        agent,
        {application_path: "def broken() -> object:\n    return missing_name\n"},
    )
    agent.verification_profile = "python-project"
    with pytest.raises(VerificationError) as raised:
        agent.test({"verify": "full"})
    verification = raised.value.payload["verification"]
    assert verification["verification_profile"] == "python-project"
    assert verification["scope"] == "project-root"
    assert verification["step"] == "ruff-check"
    assert "F821" in verification["output"]
    assert raised.value.payload["repository_after"]["clean"] is True


def test_python_project_profile_accepts_valid_project_without_scripts(agent: Agent) -> None:
    commit_project_files(
        agent,
        {
            "package/app.py": ("def add(left: int, right: int) -> int:\n    return left + right\n"),
            "tests/test_smoke.py": (
                "from package.app import add\n\n\n"
                "def test_add() -> None:\n"
                "    assert add(2, 3) == 5\n"
            ),
        },
    )
    agent.verification_profile = "python-project"
    verification = agent.test({"verify": "full"})["verification"]
    assert verification["ok"] is True
    assert verification["verification_profile"] == "python-project"
    assert verification["scope"] == "project-root"


def test_oversized_result_preserves_verification_profile_and_scope() -> None:
    body = result_body(
        {
            "ok": False,
            "issue": 951,
            "verification": {
                "mode": "full",
                "ok": False,
                "verification_profile": "python-project",
                "scope": "project-root",
                "output": "x" * (MAX_RESULT_BYTES * 2),
            },
        }
    )
    reported = json.loads(body.split("```json\n", 1)[1].split("\n```", 1)[0])
    assert len(body.encode()) <= MAX_RESULT_BYTES
    assert reported["result_truncated"] is True
    assert reported["verification"]["verification_profile"] == "python-project"
    assert reported["verification"]["scope"] == "project-root"


@pytest.mark.parametrize("returncode", [0, 7])
def test_large_verification_evidence_survives_issue_transport(
    agent: Agent, monkeypatch: pytest.MonkeyPatch, returncode: int
) -> None:
    # An early failure detail used to disappear from the old 16 KiB tail even
    # though its complete output can fit in one bounded result comment.
    evidence = "EARLY ASSERTION DETAIL\n" + "x" * (40 * 1024) + "\nFINAL SUMMARY\n"

    def invoke(_argv, *, cwd, timeout):
        return run_python(
            cwd,
            f"import sys; sys.stdout.write({evidence!r}); raise SystemExit({returncode})",
        )

    monkeypatch.setattr(verify_module, "run_diagnostic", invoke)
    if returncode:
        with pytest.raises(VerificationError) as raised:
            agent.test({"verify": "tests"})
        result = {"ok": False, "error": str(raised.value), **raised.value.payload}
    else:
        result = {"ok": True, **agent.test({"verify": "tests"})}
    body = result_body({"issue": 950, **result})
    reported = json.loads(body.split("```json\n", 1)[1].split("\n```", 1)[0])
    assert len(body.encode()) <= MAX_RESULT_BYTES
    assert reported["ok"] is (returncode == 0)
    assert reported["verification"]["output"] == evidence
    assert reported["verification"]["output_truncated"] is False
    assert "result_truncated" not in reported
    assert reported["repository_after"]["clean"] is True


def test_total_deadline_stops_later_steps(agent: Agent, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(verify_module, "FULL_VERIFY_TIMEOUT", 0.05)
    called = []

    def invoke(argv, *, cwd, timeout):
        called.append(argv)
        time.sleep(0.08)
        return CommandResult(0, False, "first step", False)

    monkeypatch.setattr(verify_module, "run_diagnostic", invoke)
    with pytest.raises(VerificationError) as raised:
        agent.test({"verify": "full"})
    assert len(called) == 1
    assert raised.value.payload["verification"]["step"] == "ruff-check"
    assert raised.value.payload["verification"]["timed_out"] is True


def test_verify_rejects_symlink_target_escape(agent: Agent, tmp_path: Path) -> None:
    (agent.repo / "tests").symlink_to(tmp_path, target_is_directory=True)
    subprocess.run(["git", "add", "tests"], cwd=agent.repo, check=True)
    subprocess.run(
        ["git", "commit", "-m", "symlink"], cwd=agent.repo, check=True, capture_output=True
    )
    subprocess.run(["git", "push"], cwd=agent.repo, check=True, capture_output=True)
    with pytest.raises(VerificationError, match="escapes repository"):
        agent.test({"verify": "tests"})


def test_cancel_still_checks_repository_state(
    agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    observed = []
    inspect = agent.verification_state

    def record():
        result = inspect()
        observed.append(result)
        return result

    def cancel(_request):
        (agent.repo / "tracked.txt").write_text("interrupted")
        raise KeyboardInterrupt

    monkeypatch.setattr(agent, "verify", cancel)
    monkeypatch.setattr(agent, "verification_state", record)
    with pytest.raises(KeyboardInterrupt):
        agent.test({"verify": "tests"})
    assert observed[0]["clean"] is False
    assert (agent.repo / "tracked.txt").read_text() == "interrupted"
