"""Operator bootstrap tests: no real daemon, GPU, cache download, or service mutation."""

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import bootstrap_ollama as module
from scripts.lbfast_base import AgentError


def absent():
    return {
        "LoadState": "not-found",
        "ActiveState": "inactive",
        "UnitFileState": "",
        "FragmentPath": "",
        "DropInPaths": "",
    }


@pytest.fixture
def host(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    binary = tmp_path / "bin/ollama"
    binary.parent.mkdir()
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o700)
    monkeypatch.delenv("OLLAMA_MODELS", raising=False)
    monkeypatch.setattr(module, "SYSTEM_MODELS", tmp_path / "system-models")
    monkeypatch.setattr(
        module,
        "SYSTEM_BINARIES",
        (tmp_path / "system-bin/ollama", tmp_path / "alternate-bin/ollama"),
    )
    monkeypatch.setenv("PATH", str(binary.parent))
    bootstrap = module.Bootstrap(home)
    item = SimpleNamespace(
        home=home,
        binary=binary,
        bootstrap=bootstrap,
        calls=[],
        states={},
        observed={"ok": False, "error_kind": "connection_refused"},
        lingering=False,
        fail_reload=False,
        occupied=False,
    )

    def state(name, *, system=False):
        return dict(item.states.get((name, system), absent()))

    def command(*args, check=True, timeout=20):
        item.calls.append(args)
        if args[:3] == ("systemctl", "--user", "daemon-reload"):
            if item.fail_reload:
                raise AgentError("injected daemon-reload failure")
            item.states[(module.UNIT, False)] = {
                **state(module.UNIT),
                "LoadState": "loaded",
                "FragmentPath": str(bootstrap.unit_path),
            }
        elif args[:2] == ("systemctl", "--user"):
            current = state(module.UNIT)
            if args[2] == "enable":
                current["UnitFileState"] = "enabled"
            elif args[2] == "start":
                current["ActiveState"] = "active"
                item.observed = {"ok": True, "version": "test", "models": []}
            elif args[2] == "stop":
                current["ActiveState"] = "inactive"
                item.observed = {"ok": False, "error_kind": "connection_refused"}
            item.states[(module.UNIT, False)] = current
        stdout = ""
        if args[:2] == ("loginctl", "show-user"):
            stdout = "yes\n" if item.lingering else "no\n"
        if args[0] == "journalctl":
            stdout = "Local Ollama started.\n"
        return subprocess.CompletedProcess(args, 0, stdout, "")

    monkeypatch.setattr(module, "command", command)
    monkeypatch.setattr(module, "unit_state", state)
    monkeypatch.setattr(module, "inventory", lambda: dict(item.observed))
    monkeypatch.setattr(module, "occupied_port", lambda: item.occupied)
    return item


def managed_config(host):
    return {
        "binary": str(host.binary),
        "models_dir": str(host.home / ".ollama/models"),
        "home": str(host.bootstrap.service_home),
    }


def write_owned(host):
    host.bootstrap.unit_dir.mkdir(parents=True)
    host.bootstrap.unit_path.write_text(module.render_unit(managed_config(host)))


def test_healthy_existing_api_is_reused_without_creating_or_controlling_service(host):
    host.observed = {"ok": True, "models": [{"name": "existing"}]}
    result = host.bootstrap.setup(
        models_dir="/nonexistent/deliberately-unused", ollama_bin="/missing", linger=True
    )
    assert result["mode"] == "external" and result["api_ready"]
    assert not host.calls
    assert not host.bootstrap.state.exists()
    assert not host.bootstrap.unit_path.exists()
    assert not (host.home / ".ollama").exists()


def test_initial_setup_reuses_cache_and_provisions_only_fixed_user_service(host):
    cache = host.home / ".ollama/models"
    cache.mkdir(parents=True)
    sentinel = cache / "existing-model"
    sentinel.write_bytes(b"weights are never copied or downloaded")
    result = host.bootstrap.setup()
    assert result["mode"] == "managed" and result["api_ready"]
    assert result["configuration"] == managed_config(host)
    assert host.bootstrap.owned() == managed_config(host)
    assert sentinel.read_bytes() == b"weights are never copied or downloaded"
    assert host.calls[:3] == [
        ("systemctl", "--user", "daemon-reload"),
        ("systemctl", "--user", "enable", module.UNIT),
        ("systemctl", "--user", "start", module.UNIT),
    ]
    unit = host.bootstrap.unit_path.read_text()
    for field in (
        '"/usr/bin/env" "-i"',
        '"OLLAMA_HOST=127.0.0.1:11434"',
        '"OLLAMA_NO_CLOUD=1"',
        '"OLLAMA_NUM_PARALLEL=1"',
        '"OLLAMA_MAX_LOADED_MODELS=1"',
        '"OLLAMA_MAX_QUEUE=8"',
        "KillMode=control-group",
        "UMask=0077",
    ):
        assert field in unit
    assert "CUDA_VISIBLE_DEVICES" not in unit
    assert "PrivateDevices" not in unit
    assert "pull" not in unit


