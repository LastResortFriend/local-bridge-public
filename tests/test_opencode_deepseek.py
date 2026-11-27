"""Offline direct-provider setup tests, with all Docker/HTTPS effects mocked."""

import copy
import json
from types import SimpleNamespace

import pytest
from test_opencode_deployment import policy_fixture

from scripts import lbfast_opencode as oc
from scripts import lbfast_opencode_deepseek as ds
from scripts.lbfast_base import AgentError


def test_native_provider_config_no_key_or_bridge_client():
    value = ds.configuration()
    assert value["enabled_providers"] == ["deepseek"]
    assert value["model"] == value["small_model"] == "deepseek/deepseek-v4-pro"
    assert value["provider"]["deepseek"]["whitelist"] == list(ds.MODELS)
    assert value["provider"]["deepseek"]["options"] == {"baseURL": "https://api.deepseek.com/v1"}
    assert value["permission"] == oc.CONFIG["permission"]
    assert "apiKey" not in json.dumps(value)


def test_overlay_changes_only_network_and_config_mount(tmp_path):
    value = ds.overlay(tmp_path)
    service = value["services"]["opencode"]
    assert set(service) == {"networks", "environment", "volumes"}
    assert service["volumes"] == [
        {
            "type": "bind",
            "source": str(tmp_path / "deepseek.json"),
            "target": "/config/opencode.json",
            "read_only": True,
            "bind": {"create_host_path": False},
        }
    ]
    assert set(service["networks"]) == {"default", "egress"}
    assert value["networks"]["egress"]["internal"] is False
    assert oc.composition(tmp_path)["networks"]["default"]["internal"] is True


def test_stage_is_additive_idempotent_and_preserves_work(tmp_path):
    original = tmp_path / "owner-data"
    original.write_text("preserve")
    assert not ds.enabled(tmp_path)
    ds.stage(tmp_path)
    assert ds.enabled(tmp_path)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    ds.stage(tmp_path)
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before
    assert original.read_text() == "preserve"


def test_conflicts_refuse_before_creation(tmp_path):
    oc.create_file(tmp_path / "deepseek.json", b"owner configuration")
    with pytest.raises(AgentError, match="Conflicting"):
        ds.stage(tmp_path)
    assert not (tmp_path / "deepseek.ready").exists()
    assert not (tmp_path / "compose.deepseek.json").exists()


def test_incomplete_marker_refuses(tmp_path):
    oc.create_file(tmp_path / "deepseek.ready", ds.MARKER)
    with pytest.raises(OSError):
        ds.enabled(tmp_path)


def test_nonnetwork_isolation_still_required(tmp_path):
    item = policy_fixture(tmp_path)
    assert oc.inspect_policy(item, tmp_path, deepseek=False)
    assert not oc.inspect_policy(item, tmp_path, deepseek=True)
    item["networks"][oc.PROJECT + "_egress"] = {}
    item["mounts"][-1]["Source"] = str(tmp_path / "deepseek.json")
    assert oc.inspect_policy(item, tmp_path, deepseek=True)
    for field, value in [("Privileged", True), ("ReadonlyRootfs", False), ("CapDrop", [])]:
        changed = copy.deepcopy(item)
        changed["host"][field] = value
        assert not oc.inspect_policy(changed, tmp_path, deepseek=True)


def test_existing_sessions_block_before_restart(monkeypatch, tmp_path):
    item = policy_fixture(tmp_path)
    item.update(state="running", image="sha256:" + "a" * 64)
    monkeypatch.setattr(oc, "ROOT", tmp_path)
    monkeypatch.setattr(oc, "prepare", lambda *_args: {})
    monkeypatch.setattr(oc, "container_state", lambda: item)
    monkeypatch.setattr(oc, "docker", lambda *_args: item["image"])
    oc.create_file(tmp_path / "image-id", item["image"].encode())
    monkeypatch.setattr(ds, "command", lambda *_args: (0, '[{"id":"saved-session"}]'))
    monkeypatch.setattr(oc, "compose", lambda *_args, **_kwargs: pytest.fail("no restart"))
    target = SimpleNamespace(
        require_clean=lambda: None, require_branch=lambda: None, head=lambda: "b" * 40
    )
    with pytest.raises(AgentError, match="empty pilot"):
        ds.setup(target)
    assert not (tmp_path / "deepseek.ready").exists()


def test_fixed_probe_is_metadata_only(monkeypatch, capsys):
    import http.client
    from pathlib import Path

    calls = []

    class Response:
        status = 401

        def read(self, size):
            return b"error body never exported"

    class Connection:
        def __init__(self, host, **kwargs):
            assert host == "api.deepseek.com" and kwargs["context"].check_hostname

        def request(self, method, path, headers):
            calls.append((method, path, headers))

        def getresponse(self):
            return Response()

        def close(self):
            return None

    monkeypatch.setattr(http.client, "HTTPSConnection", Connection)
    monkeypatch.setattr(Path, "exists", lambda _self: False)
    exec(compile(ds.PROBE, "fixed-probe", "exec"), {})  # noqa: S102 - fixed source under mocked I/O
    value = json.loads(capsys.readouterr().out)
    assert calls == [("GET", "/models", {"Accept": "application/json"})]
    assert value["http_status"] == 401 and value["https_reachable"]
    assert not value["authenticated"] and not value["generation_requested"]
    assert "error body" not in json.dumps(value)
