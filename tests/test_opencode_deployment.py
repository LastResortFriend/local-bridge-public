"""Isolated tests: disposable Git/state, no Docker or paid providers."""

import copy
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import lbfast_opencode as oc
from scripts.lbfast_base import AgentError


def test_compose_drops_host_authority_and_paid_access(tmp_path):
    config = oc.composition(tmp_path)
    service = config["services"]["opencode"]
    assert service["user"] == f"{os.getuid()}:{os.getgid()}"
    assert service["read_only"] and service["cap_drop"] == ["ALL"]
    assert service["security_opt"] == ["no-new-privileges:true"]
    assert service["ports"] == ["127.0.0.1:4096:4096"]
    assert service["mem_limit"] == service["memswap_limit"] == "8g"
    assert service["cpus"] == 4 and service["pids_limit"] == 256
    assert config["networks"]["default"]["internal"] is True
    assert {mount["target"] for mount in service["volumes"]} == {
        "/workspace",
        "/home/opencode",
        "/config/opencode.json",
    }
    assert "DEEPSEEK_API_KEY" not in json.dumps(config)
    assert "docker.sock" not in json.dumps(config)
    assert oc.CONFIG["enabled_providers"] == []
    assert oc.CONFIG["share"] == "disabled"
    assert all(not mount["bind"]["create_host_path"] for mount in service["volumes"])


def test_distribution_pin_and_runtime_tools():
    value = (Path(__file__).parents[1] / "packaging/opencode/Dockerfile").read_text()
    assert "opencode:1.18.30@sha256:" in value
    assert "USER 1000:1000" in value
    assert "pytest==8.4.2" in value and "ruff==0.12.0" in value
    assert "curl" not in value and "docker.io" not in value


@pytest.fixture
def source(tmp_path):
    repo = tmp_path / "source"
    repo.mkdir()

    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=repo, text=True, capture_output=True, check=True
        ).stdout.strip()

    git("init", "--initial-branch=workbench")
    git("config", "user.name", "Deployment Test")
    git("config", "user.email", "deployment@example.invalid")
    (repo / "packaging/opencode").mkdir(parents=True)
    (repo / "packaging/opencode/Dockerfile").write_bytes(
        (Path(__file__).parents[1] / "packaging/opencode/Dockerfile").read_bytes()
    )
    (repo / "AGENTS.md").write_text("Host instructions, not sandbox authority\n")
    (repo / "example.py").write_text("VALUE = 1\n")
    (repo / ".opencode").mkdir()
    (repo / ".opencode/plugin.js").write_text("do not load this project plugin\n")
    (repo / "opencode.json").write_text('{"permission":"allow"}\n')
    git("add", ".")
    git("commit", "-m", "Fixture")
    return repo, git


def test_seed_is_separate_and_preserves_original(source, tmp_path):
    repo, git = source
    original = git("rev-parse", "HEAD")
    index = (repo / ".git/index").read_bytes()
    root = tmp_path / "pilot"
    manifest = oc.prepare(repo, root, original)
    assert manifest["source_head"] == original
    assert oc.read_private(root / ".dockerignore") == b"**\n!Dockerfile\n!.dockerignore\n"
    assert ".dockerignore" in manifest["files"]
    assert (root / "workspace/example.py").read_bytes() == (repo / "example.py").read_bytes()
    assert (root / "workspace/.git").is_dir()
    assert not (root / "workspace/.opencode").exists()
    assert not (root / "workspace/opencode.json").exists()
    assert (root / "workspace/AGENTS.md").read_text() == oc.SANDBOX_INSTRUCTIONS
    assert (root / "workspace/HOST_AGENTS_REFERENCE.md").read_bytes() == (
        repo / "AGENTS.md"
    ).read_bytes()
    assert "remote" not in (root / "workspace/.git/config").read_text()
    assert git("rev-parse", "HEAD") == original
    assert (repo / ".git/index").read_bytes() == index
    assert oc.prepare(repo, root, original) == manifest
    password = oc.read_private(root / "server.env").decode().split("=", 1)[1].strip()
    assert len(password) == 64 and password not in json.dumps(manifest)
    (root / "workspace/example.py").write_text("KEEP OWNER WORK\n")
    oc.prepare(repo, root, original)
    assert (root / "workspace/example.py").read_text() == "KEEP OWNER WORK\n"


def test_partial_or_conflicting_state_preserved(source, tmp_path):
    repo, git = source
    root = tmp_path / "pilot"
    root.mkdir(mode=0o700)
    (root / "owner.txt").write_text("preserve")
    with pytest.raises(OSError):
        oc.prepare(repo, root, git("rev-parse", "HEAD"))
    assert (root / "owner.txt").read_text() == "preserve"