def test_explicit_cache_overrides_environment_and_never_changes_permissions(host, monkeypatch):
    explicit = host.home / "chosen"
    explicit.mkdir(mode=0o750)
    monkeypatch.setenv("OLLAMA_MODELS", str(host.home / "environment"))
    assert module.select_models(host.home, str(explicit)) == explicit
    assert explicit.stat().st_mode & 0o777 == 0o750
    assert module.select_models(host.home, None) == host.home / "environment"


@pytest.mark.parametrize("location", ["user", "system"])
def test_single_populated_cache_is_selected_without_creating_another(host, location):
    cache = host.home / ".ollama/models" if location == "user" else module.SYSTEM_MODELS
    cache.mkdir(parents=True)
    (cache / "blobs").mkdir()
    assert module.select_models(host.home, None) == cache
    if location == "system":
        assert not (host.home / ".ollama/models").exists()


def test_populated_user_cache_with_system_file_raises(tmp_path, monkeypatch):
    user_cache = tmp_path / "home" / ".ollama" / "models"
    user_cache.mkdir(parents=True)
    (user_cache / "dummy").write_text("x")
    system_file = tmp_path / "system_ollama"
    system_file.write_text("not a dir")
    monkeypatch.setattr(module, "SYSTEM_MODELS", system_file)
    monkeypatch.delenv("OLLAMA_MODELS", raising=False)
    with pytest.raises(AgentError, match="Model cache is not a directory"):
        module.select_models(home=tmp_path / "home", explicit=None)


def test_ambiguous_model_caches_require_explicit_selection(host):
    for cache in (host.home / ".ollama/models", module.SYSTEM_MODELS):
        cache.mkdir(parents=True)
        (cache / "blobs").mkdir()
    with pytest.raises(AgentError, match="Multiple model caches"):
        module.select_models(host.home, None)
    assert module.select_models(host.home, str(module.SYSTEM_MODELS)) == module.SYSTEM_MODELS


def test_same_cache_reached_by_two_paths_is_not_ambiguous(host):
    cache = host.home / ".ollama/models"
    cache.mkdir(parents=True)
    (cache / "blobs").mkdir()
    module.SYSTEM_MODELS.symlink_to(cache, target_is_directory=True)
    assert module.select_models(host.home, None) == cache


def test_unwritable_cache_fails_before_service_or_cache_mutation(host, monkeypatch):
    cache = host.home / "locked-models"
    cache.mkdir()
    original = module.os.access
    monkeypatch.setattr(
        module.os,
        "access",
        lambda path, mode: False if Path(path) == cache else original(path, mode),
    )
    with pytest.raises(AgentError, match="readable and writable"):
        host.bootstrap.setup(models_dir=str(cache))
    assert not host.calls and not host.bootstrap.unit_path.exists()


@pytest.mark.parametrize(
    "system,changes",
    [
        (True, {"ActiveState": "active"}),
        (True, {"UnitFileState": "enabled"}),
        (True, {"UnitFileState": "enabled-runtime"}),
        (False, {"ActiveState": "activating"}),
    ],
)
def test_existing_service_that_can_claim_port_is_preserved(host, system, changes):
    host.states[("ollama.service", system)] = {**absent(), "LoadState": "loaded", **changes}
    with pytest.raises(AgentError, match="may claim port"):
        host.bootstrap.setup()
    assert not host.calls and not host.bootstrap.unit_path.exists()


def test_non_ollama_listener_is_preserved(host):
    host.occupied = True
    with pytest.raises(AgentError, match="Port 11434 is occupied"):
        host.bootstrap.setup()
    assert not host.calls and not host.bootstrap.unit_path.exists()


