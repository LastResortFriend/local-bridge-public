"""Fixed Docker Compose lifecycle glue, not a replacement agent loop.

The initial pilot is offline. An explicit native DeepSeek overlay can add
provider configuration and outbound networking, without a Bridge model gateway.
Keys are entered locally through OpenCode; no paid jobs are started here.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import ipaddress
import json
import os
import secrets
import stat
import tarfile
import time
from pathlib import Path, PurePosixPath
from typing import Any

from scripts.lbfast_base import AgentError, redact_diagnostic, run
from scripts.lbfast_opencode_deepseek import enabled as deepseek_enabled

CONTROL = Path(__file__).resolve().parents[1]
ROOT = Path.home() / ".local/share/local-bridge/opencode-pilot"
DOCKER = "/usr/bin/docker"
PROJECT = "local-bridge-opencode"
NAME = "local-bridge-opencode"
IMAGE = "local-bridge-opencode:1.18.30-pilot1"
PORT = 4096
RECIPES = frozenset(
    {
        "opencode-status",
        "opencode-up",
        "opencode-stop",
        "opencode-deepseek-setup",
        "opencode-deepseek-check",
        "opencode-job-start",
        "opencode-job-status",
        "opencode-job-stop",
    }
)
MUTATING = frozenset(
    {
        "opencode-up",
        "opencode-stop",
        "opencode-deepseek-setup",
        "opencode-job-start",
        "opencode-job-stop",
    }
)
CONFIG = {
    "$schema": "https://opencode.ai/config.json",
    "autoupdate": False,
    "share": "disabled",
    "enabled_providers": [],
    "permission": {"*": "ask", "read": "allow", "glob": "allow", "grep": "allow"},
}
SANDBOX_INSTRUCTIONS = """# Disposable OpenCode pilot
This is a copy, NOT the Local Bridge control checkout. Work only in /workspace.
Use OpenCode's normal source discovery, edit and test tools inside this container.
Never run host installation/admin scripts, access Docker, seek host credentials,
push to GitHub, or access host databases. There is no GitHub remote
and no host home or Docker socket mounted. Return a patch and honest test evidence.
Changes are not automatically accepted upstream. Original host instructions are
in HOST_AGENTS_REFERENCE.md for context, not permission to administer the host.
Paid model access is not yet configured.
"""


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def document(value: Any) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode()


def private_directory(path: Path) -> None:
    for part in reversed((path, *path.parents)):
        if part.is_symlink():
            raise AgentError("OpenCode state path contains a symlink")
        if not part.exists():
            part.mkdir(mode=0o700)
        if not part.is_dir():
            raise AgentError("OpenCode state path is not a directory")
    info = path.stat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise AgentError("OpenCode state directory is not private to the current user")


def read_private(path: Path, limit: int = 65536) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            raise AgentError("OpenCode state file identity is invalid")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            value = stream.read(limit + 1)
        if len(value) > limit:
            raise AgentError("OpenCode state file is too large")
        return value
    finally:
        os.close(fd)


def create_file(path: Path, content: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())


def composition(root: Path) -> dict[str, Any]:
    return {
        "name": PROJECT,
        "services": {
            "opencode": {
                "image": IMAGE,
                "build": {"context": str(root), "dockerfile": "Dockerfile"},
                "container_name": NAME,
                "user": f"{os.getuid()}:{os.getgid()}",
                "working_dir": "/workspace",
                "init": True,
                "restart": "unless-stopped",
                "read_only": True,
                "cap_drop": ["ALL"],
                "security_opt": ["no-new-privileges:true"],
                "pids_limit": 256,
                "cpus": 4,
                "mem_limit": "8g",
                "memswap_limit": "8g",
                "ports": [f"127.0.0.1:{PORT}:4096"],
                "env_file": [str(root / "server.env")],
                "environment": {
                    "HOME": "/home/opencode",
                    "OPENCODE_CONFIG": "/config/opencode.json",
                    "OPENCODE_DISABLE_AUTOUPDATE": "true",
                    "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
                    "OPENCODE_DISABLE_PROJECT_CONFIG": "true",
                    "OPENCODE_DISABLE_MODELS_FETCH": "true",
                },
                "volumes": [
                    {
                        "type": "bind",
                        "source": str(root / "workspace"),
                        "target": "/workspace",
                        "bind": {"create_host_path": False},
                    },
                    {
                        "type": "bind",
                        "source": str(root / "home"),
                        "target": "/home/opencode",
                        "bind": {"create_host_path": False},
                    },
                    {
                        "type": "bind",
                        "source": str(root / "opencode.json"),
                        "target": "/config/opencode.json",
                        "read_only": True,
                        "bind": {"create_host_path": False},
                    },
                ],
                "tmpfs": ["/tmp:rw,nosuid,nodev,size=512m,mode=1777"],
                "logging": {"driver": "json-file", "options": {"max-size": "10m", "max-file": "3"}},
            }
        },
        "networks": {"default": {"internal": True}},
    }


def docker(*args: str, timeout: float = 30) -> str:
    return run(
        [DOCKER, "--host", "unix:///var/run/docker.sock", *args], timeout=timeout
    ).stdout.strip()


def compose(root: Path, *args: str, timeout: float = 30) -> str:
    extra = ["--file", str(root / "compose.deepseek.json")] if deepseek_enabled(root) else []
    return docker(
        "compose",
        "--env-file",
        "/dev/null",
        "--project-name",
        PROJECT,
        "--file",
        str(root / "compose.json"),
        *extra,
        *args,
        timeout=timeout,
    )


def seed(repo: Path, destination: Path, head: str, archive_path: Path) -> None:
    run(
        [
            "git",
            "--no-replace-objects",
            "archive",
            "--format=tar",
            "--output",
            str(archive_path),
            head,
        ],
        cwd=repo,
        timeout=30,
    )
    if archive_path.stat().st_size > 64 * 1024 * 1024:
        raise AgentError("OpenCode seed archive exceeds 64 MiB; preserved for inspection")
    with tarfile.open(archive_path, "r:") as archive:
        entries = archive.getmembers()
        for entry in entries:
            path = PurePosixPath(entry.name)
            if (
                path.is_absolute()
                or ".." in path.parts
                or not path.parts
                or not (entry.isfile() or entry.isdir())
            ):
                raise AgentError("OpenCode seed requires regular non-traversing tracked files")
        for entry in entries:
            path = PurePosixPath(entry.name)
            if path.parts[0] in {".git", ".opencode", ".claude"} or entry.name in {
                "opencode.json",
                "opencode.jsonc",
            }:
                continue
            target = destination.joinpath(*path.parts)
            if entry.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            source = archive.extractfile(entry)
            if source is None:
                raise AgentError("OpenCode seed member could not be read")
            with source, target.open("xb") as output:
                output.write(source.read())
            target.chmod(0o700 if entry.mode & 0o111 else 0o600)
    if (destination / "HOST_AGENTS_REFERENCE.md").exists():
        raise AgentError("Seed has a conflicting host-instructions filename")
    original = destination / "AGENTS.md"
    if original.exists():
        original.rename(destination / "HOST_AGENTS_REFERENCE.md")
    create_file(original, SANDBOX_INSTRUCTIONS.encode())
    args = [
        "git",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "commit.gpgsign=false",
        "-c",
        "user.name=OpenCode Pilot",
        "-c",
        "user.email=opencode@localhost",
    ]
    run([*args, "init", "--template=", "--initial-branch=opencode-pilot"], cwd=destination)
    run([*args, "add", "."], cwd=destination)
    run([*args, "commit", "-m", "Disposable Local Bridge snapshot"], cwd=destination)


def prepare(repo: Path, root: Path, head: str) -> dict[str, Any]:
    files = {
        "Dockerfile": (repo / "packaging/opencode/Dockerfile").read_bytes(),
        ".dockerignore": b"**\n!Dockerfile\n!.dockerignore\n",
        "compose.json": document(composition(root)),
        "opencode.json": document(CONFIG),
    }
    if root.exists() or root.is_symlink():
        private_directory(root)
        manifest = json.loads(read_private(root / "manifest.json"))
        if (
            manifest.get("version") != 1
            or manifest.get("project") != PROJECT
            or manifest.get("files") != {name: digest(value) for name, value in files.items()}
        ):
            raise AgentError("Existing OpenCode deployment differs; preserve it for review")
        for name, content in files.items():
            if read_private(root / name) != content:
                raise AgentError("Existing OpenCode deployment file changed")
        for name in ("workspace", "home"):
            if not (root / name).is_dir() or (root / name).is_symlink():
                raise AgentError("Original OpenCode data directory is missing or unsafe")
            private_directory(root / name)
        read_private(root / "server.env", 256)
        return manifest
    private_directory(root)
    for name in ("workspace", "home"):
        private_directory(root / name)
    for name, content in files.items():
        create_file(root / name, content)
    create_file(
        root / "server.env", ("OPENCODE_SERVER_PASSWORD=" + secrets.token_hex(32) + "\n").encode()
    )
    seed(repo, root / "workspace", head, root / "seed.tar")
    manifest = {
        "version": 1,
        "project": PROJECT,
        "source_head": head,
        "files": {name: digest(value) for name, value in files.items()},
    }
    create_file(root / "manifest.json", document(manifest))
    return manifest


def container_state() -> dict[str, Any] | None:
    found = docker("ps", "-a", "--filter", f"name=^/{NAME}$", "--format", "{{.ID}}")
    if not found:
        return None
    template = (
        '{"id":{{json .Id}},"image":{{json .Image}},"state":{{json .State.Status}},'
        '"labels":{{json .Config.Labels}},"host":{{json .HostConfig}},'
        '"mounts":{{json .Mounts}},"user":{{json .Config.User}},'
        '"networks":{{json .NetworkSettings.Networks}}}'
    )
    item = json.loads(docker("inspect", "--format", template, NAME))
    if item.get("labels", {}).get("com.docker.compose.project") != PROJECT:
        raise AgentError("The fixed container name belongs to another deployment")
    return item


def health(root: Path, host: str = "127.0.0.1") -> dict[str, Any]:
    raw = read_private(root / "server.env", 256).decode()
    prefix = "OPENCODE_SERVER_PASSWORD="
    password = raw.removeprefix(prefix).strip()
    if (
        not raw.startswith(prefix)
        or len(password) != 64
        or any(c not in "0123456789abcdef" for c in password)
    ):
        raise AgentError("OpenCode local authentication file is invalid")
    token = base64.b64encode(("opencode:" + password).encode()).decode()
    connection = http.client.HTTPConnection(host, PORT, timeout=3)
    try:
        connection.request("GET", "/global/health", headers={"Authorization": "Basic " + token})
        response = connection.getresponse()
        content = response.read(4097)
        if response.status != 200 or len(content) > 4096:
            return {"healthy": False, "http_status": response.status}
        value = json.loads(content)
        return {
            "healthy": value.get("healthy") is True,
            "version": str(value.get("version", ""))[:40],
        }
    finally:
        connection.close()


def startup_diagnostics(root: Path) -> dict[str, Any]:
    """Withhold process logs once native provider credentials may be present."""
    if os.path.lexists(root / "deepseek.ready"):
        return {"available": False, "reason": "provider_mode_logs_withheld"}
    raw = read_private(root / "server.env", 256).decode()
    password = raw.removeprefix("OPENCODE_SERVER_PASSWORD=").strip()
    if len(password) != 64 or any(c not in "0123456789abcdef" for c in password):
        return {"available": False}
    result = run(
        [DOCKER, "--host", "unix:///var/run/docker.sock", "logs", "--tail", "60", NAME],
        timeout=10,
        check=False,
    )
    text = (result.stdout + "\n" + result.stderr).replace(password, "[REDACTED]")
    safe = redact_diagnostic(text)
    return {
        "available": result.returncode == 0,
        "tail": safe[-4000:],
        "truncated": len(safe) > 4000,
    }


def inspect_policy(item: dict[str, Any], root: Path, *, deepseek: bool | None = None) -> bool:
    if deepseek is None:
        deepseek = deepseek_enabled(root)
    host = item["host"]
    config_name = "deepseek.json" if deepseek else "opencode.json"
    networks = {PROJECT + "_default"} | ({PROJECT + "_egress"} if deepseek else set())
    expected = {
        (str(root / "workspace"), "/workspace", True),
        (str(root / "home"), "/home/opencode", True),
        (str(root / config_name), "/config/opencode.json", False),
    }
    actual = {
        (entry["Source"], entry["Destination"], entry["RW"])
        for entry in item["mounts"]
        if entry.get("Type") == "bind"
    }
    return (
        item["user"] == f"{os.getuid()}:{os.getgid()}"
        and host.get("ReadonlyRootfs") is True
        and host.get("Privileged") is False
        and host.get("CapDrop") == ["ALL"]
        and "no-new-privileges:true" in host.get("SecurityOpt", [])
        and host.get("PortBindings")
        == {"4096/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(PORT)}]}
        and actual == expected
        and not host.get("Devices")
        and all(entry.get("Type") in {"bind", "tmpfs"} for entry in item["mounts"])
        and set(item["networks"]) == networks
        and host.get("Memory") == 8 * 1024**3
        and host.get("NanoCpus") == 4_000_000_000
        and host.get("PidsLimit") == 256
    )


def internal_address(item: dict[str, Any], network: dict[str, Any]) -> str:
    """Use only the fixed container's address in its inspected internal network."""
    name = PROJECT + "_default"
    if network.get("Internal") is not True or network.get("Name") != name:
        raise AgentError("OpenCode network identity is not internal")
    address = ipaddress.IPv4Address(item["networks"][name]["IPAddress"])
    subnets = [
        ipaddress.ip_network(part["Subnet"])
        for part in network["IPAM"]["Config"]
        if "Subnet" in part
    ]
    if (
        not address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_unspecified
        or address.is_multicast
        or not any(address in subnet for subnet in subnets)
    ):
        raise AgentError("OpenCode address is outside the inspected private network")
    return str(address)


