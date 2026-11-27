"""Operator setup/lifecycle helper for the Ollama API used by Local Bridge.

Run as the desktop user: python3 -m scripts.bootstrap_ollama setup --linger
Existing healthy servers are reused. Only this helper's own user unit is managed.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import pwd
import shutil
import socket
import stat
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from scripts.lbfast_base import AgentError, redact_diagnostic, run
from scripts.lbfast_ollama_worker import inventory

UNIT = "local-bridge-ollama.service"
MARKER = "# Local Bridge Ollama bootstrap v1\n# config: "
UNIT_LIMIT = 16 * 1024
SYSTEM_MODELS = Path("/usr/share/ollama/.ollama/models")
SYSTEM_BINARIES = (
    Path("/usr/local/bin/ollama"),
    Path("/usr/bin/ollama"),
    Path("/bin/ollama"),
    Path("/opt/ollama/bin/ollama"),
    Path("/opt/ollama/ollama"),
)
PROPERTIES = ("LoadState", "ActiveState", "UnitFileState", "FragmentPath", "DropInPaths")


class ExecutableError(AgentError):
    def __init__(self, discovery: dict[str, Any]):
        super().__init__(discovery["error"])
        self.discovery = discovery


def discover_binary(
    home: Path, explicit: str | None = None, stored: str | None = None
) -> dict[str, Any]:
    """Inspect a fixed list; never execute a candidate or search model directories."""
    selected = explicit if explicit is not None else stored
    source = "--ollama-bin" if explicit is not None else "managed unit"
    if selected is None:
        selected = shutil.which("ollama")
        source = "PATH"
        if selected:
            selected = str(Path(selected).absolute())
    paths = (
        [Path(selected)]
        if selected is not None
        else [home / ".local/bin/ollama", home / "bin/ollama", *SYSTEM_BINARIES]
    )
    checked = []
    usable = {}
    for path in paths:
        item = {"path": str(path), "source": source if selected is not None else "common location"}
        try:
            path_text(str(path))
            info = path.stat()
            resolved = path.resolve()
            if not stat.S_ISREG(info.st_mode):
                item["state"] = "not a regular file"
            elif not os.access(path, os.X_OK):
                item["state"] = "not executable by this user"
            elif resolved.name in {"snap", "flatpak"}:
                item["state"] = "packaged launcher; start its existing server to reuse the API"
            else:
                item["state"] = "executable"
                usable.setdefault(str(resolved), str(path))
        except FileNotFoundError:
            item["state"] = "missing"
        except (AgentError, OSError, RuntimeError) as exc:
            item["state"] = redact_diagnostic(str(exc))[-500:]
        checked.append(item)
    result: dict[str, Any] = {"selected": None, "checked": checked, "error": None}
    if len(usable) == 1:
        # Keep the invoked path: resolving a launcher symlink can change argv[0].
        result["selected"] = next(iter(usable.values()))
    elif len(usable) > 1:
        result["error"] = (
            "Multiple Ollama executables found; choose --ollama-bin using a checked path."
        )
    elif selected is not None:
        result["error"] = (
            f"Cannot use Ollama executable from {source}: {selected} ({checked[0]['state']}). No alternate installation was selected."
        )
    else:
        result["error"] = (
            "No runnable Ollama executable found in PATH or the checked locations. "
            "A container or app-managed installation may have no standalone host binary. "
            "Start its existing server on 127.0.0.1:11434 and rerun setup, or select the "
            "installed native executable with --ollama-bin /absolute/path."
        )
    return result


def command(*args: str, check: bool = True, timeout: int = 20):
    return run(list(args), check=check, timeout=timeout)


def path_text(value: str) -> str:
    if not isinstance(value, str) or not value.startswith("/") or len(value.encode()) > 4096:
        raise AgentError("bootstrap paths must be bounded absolute paths")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise AgentError("bootstrap paths cannot contain control characters")
    return value


def quote(value: str, *, argument: bool = True) -> str:
    path_text(value) if value.startswith("/") else None
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    if argument:
        escaped = escaped.replace("$", "$$")
    return f'"{escaped}"'


def render_unit(config: dict[str, str]) -> str:
    if set(config) != {"binary", "models_dir", "home"}:
        raise AgentError("managed Ollama unit metadata is invalid")
    for value in config.values():
        path_text(value)
    argv = [
        "/usr/bin/env",
        "-i",
        f"HOME={config['home']}",
        "PATH=/usr/local/bin:/usr/bin:/bin",
        "LANG=C.UTF-8",
        "OLLAMA_HOST=127.0.0.1:11434",
        f"OLLAMA_MODELS={config['models_dir']}",
        "OLLAMA_NO_CLOUD=1",
        "OLLAMA_NUM_PARALLEL=1",
        "OLLAMA_MAX_LOADED_MODELS=1",
        "OLLAMA_MAX_QUEUE=8",
        config["binary"],
        "serve",
    ]
    unit = (
        MARKER + json.dumps(config, ensure_ascii=True, sort_keys=True) + "\n"
        "[Unit]\nDescription=Local Bridge Ollama API\n"
        "StartLimitIntervalSec=60\nStartLimitBurst=3\n\n"
        "[Service]\nType=simple\n"
        f"ExecStart={' '.join(quote(arg) for arg in argv)}\n"
        "Restart=on-failure\nRestartSec=5\nTimeoutStopSec=30\n"
        "KillMode=control-group\nNoNewPrivileges=true\nUMask=0077\n\n"
        "[Install]\nWantedBy=default.target\n"
    )
    if len(unit.encode()) > UNIT_LIMIT:
        raise AgentError("managed Ollama unit exceeds its size limit")
    return unit


def unit_state(name: str, *, system: bool = False) -> dict[str, str]:
    args = ["systemctl"] + ([] if system else ["--user"])
    result = command(
        *args, "show", name, "--no-pager", "--property=" + ",".join(PROPERTIES), check=False
    )
    if result.returncode:
        raise AgentError(
            "Cannot inspect systemd " + ("system" if system else "user") + " service state"
        )
    values = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    if values.get("LoadState") not in {"loaded", "not-found", "masked"}:
        raise AgentError(f"Cannot establish service state for {name}")
    return values


def occupied_port() -> bool:
    try:
        with socket.create_connection(("127.0.0.1", 11434), timeout=1):
            return True
    except ConnectionRefusedError:
        return False
    except OSError as exc:
        raise AgentError("Cannot establish whether the Ollama port is free") from exc


def select_models(home: Path, explicit: str | None) -> Path:
    chosen = explicit or os.environ.get("OLLAMA_MODELS")
    if chosen:
        path = Path(chosen).expanduser()
        if not path.is_absolute():
            raise AgentError("--models-dir / OLLAMA_MODELS must be an absolute path")
        path = path.resolve()
    else:
        candidates = []
        for candidate in (home / ".ollama/models", SYSTEM_MODELS):
            try:
                resolved = candidate.resolve()
                try:
                    info = candidate.stat()
                except FileNotFoundError:
                    continue
                else:
                    if not stat.S_ISDIR(info.st_mode):
                        raise AgentError(f"Model cache is not a directory: {candidate}")
                    # Inspect one directory entry, never traverse or copy the weights.
                    with os.scandir(candidate) as entries:
                        populated = next(entries, None) is not None
                    if populated and resolved not in candidates:
                        candidates.append(resolved)
            except OSError as exc:
                raise AgentError(
                    f"Cannot inspect {candidate}; select an accessible cache with --models-dir"
                ) from exc
        if len(candidates) > 1:
            raise AgentError(
                "Multiple model caches found; choose --models-dir: "
                + ", ".join(map(str, candidates))
            )
        path = candidates[0] if candidates else (home / ".ollama/models").resolve()
    path_text(str(path))
    if path.exists() and (not path.is_dir() or not os.access(path, os.R_OK | os.W_OK | os.X_OK)):
        raise AgentError(
            f"Cache must be readable and writable by this user: {path}. Use its existing Ollama service or select --models-dir; no permissions were changed."
        )
    return path


class Bootstrap:
    def __init__(self, home: Path, config_root: Path | None = None, data_root: Path | None = None):
        self.home = home.resolve()
        self.unit_dir = (config_root or self.home / ".config").resolve() / "systemd/user"
        self.unit_path = self.unit_dir / UNIT
        self.state = (data_root or self.home / ".local/share").resolve() / "local-bridge/ollama"
        self.service_home = self.state / "home"

    def owned(self) -> dict[str, str] | None:
        try:
            fd = os.open(self.unit_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise AgentError("Existing Ollama user unit is unsafe; it was not changed") from exc
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
                raise AgentError("Existing Ollama unit is not an owned regular file")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                raw = stream.read(UNIT_LIMIT + 1)
        finally:
            os.close(fd)
        try:
            text = raw.decode()
            if not text.startswith(MARKER) or len(raw) > UNIT_LIMIT:
                raise ValueError
            config = json.loads(text[len(MARKER) :].split("\n", 1)[0])
            if not isinstance(config, dict) or config.get("home") != str(self.service_home):
                raise ValueError
            if render_unit(config) != text:
                raise ValueError
            return config
        except (ValueError, UnicodeError, TypeError) as exc:
            raise AgentError(
                "Existing Ollama unit is unrelated or manually changed; it was preserved"
            ) from exc

    def checked_service(self) -> dict[str, str]:
        state = unit_state(UNIT)
        if state.get("DropInPaths"):
            raise AgentError(
                "Managed Ollama unit has drop-ins; inspect them before using the bootstrapper"
            )
        fragment = state.get("FragmentPath")
        if fragment and fragment != str(self.unit_path):
            raise AgentError("Another unit shadows the managed Ollama service")
        return state

    def conflicts(self) -> None:
        for system in (False, True):
            state = unit_state("ollama.service", system=system)
            if state.get("ActiveState") not in {"inactive", "failed", None} or state.get(
                "UnitFileState", ""
            ).startswith("enabled"):
                prefix = "sudo systemctl" if system else "systemctl --user"
                raise AgentError(
                    f"Existing {'system' if system else 'user'} ollama.service may claim port 11434. Start it with `{prefix} start ollama.service` and rerun setup to reuse it. It was not stopped or changed."
                )
        if occupied_port():
            raise AgentError(
                "Port 11434 is occupied but the Ollama API is not ready; inspect the existing listener"
            )

    @contextlib.contextmanager
    def lock(self):
        self.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        if (
            self.state.is_symlink()
            or not self.state.is_dir()
            or self.state.stat().st_uid != os.getuid()
        ):
            raise AgentError("Bootstrap state must be an owned directory")
        fd = os.open(self.state / "bootstrap.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise AgentError("Bootstrap lock is invalid")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise AgentError("Another Ollama bootstrapper is running") from None
            yield
        finally:
            os.close(fd)

    def install(self, config: dict[str, str]) -> None:
        self.unit_dir.mkdir(parents=True, exist_ok=True)
        self.service_home.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.service_home.is_symlink() or self.service_home.stat().st_uid != os.getuid():
            raise AgentError("Ollama service home must be an owned directory")
        Path(config["models_dir"]).mkdir(parents=True, exist_ok=True)
        self.owned()  # Refuse an unrelated destination before atomic replacement.
        raw = render_unit(config).encode()
        fd, name = tempfile.mkstemp(prefix="lb-ollama-", suffix=".service", dir=self.unit_dir)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.unit_path)
            directory = os.open(self.unit_dir, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            Path(name).unlink(missing_ok=True)
        command("systemctl", "--user", "daemon-reload")

    def linger(self, enable: bool = False) -> dict[str, Any]:
        user = pwd.getpwuid(os.getuid()).pw_name
        if enable:
            command("loginctl", "enable-linger", user, "--no-ask-password", check=False)
        result = command("loginctl", "show-user", user, "--property=Linger", "--value", check=False)
        active = result.returncode == 0 and result.stdout.strip() == "yes"
        return {
            "enabled": active,
            "requested": enable,
            "remedy": None if active else f"sudo loginctl enable-linger {user}",
        }

    def wait_ready(self) -> dict[str, Any]:
        deadline = time.monotonic() + 30
        observed = {}
        while True:
            state = self.checked_service()
            observed = inventory()
            if state.get("ActiveState") == "active" and observed.get("ok"):
                return observed
            if state.get("ActiveState") == "failed" or time.monotonic() >= deadline:
                raise AgentError(
                    f"Managed service/API is not ready ({observed.get('error_kind', 'no API')}). Run `python3 -m scripts.bootstrap_ollama logs`; existing files and services were preserved."
                )
            time.sleep(0.5)

    def status(self) -> dict[str, Any]:
        config = self.owned()
        observed = inventory()
        service = self.checked_service() if config else None
        managed = service and service.get("ActiveState") in {"active", "activating"}
        result = {
            "api_ready": observed.get("ok") is True,
            "inventory": observed,
            "mode": "managed"
            if managed
            else "external"
            if observed.get("ok")
            else "managed"
            if config
            else "unconfigured",
        }
        if config:
            result.update(configuration=config, service=service, linger=self.linger())
        result["executable_discovery"] = discover_binary(
            self.home, stored=(config or {}).get("binary")
        )
        return result

    def setup(
        self, *, models_dir: str | None = None, ollama_bin: str | None = None, linger: bool = False
    ) -> dict[str, Any]:
        owned = self.owned()
        observed = inventory()
        service = self.checked_service() if owned else None
        managed = service and service.get("ActiveState") not in {"inactive", "failed", None}
        if observed.get("ok") and not managed:
            result = {
                "mode": "external",
                "api_ready": True,
                "inventory": observed,
                "note": "Existing Ollama API reused; its service, cache and boot policy were not changed.",
            }
            if owned:
                result.update(configuration=owned, service=service)
                result["note"] += " The installed Local Bridge unit is stopped; it was not started."
            return result
        if not managed:
            self.conflicts()  # Report an existing service before a misleading PATH failure.
        discovery = discover_binary(
            self.home, explicit=ollama_bin, stored=(owned or {}).get("binary")
        )
        if discovery["error"]:
            raise ExecutableError(discovery)
        models = select_models(self.home, models_dir or (owned or {}).get("models_dir"))
        config = {
            "binary": discovery["selected"],
            "models_dir": str(models),
            "home": str(self.service_home),
        }
        render_unit(config)
        with self.lock():
            owned = self.owned()
            if owned is not None:
                # A previous install may have reached disk before reload failed.
                # Reloading definitions does not restart an active service.
                command("systemctl", "--user", "daemon-reload")
            state = self.checked_service()
            if state.get("ActiveState") not in {"inactive", "failed", None}:
                if owned != config:
                    raise AgentError(
                        "Managed service is running with different settings; stop it before reconfiguration"
                    )
            else:
                self.conflicts()
                if owned != config:
                    self.install(config)
            self.checked_service()
            command("systemctl", "--user", "enable", UNIT)
            command("systemctl", "--user", "start", UNIT)
            observed = self.wait_ready()
            linger_state = self.linger(linger)
        return {
            "mode": "managed",
            "api_ready": True,
            "inventory": observed,
            "configuration": config,
            "unit": str(self.unit_path),
            "linger": linger_state,
            "unit_sha256": hashlib.sha256(self.unit_path.read_bytes()).hexdigest(),
            "note": "Service ready; Local Bridge model selection and job activation remain separate.",
        }

    def action(self, action: str) -> dict[str, Any]:
        if self.owned() is None:
            raise AgentError("No managed Ollama unit; external services are not controlled")
        with self.lock():
            self.owned()
            state = self.checked_service()
            if action == "logs":
                result = command(
                    "journalctl", "--user", "--unit", UNIT, "--no-pager", "--lines=40", check=False
                )
                if result.returncode:
                    raise AgentError(
                        f"Cannot read managed Ollama logs (exit {result.returncode}): "
                        + redact_diagnostic(result.stderr)[-4000:]
                    )
                return {"unit": UNIT, "logs": redact_diagnostic(result.stdout)[-24000:]}
            if action == "start":
                if state.get("ActiveState") not in {"active", "activating"}:
                    self.conflicts()
                command("systemctl", "--user", "start", UNIT)
                return {"unit": UNIT, "inventory": self.wait_ready(), "api_ready": True}
            command("systemctl", "--user", "stop", UNIT, timeout=40)
            return {
                "unit": UNIT,
                "service": self.checked_service(),
                "note": "Managed service stopped. Local Bridge job state was not modified.",
            }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action", nargs="?", choices=("setup", "status", "start", "stop", "logs"), default="setup"
    )
    parser.add_argument("--models-dir", help="Reuse this writable model cache; no copy or download")
    parser.add_argument("--ollama-bin", help="Absolute path to an existing Ollama executable")
    parser.add_argument(
        "--linger", action="store_true", help="Request boot/logout persistence for the user service"
    )
    args = parser.parse_args(argv)
    try:
        if os.getuid() == 0:
            raise AgentError("Run as your normal desktop user, without sudo")
        if args.action != "setup" and (args.models_dir or args.ollama_bin or args.linger):
            raise AgentError("--models-dir, --ollama-bin and --linger apply only to setup")
        home = Path.home()
        bootstrap = Bootstrap(
            home,
            Path(os.environ.get("XDG_CONFIG_HOME", str(home / ".config"))),
            Path(os.environ.get("XDG_DATA_HOME", str(home / ".local/share"))),
        )
        if args.action == "setup":
            result = bootstrap.setup(
                models_dir=args.models_dir, ollama_bin=args.ollama_bin, linger=args.linger
            )
        elif args.action == "status":
            result = bootstrap.status()
        else:
            result = bootstrap.action(args.action)
        print(json.dumps(result, indent=2))
        return 1 if args.linger and result.get("linger", {}).get("enabled") is False else 0
    except (AgentError, OSError) as exc:
        error = {"ok": False, "error": redact_diagnostic(str(exc))[-4000:]}
        if isinstance(exc, ExecutableError):
            error["executable_discovery"] = exc.discovery
        print(json.dumps(error, indent=2), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