@pytest.mark.parametrize("kind", ["foreign", "modified", "symlink", "hardlink"])
def test_unowned_or_modified_unit_is_never_replaced(host, kind):
    write_owned(host)
    unit = host.bootstrap.unit_path
    if kind == "foreign":
        unit.write_text("[Service]\nExecStart=/bin/true\n")
    elif kind == "modified":
        unit.write_text(unit.read_text() + "Environment=EXTRA=1\n")
    else:
        original = unit.with_suffix(".original")
        unit.rename(original)
        unit.symlink_to(original) if kind == "symlink" else os.link(original, unit)
    previous = unit.read_bytes()
    with pytest.raises(AgentError):
        host.bootstrap.setup()
    assert unit.read_bytes() == previous and not host.calls


@pytest.mark.parametrize(
    "property,value",
    [
        ("DropInPaths", "/etc/systemd/user/local-bridge-ollama.service.d/override.conf"),
        ("FragmentPath", "/etc/systemd/user/local-bridge-ollama.service"),
    ],
)
def test_shadowed_or_overridden_managed_unit_is_not_controlled(host, property, value):
    write_owned(host)
    host.states[(module.UNIT, False)] = {**absent(), property: value}
    with pytest.raises(AgentError, match="drop-ins|shadows"):
        host.bootstrap.action("start")
    assert not host.calls


def test_repeated_setup_does_not_rewrite_unit_or_restart_service(host):
    host.bootstrap.setup()
    before = host.bootstrap.unit_path.stat().st_ino, host.bootstrap.unit_path.read_bytes()
    host.calls.clear()
    result = host.bootstrap.setup()
    assert result["api_ready"]
    assert before == (host.bootstrap.unit_path.stat().st_ino, host.bootstrap.unit_path.read_bytes())
    assert not any("restart" in args or "stop" in args for args in host.calls)


def test_stopped_owned_unit_does_not_take_over_healthy_external_api(host):
    host.bootstrap.setup()
    host.bootstrap.action("stop")
    host.observed = {"ok": True, "models": [{"name": "external"}]}
    previous = host.bootstrap.unit_path.read_bytes()
    host.calls.clear()
    result = host.bootstrap.setup()
    assert result["mode"] == "external" and result["api_ready"]
    assert not host.calls and host.bootstrap.unit_path.read_bytes() == previous
    assert host.bootstrap.status()["mode"] == "external"


def test_rerun_recovers_unit_written_before_failed_daemon_reload(host):
    host.fail_reload = True
    with pytest.raises(AgentError, match="injected daemon-reload"):
        host.bootstrap.setup()
    assert host.bootstrap.owned() == managed_config(host)
    assert not any("start" in args for args in host.calls)
    host.fail_reload = False
    host.calls.clear()
    assert host.bootstrap.setup()["api_ready"]
    assert host.calls[0] == ("systemctl", "--user", "daemon-reload")
    assert host.states[(module.UNIT, False)]["LoadState"] == "loaded"


def test_active_service_reconfiguration_requires_explicit_stop(host):
    host.bootstrap.setup()
    before = host.bootstrap.unit_path.read_bytes()
    host.calls.clear()
    with pytest.raises(AgentError, match="stop it before reconfiguration"):
        host.bootstrap.setup(models_dir=str(host.home / "different-models"))
    assert all(args == ("systemctl", "--user", "daemon-reload") for args in host.calls)
    assert host.bootstrap.unit_path.read_bytes() == before
    assert not (host.home / "different-models").exists()


@pytest.mark.parametrize("action", ["start", "stop", "logs"])
def test_actions_only_control_owned_unit(host, action):
    with pytest.raises(AgentError, match="external services are not controlled"):
        host.bootstrap.action(action)
    assert not host.calls
    host.bootstrap.setup()
    host.calls.clear()
    result = host.bootstrap.action(action)
    assert result["unit"] == module.UNIT
    assert all(module.UNIT in args for args in host.calls)
    assert all("sudo" not in args and "ollama.service" not in args for args in host.calls)
    if action == "logs":
        assert host.calls == [
            ("journalctl", "--user", "--unit", module.UNIT, "--no-pager", "--lines=40")
        ]


def test_failed_journal_read_is_reported_as_error(host, monkeypatch):
    write_owned(host)
    monkeypatch.setattr(
        module,
        "command",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args, 1, "partial output", "Access denied"
        ),
    )
    with pytest.raises(AgentError, match="Access denied"):
        host.bootstrap.action("logs")