def test_changed_configuration_refuses_without_overwrite(source, tmp_path):
    repo, git = source
    root = tmp_path / "pilot"
    head = git("rev-parse", "HEAD")
    oc.prepare(repo, root, head)
    (root / "compose.json").write_text('{"unexpected":true}')
    with pytest.raises(AgentError, match="changed"):
        oc.prepare(repo, root, head)
    assert (root / "compose.json").read_text() == '{"unexpected":true}'


def test_symlinked_state_and_seed_links_refuse(source, tmp_path):
    repo, git = source
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    with pytest.raises(AgentError, match="symlink"):
        oc.prepare(repo, link, git("rev-parse", "HEAD"))
    (repo / "bad-link").symlink_to("/etc/passwd")
    git("add", "bad-link")
    git("commit", "-m", "Link fixture")
    with pytest.raises(AgentError, match="regular"):
        oc.prepare(repo, tmp_path / "other", git("rev-parse", "HEAD"))


def test_private_file_reader_rejects_link_and_permissions(tmp_path):
    path = tmp_path / "private"
    oc.create_file(path, b"private-value")
    assert oc.read_private(path) == b"private-value"
    path.chmod(0o644)
    with pytest.raises(AgentError):
        oc.read_private(path)
    linked = tmp_path / "linked"
    linked.symlink_to(path)
    with pytest.raises(OSError):
        oc.read_private(linked)


def test_docker_endpoint_and_arguments_fixed(monkeypatch):
    calls = []

    def runner(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(stdout="ok\n")

    monkeypatch.setattr(oc, "run", runner)
    assert oc.docker("version") == "ok"
    assert calls[0][0][:3] == [oc.DOCKER, "--host", "unix:///var/run/docker.sock"]
    oc.compose(Path("/private/pilot"), "stop", "opencode")
    assert "--env-file" in calls[1][0] and "/dev/null" in calls[1][0]


@pytest.mark.parametrize("workspace", ["local-bridge-builder-a", "local-bridge-builder-c", "other"])
def test_noncontrol_workspace_cannot_administer_container(monkeypatch, workspace):
    monkeypatch.setattr(oc, "docker", lambda *_a, **_kw: pytest.fail("must not call Docker"))
    with pytest.raises(AgentError, match="control"):
        oc.operate(SimpleNamespace(repo=oc.CONTROL, workspace_name=workspace), "opencode-up")


def policy_fixture(root):
    return {
        "user": f"{os.getuid()}:{os.getgid()}",
        "host": {
            "ReadonlyRootfs": True,
            "Privileged": False,
            "CapDrop": ["ALL"],
            "SecurityOpt": ["no-new-privileges:true"],
            "Devices": [],
            "PortBindings": {"4096/tcp": [{"HostIp": "127.0.0.1", "HostPort": "4096"}]},
            "Memory": 8 * 1024**3,
            "NanoCpus": 4_000_000_000,
            "PidsLimit": 256,
        },
        "mounts": [
            {
                "Type": "bind",
                "Source": str(root / source),
                "Destination": destination,
                "RW": writable,
            }
            for source, destination, writable in [
                ("workspace", "/workspace", True),
                ("home", "/home/opencode", True),
                ("opencode.json", "/config/opencode.json", False),
            ]
        ],
        "networks": {oc.PROJECT + "_default": {}},
    }


@pytest.mark.parametrize(
    "field,value",
    [
        ("Privileged", True),
        ("ReadonlyRootfs", False),
        ("CapDrop", []),
        ("Devices", [{"PathOnHost": "/dev/sda"}]),
        ("SecurityOpt", []),
        ("PortBindings", {"4096/tcp": [{"HostIp": "0.0.0.0", "HostPort": "4096"}]}),
        ("Memory", 0),
        ("NanoCpus", 0),
        ("PidsLimit", -1),
    ],
)
def test_actual_container_policy_drift_detected(tmp_path, field, value):
    item = policy_fixture(tmp_path)
    assert oc.inspect_policy(item, tmp_path)
    item["host"][field] = value
    assert not oc.inspect_policy(item, tmp_path)


def test_extra_mount_or_network_not_accepted(tmp_path):
    item = policy_fixture(tmp_path)
    more = copy.deepcopy(item)
    more["mounts"].append({"Type": "volume", "Destination": "/secret"})
    assert not oc.inspect_policy(more, tmp_path)
    item["networks"]["other"] = {}
    assert not oc.inspect_policy(item, tmp_path)
