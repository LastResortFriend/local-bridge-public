import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from scripts import lbfast_base as base


def identity(tmp_path: Path) -> tuple[int, str]:
    stat = (tmp_path / "child.stat").read_text()
    return int(stat.split(" ", 1)[0]), stat.rsplit(") ", 1)[1].split()[19]


def alive(child: tuple[int, str]) -> bool:
    try:
        fields = Path(f"/proc/{child[0]}/stat").read_text().rsplit(") ", 1)[1].split()
    except (FileNotFoundError, ProcessLookupError):
        return False
    return fields[19] == child[1] and fields[0] != "Z"


def assert_stopped(child: tuple[int, str]) -> None:
    # killpg queues termination for descendants; waiting for the direct leader
    # does not wait for those independently scheduled processes to exit.
    deadline = time.monotonic() + 2
    while alive(child) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not alive(child), f"owned descendant still alive after cleanup: {child}"


@pytest.fixture
def observe_cleanup(tmp_path, monkeypatch):
    original = base._stop_command_group
    observations = []
    descriptors = []

    def observe(process):
        try:
            child = identity(tmp_path)
            descriptors.append(os.pidfd_open(int((tmp_path / "child.pid").read_text())))
            observations.append((child, alive(child)))
        finally:
            original(process)

    monkeypatch.setattr(base, "_stop_command_group", observe)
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


def parent_code(*, wait: bool, escape: bool = False, close_pipes: bool = False) -> str:
    child = (
        "import pathlib, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "pathlib.Path('child.stat').write_text(pathlib.Path('/proc/self/stat').read_text()); "
        "pathlib.Path('ready').write_text('yes'); time.sleep(60)"
    )
    pipes = ", stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL" if close_pipes else ""
    return (
        "import pathlib, subprocess, sys, time; "
        f"child = subprocess.Popen([sys.executable, '-c', {child!r}], "
        f"start_new_session={escape!r}{pipes}); "
        "pathlib.Path('child.pid').write_text(str(child.pid)); "
        "exec(\"while not pathlib.Path('ready').exists(): time.sleep(0.01)\"); "
        "print('child ready', flush=True); " + ("time.sleep(60)" if wait else "sys.exit(0)")
    )


@pytest.mark.parametrize("wait,close_pipes", [(True, False), (False, False), (False, True)])
def test_command_cleans_owned_descendants(tmp_path, wait, close_pipes, observe_cleanup):
    started = time.monotonic()
    argv = [sys.executable, "-c", parent_code(wait=wait, close_pipes=close_pipes)]
    if wait:
        with pytest.raises(base.CommandError) as raised:
            base.run(argv, cwd=tmp_path, timeout=1)
        assert raised.value.payload["command"]["timed_out"] is True
        assert "child ready" in str(raised.value)
    else:
        result = base.run(argv, cwd=tmp_path, timeout=10)
        assert result.returncode == 0
        assert result.stdout == "child ready\n"
    assert time.monotonic() - started < 4
    child = identity(tmp_path)
    assert observe_cleanup == [(child, True)]
    assert_stopped(child)


def test_escaped_descendant_cannot_hold_capture_open(tmp_path, observe_cleanup):
    started = time.monotonic()
    with pytest.raises(base.CommandError, match="output remained open") as raised:
        base.run(
            [sys.executable, "-c", parent_code(wait=False, escape=True)],
            cwd=tmp_path,
            timeout=10,
        )
    assert time.monotonic() - started < 3
    assert raised.value.payload["command"]["output_incomplete"] is True
    child = identity(tmp_path)
    assert observe_cleanup == [(child, True)]
    # Cleanup must not reach outside the owned group. The fixture's exact pidfd
    # cleans this deliberately escaped process after the assertion.
    assert alive(child)


def test_cancellation_cleans_owned_descendants(tmp_path, monkeypatch, observe_cleanup):
    original = base.selectors.DefaultSelector

    class InterruptingSelector(original):
        def select(self, timeout=None):
            if (tmp_path / "ready").exists():
                raise KeyboardInterrupt("cancel command")
            return super().select(timeout)

    monkeypatch.setattr(base.selectors, "DefaultSelector", InterruptingSelector)
    with pytest.raises(KeyboardInterrupt, match="cancel command"):
        base.run([sys.executable, "-c", parent_code(wait=True)], cwd=tmp_path, timeout=5)
    child = identity(tmp_path)
    assert observe_cleanup == [(child, True)]
    assert_stopped(child)


def test_complete_streams_and_nonblocking_input_roundtrip(tmp_path):
    data = "\u754c\U0001f989\n" * 100000
    argv = [
        sys.executable,
        "-c",
        (
            "import sys; sys.stderr.write('before input\\n' * 10000); "
            "data=sys.stdin.read(); sys.stdout.write(data); sys.stderr.write('done\\n')"
        ),
    ]
    result = base.run(argv, cwd=tmp_path, input_text=data, timeout=10)
    assert isinstance(result, subprocess.CompletedProcess)
    assert result.args == argv
    assert result.returncode == 0
    assert result.stdout == data
    assert result.stderr == "before input\n" * 10000 + "done\n"


def test_text_mode_newlines_and_unchecked_failure(tmp_path):
    result = base.run(
        [sys.executable, "-c", "import os; os.write(1, b'a\\r\\nb\\rc\\n'); raise SystemExit(4)"],
        cwd=tmp_path,
        check=False,
    )
    assert result.stdout == "a\nb\nc\n"
    assert result.returncode == 4


@pytest.mark.parametrize("check", [True, False])
def test_capture_limit_is_explicit_failure_not_partial_success(tmp_path, monkeypatch, check):
    monkeypatch.setattr(base, "COMMAND_OUTPUT_LIMIT", 32768)
    started = time.monotonic()
    with pytest.raises(base.CommandError, match="output exceeded capture limit") as raised:
        base.run(
            [sys.executable, "-c", "import os; exec('while True: os.write(1, b\"x\" * 8192)')"],
            cwd=tmp_path,
            timeout=10,
            check=check,
        )
    assert time.monotonic() - started < 3
    assert raised.value.payload["command"]["output_limit_exceeded"] is True


def test_blocked_stdin_is_inside_total_deadline(tmp_path):
    started = time.monotonic()
    with pytest.raises(base.CommandError) as raised:
        base.run(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            cwd=tmp_path,
            input_text="x" * 1000000,
            timeout=0.2,
        )
    assert time.monotonic() - started < 2
    assert raised.value.payload["command"]["timed_out"] is True


def test_leader_is_not_reaped_before_group_signals(tmp_path, monkeypatch):
    original = base.os.killpg
    observations = []

    def signal_group(pid, sig):
        # waitid(WNOWAIT) still observes this exact child before both signals;
        # a prematurely reaped leader would raise ChildProcessError here.
        observations.append(os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT))
        return original(pid, sig)

    monkeypatch.setattr(base.os, "killpg", signal_group)
    result = base.run([sys.executable, "-c", "pass"], cwd=tmp_path)
    assert result.returncode == 0
    assert len(observations) == 2
    assert all(item is not None for item in observations)