def test_linger_denial_reports_ready_service_and_specific_remedy(host, monkeypatch, capsys):
    monkeypatch.setattr(module.os, "getuid", lambda: 1000)
    monkeypatch.setattr(module.pwd, "getpwuid", lambda _: SimpleNamespace(pw_name="desktop"))
    monkeypatch.setattr(module, "Bootstrap", lambda *args: host.bootstrap)
    monkeypatch.setattr(
        host.bootstrap,
        "setup",
        lambda **kwargs: {
            "mode": "managed",
            "api_ready": True,
            "linger": host.bootstrap.linger(kwargs["linger"]),
        },
    )
    assert module.main(["setup", "--linger"]) == 1
    output = capsys.readouterr().out
    assert '"api_ready": true' in output and "sudo loginctl enable-linger desktop" in output
    assert host.calls[0] == ("loginctl", "enable-linger", "desktop", "--no-ask-password")


def test_linger_status_is_observed_and_never_requested_implicitly(host):
    result = host.bootstrap.setup()
    assert not result["linger"]["enabled"] and not result["linger"]["requested"]
    assert not any("enable-linger" in args for args in host.calls)
    host.lingering = True
    assert host.bootstrap.status()["linger"]["enabled"]


def test_generated_unit_quotes_systemd_arguments_and_specifiers(host):
    config = {
        "binary": '/tmp/bin odd%$"\\/ollama',
        "models_dir": '/tmp/model cache %n $HOME "quoted" \\ weights',
        "home": '/tmp/service home %h $HOME "quoted" \\ local',
    }
    unit = module.render_unit(config)
    assert '"/tmp/bin odd%%$$\\"\\\\/ollama"' in unit
    assert '"OLLAMA_MODELS=/tmp/model cache %%n $$HOME \\"quoted\\" \\\\ weights"' in unit
    assert "WorkingDirectory=" not in unit
    assert "ExecStart=" in unit and " /bin/sh " not in unit


@pytest.mark.parametrize(
    "path", ["relative/path", "/tmp/line\nbreak", "/tmp/nul\x00byte", "/tmp/" + "x" * 4096]
)
def test_unit_rejects_unrepresentable_paths(host, path):
    with pytest.raises(AgentError):
        module.render_unit({**managed_config(host), "models_dir": path})


@pytest.mark.parametrize("unusual_paths", [False, True])
def test_generated_unit_passes_real_systemd_parser_if_available(host, tmp_path, unusual_paths):
    analyzer = "/usr/bin/systemd-analyze"
    if not Path(analyzer).is_file():
        pytest.skip("systemd-analyze is unavailable")
    unit = tmp_path / module.UNIT
    config = managed_config(host)
    if unusual_paths:
        config = {key: value + ' odd %n $HOME "quotes" \\ suffix' for key, value in config.items()}
    unit.write_text(module.render_unit(config))
    result = subprocess.run(
        [analyzer, "verify", str(unit)], capture_output=True, text=True, timeout=15, check=False
    )
    assert result.returncode == 0, result.stderr