def operate(target: Any, action: str) -> dict[str, Any]:
    if action not in RECIPES or target.repo != CONTROL or target.workspace_name != "local-bridge":
        raise AgentError("OpenCode lifecycle is restricted to the fixed control workspace")
    if os.getuid() == 0 or os.getgid() == 0:
        raise AgentError("OpenCode deployment requires a non-root user and group")
    if not Path(DOCKER).is_file():
        return {"ok": False, "state": "docker_cli_missing", "paid_access": False}
    version = docker("version", "--format", "{{.Server.Version}}")
    docker("compose", "version", "--short")
    if action.startswith("opencode-job-"):
        from scripts.lbfast_opencode_jobs import operate as job_operate

        return job_operate(target, action)
    if action == "opencode-deepseek-setup":
        from scripts.lbfast_opencode_deepseek import setup

        change = setup(target)
        return {**operate(target, "opencode-status"), **change}
    if action == "opencode-deepseek-check":
        from scripts.lbfast_opencode_deepseek import check

        return check()
    if action == "opencode-up":
        target.require_clean()
        target.require_branch()
        manifest = prepare(CONTROL, ROOT, target.head())
        item = container_state()
        if item is not None and not inspect_policy(item, ROOT):
            raise AgentError("Existing container isolation differs; no restart attempted")
        image_record = ROOT / "image-id"
        if image_record.exists():
            expected_image = read_private(image_record, 100).decode().strip()
            if docker("image", "inspect", IMAGE, "--format", "{{.Id}}") != expected_image:
                raise AgentError("OpenCode image tag changed; no start attempted")
            if item is not None and item["image"] != expected_image:
                raise AgentError("Existing OpenCode container uses a different image")
        else:
            if item is not None:
                raise AgentError("Existing container lacks its original image record")
            compose(ROOT, "build", "opencode", timeout=600)
            image_id = docker("image", "inspect", IMAGE, "--format", "{{.Id}}")
            if not image_id.startswith("sha256:") or len(image_id) != 71:
                raise AgentError("Docker did not return a valid built-image identity")
            create_file(image_record, (image_id + "\n").encode())
        compose(
            ROOT,
            "up",
            "-d",
            "--no-build",
            "--no-recreate",
            "--pull",
            "never",
            "opencode",
            timeout=90,
        )
    elif action == "opencode-stop":
        manifest = prepare(CONTROL, ROOT, target.head()) if ROOT.exists() else None
        if manifest is None:
            return {"state": "not_prepared", "paid_access": False}
        item = container_state()
        if item is not None:
            if not inspect_policy(item, ROOT):
                raise AgentError("Existing container isolation differs; no stop attempted")
            compose(ROOT, "stop", "--timeout", "10", "opencode", timeout=30)
    else:
        manifest = json.loads(read_private(ROOT / "manifest.json")) if ROOT.exists() else None
    item = container_state()
    result = {
        "docker_version": version,
        "state": item["state"] if item else "not_created",
        "container": NAME,
        "endpoint": f"http://127.0.0.1:{PORT}",
        "source_head": manifest.get("source_head") if manifest else None,
        "paid_access": None if deepseek_enabled(ROOT) else False,
        "provider_mode": "direct-deepseek" if deepseek_enabled(ROOT) else "offline",
        "budget_gateway": "not_required",
        "hard_budget_enforced": False,
        "provider_credentials_supplied": None if deepseek_enabled(ROOT) else False,
        "isolation_matches": inspect_policy(item, ROOT) if item else None,
    }
    if item is not None:
        names = list(item["networks"])
        internal = all(
            json.loads(docker("network", "inspect", name, "--format", "{{json .Internal}}")) is True
            for name in names
        )
        result["internal_network_only"] = bool(names) and internal
        if item["state"] == "running":
            for _ in range(20 if action == "opencode-up" else 1):
                try:
                    result["health"] = health(ROOT)
                except (OSError, ValueError, http.client.HTTPException) as exc:
                    result["health"] = {"healthy": False, "failure_type": type(exc).__name__}
                if result["health"]["healthy"]:
                    break
                if action == "opencode-up":
                    time.sleep(1)
        if (
            item["state"] == "running"
            and result["isolation_matches"]
            and not result.get("health", {}).get("healthy")
        ):
            result["loopback_health"] = result.get("health", {})
            try:
                network = json.loads(docker("network", "inspect", PROJECT + "_default"))[0]
                address = internal_address(item, network)
                result["internal_health"] = health(ROOT, address)
                if result["internal_health"]["healthy"]:
                    result["health"] = result["internal_health"]
                    result["published_endpoint"] = result["endpoint"]
                    result["endpoint"] = f"http://{address}:{PORT}"
                    result["api_route"] = "inspected-docker-internal-address"
            except (
                AgentError,
                OSError,
                ValueError,
                KeyError,
                TypeError,
                http.client.HTTPException,
            ):
                result["internal_health"] = {"healthy": False}
        if not result.get("health", {}).get("healthy") and manifest is not None:
            try:
                result["startup_diagnostics"] = startup_diagnostics(ROOT)
            except (AgentError, OSError, ValueError):
                result["startup_diagnostics"] = {"available": False}
    return result