def executable(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(0o700)
    return path


def test_missing_path_discovers_user_local_installation(host, monkeypatch):
    monkeypatch.setenv("PATH", str(host.home / "missing-path"))
    binary = executable(host.home / ".local/bin/ollama")
    result = host.bootstrap.setup()
    assert result["configuration"]["binary"] == str(binary)
    assert str(binary) in host.bootstrap.unit_path.read_text()


@pytest.mark.parametrize("selection", ["explicit", "stored"])
def test_missing_selected_executable_never_falls_back_to_another_installation(host, selection):
    missing = str(host.home / "removed/ollama")
    result = module.discover_binary(host.home, **{selection: missing})
    assert result["selected"] is None
    assert "No alternate installation was selected" in result["error"]
    assert result["checked"] == [
        {
            "path": missing,
            "source": "--ollama-bin" if selection == "explicit" else "managed unit",
            "state": "missing",
        }
    ]


@pytest.mark.parametrize(
    "kind,expected",
    [("directory", "not a regular file"), ("nonexecutable", "not executable by this user")],
)
def test_unusable_executable_has_specific_diagnostic(host, kind, expected):
    binary = host.home / "unusable-ollama"
    if kind == "directory":
        binary.mkdir()
    else:
        binary.write_text("not executable")
        binary.chmod(0o600)
    result = module.discover_binary(host.home, explicit=str(binary))
    assert result["selected"] is None
    assert result["checked"][0]["state"] == expected
    assert expected in result["error"]


def test_fallback_aliases_are_deduplicated_and_invocation_path_is_preserved(host, monkeypatch):
    monkeypatch.setenv("PATH", str(host.home / "missing-path"))
    invocation = host.home / ".local/bin/ollama"
    invocation.parent.mkdir(parents=True)
    invocation.symlink_to(host.binary)
    alias = module.SYSTEM_BINARIES[0]
    alias.parent.mkdir(parents=True)
    alias.symlink_to(host.binary)
    result = module.discover_binary(host.home)
    assert result["error"] is None
    assert result["selected"] == str(invocation)
    assert sum(item["state"] == "executable" for item in result["checked"]) == 2


def test_distinct_fallback_installations_require_explicit_selection(host, monkeypatch):
    monkeypatch.setenv("PATH", str(host.home / "missing-path"))
    first = executable(host.home / ".local/bin/ollama")
    second = executable(module.SYSTEM_BINARIES[0])
    result = module.discover_binary(host.home)
    assert result["selected"] is None
    assert "Multiple Ollama executables" in result["error"]
    assert module.discover_binary(host.home, explicit=str(second))["selected"] == str(second)
    assert first.exists()


@pytest.mark.parametrize("selection", ["PATH", "explicit", "stored"])
def test_selected_symlink_preserves_invocation_path(host, monkeypatch, selection):
    invocation = host.home / "launchers/ollama"
    invocation.parent.mkdir()
    invocation.symlink_to(host.binary)
    arguments = {}
    if selection == "PATH":
        monkeypatch.setenv("PATH", str(invocation.parent))
    else:
        arguments[selection] = str(invocation)
    result = module.discover_binary(host.home, **arguments)
    assert result["selected"] == str(invocation)
    assert result["error"] is None


@pytest.mark.parametrize("dispatcher", ["snap", "flatpak"])
def test_known_packaged_dispatcher_is_not_treated_as_native_ollama(host, dispatcher):
    target = executable(host.home / "dispatchers" / dispatcher)
    invocation = host.home / "launchers/ollama"
    invocation.parent.mkdir()
    invocation.symlink_to(target)
    result = module.discover_binary(host.home, explicit=str(invocation))
    assert result["selected"] is None
    assert "packaged launcher" in result["error"]
    assert "start its existing server" in result["checked"][0]["state"]


@pytest.mark.parametrize("system", [False, True])
def test_existing_enabled_service_precedes_missing_path_error_without_mutation(
    host, monkeypatch, system
):
    monkeypatch.setenv("PATH", str(host.home / "missing-path"))
    host.states[("ollama.service", system)] = {
        **absent(),
        "LoadState": "loaded",
        "UnitFileState": "enabled",
    }
    prefix = "sudo systemctl" if system else "systemctl --user"
    with pytest.raises(AgentError, match=f"{prefix} start ollama.service"):
        host.bootstrap.setup()
    assert not host.calls
    assert not host.bootstrap.state.exists()
    assert not host.bootstrap.unit_path.exists()
    assert not (host.home / ".ollama").exists()


def test_all_missing_executables_report_checked_paths_without_mutation(host, monkeypatch):
    monkeypatch.setenv("PATH", str(host.home / "missing-path"))
    with pytest.raises(module.ExecutableError) as error:
        host.bootstrap.setup()
    result = error.value.discovery
    assert result["selected"] is None
    assert "container or app-managed" in result["error"]
    assert [item["path"] for item in result["checked"]] == list(
        map(
            str,
            (host.home / ".local/bin/ollama", host.home / "bin/ollama", *module.SYSTEM_BINARIES),
        )
    )
    assert all(item["state"] == "missing" for item in result["checked"])
    assert not host.calls
    assert not host.bootstrap.state.exists()
    assert not host.bootstrap.unit_path.exists()
    assert not (host.home / ".ollama").exists()


def test_unconfigured_status_reports_executable_discovery_without_mutation(host):
    result = host.bootstrap.status()
    assert result["mode"] == "unconfigured"
    assert result["executable_discovery"]["selected"] == str(host.binary)
    assert not host.calls
    assert not host.bootstrap.state.exists()
    assert not host.bootstrap.unit_path.exists()


def test_cli_executable_failure_emits_structured_discovery(host, monkeypatch, capsys):
    monkeypatch.setenv("PATH", str(host.home / "missing-path"))
    monkeypatch.setattr(module.os, "getuid", lambda: 1000)
    monkeypatch.setattr(module, "Bootstrap", lambda *args: host.bootstrap)
    assert module.main(["setup", "--linger"]) == 1
    captured = capsys.readouterr()
    assert not captured.out
    result = json.loads(captured.err)
    assert result["ok"] is False
    assert result["error"] == result["executable_discovery"]["error"]
    assert result["executable_discovery"]["checked"][0]["state"] == "missing"
    assert not host.calls
    assert not host.bootstrap.state.exists()
