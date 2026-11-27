"""Pro-default migration and safe live-config projection; all network/Docker mocked."""

import json

import pytest
from test_opencode_deployment import policy_fixture

from scripts import lbfast_opencode as oc
from scripts import lbfast_opencode_deepseek as ds
from scripts.lbfast_base import AgentError

PRO = "deepseek/deepseek-v4-pro"
FLASH = "deepseek/deepseek-v4-flash"


def observation(model=PRO, idle=True):
    return {"model": model, "small_model": model, "sessions_idle": idle}


@pytest.fixture
def legacy(tmp_path, monkeypatch):
    ds.stage(tmp_path)
    original = oc.document(ds.original_flash_configuration())
    (tmp_path / "deepseek.json").write_bytes(original)
    for name in ("workspace", "home"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "keep").write_text("owner data")
    oc.create_file(tmp_path / "server.env", b"OPENCODE_SERVER_PASSWORD=" + b"a" * 64 + b"\n")
    calls = []
    live = observation(FLASH)
    item = policy_fixture(tmp_path)
    item["networks"][oc.PROJECT + "_egress"] = {}
    item["mounts"][-1]["Source"] = str(tmp_path / "deepseek.json")
    item["state"] = "running"

    def compose(root, *args, **kwargs):
        calls.append(args)
        if args[0] == "up":
            live.update(observation())
        return ""

    monkeypatch.setattr(oc, "compose", compose)
    monkeypatch.setattr(oc, "container_state", lambda: item)
    monkeypatch.setattr(ds, "server_defaults", lambda: live.copy())
    return tmp_path, original, calls, live


def test_exact_forward_change_preserves_credentials_and_data(legacy):
    root, original, calls, _live = legacy
    password = oc.read_private(root / "server.env")
    assert ds.enabled(root)
    result = ds.apply_pro_default(root)
    assert result["model"] == result["small_model"] == PRO
    assert result["credentials_changed"] is False
    assert oc.read_private(root / "deepseek.json") == oc.document(ds.configuration())
    assert oc.read_private(root / "deepseek.flash-default.json") == original
    assert oc.read_private(root / "server.env") == password
    assert (root / "workspace/keep").read_text() == "owner data"
    assert (root / "home/keep").read_text() == "owner data"
    assert len(calls) == 2 and "--no-build" in calls[-1]
    assert ds.apply_pro_default(root)["container_recreated"] is False
    assert len(calls) == 2


def test_active_session_blocks_before_config_mutation(legacy):
    root, original, calls, live = legacy
    live["sessions_idle"] = False
    with pytest.raises(AgentError, match="active sessions"):
        ds.apply_pro_default(root)
    assert oc.read_private(root / "deepseek.json") == original
    assert not (root / "deepseek.flash-default.json").exists()
    assert calls == []


def test_unrecognized_owner_config_is_not_overwritten(legacy):
    root, _original, calls, _live = legacy
    (root / "deepseek.json").write_text('{"owner":"config"}')
    with pytest.raises(AgentError, match="configuration changed"):
        ds.apply_pro_default(root)
    assert (root / "deepseek.json").read_text() == '{"owner":"config"}'
    assert calls == []


def test_saved_pro_but_old_running_config_finishes_restart(legacy):
    root, _original, calls, _live = legacy
    (root / "deepseek.json").write_bytes(oc.document(ds.configuration()))
    assert ds.apply_pro_default(root)["container_recreated"]
    assert len(calls) == 2


def test_conflicting_backup_preserves_configuration(legacy):
    root, original, _calls, _live = legacy
    oc.create_file(root / "deepseek.flash-default.json", b"unrelated data")
    with pytest.raises(AgentError, match="conflict"):
        ds.apply_pro_default(root)
    assert oc.read_private(root / "deepseek.json") == original


def test_interrupted_replace_preserves_original_for_reconciliation(legacy, monkeypatch):
    root, original, calls, _live = legacy

    def refuse(*_args):
        raise OSError("fixture replacement failure")

    monkeypatch.setattr(ds.os, "replace", refuse)
    with pytest.raises(OSError):
        ds.apply_pro_default(root)
    assert oc.read_private(root / "deepseek.json") == original
    assert oc.read_private(root / "deepseek.flash-default.json") == original
    assert all(args[0] != "up" for args in calls)


@pytest.mark.parametrize(
    "activity,idle",
    [
        ({}, True),
        ({"session": {"type": "idle"}}, True),
        ({"session": {"type": "busy"}}, False),
        ({"session": {"type": "retry"}}, False),
        ({"session": None}, False),
    ],
)
def test_upstream_metadata_projection_omits_auth_and_private_fields(
    tmp_path, monkeypatch, activity, idle
):
    oc.create_file(tmp_path / "server.env", b"OPENCODE_SERVER_PASSWORD=" + b"a" * 64 + b"\n")
    monkeypatch.setattr(oc, "ROOT", tmp_path)
    replies = [activity, {"model": PRO, "small_model": PRO, "apiKey": "private-test-value"}]
    calls = []

    class Response:
        status = 200

        def read(self, size):
            return json.dumps(replies.pop(0)).encode()

    class Connection:
        def __init__(self, host, port, **kwargs):
            assert host == "127.0.0.1" and port == 4096

        def request(self, method, path, headers):
            assert method == "GET"
            calls.append(path)

        def getresponse(self):
            return Response()

        def close(self):
            return None

    monkeypatch.setattr(ds.http.client, "HTTPConnection", Connection)
    value = ds.server_defaults()
    assert value == observation(PRO, idle)
    assert "private" not in json.dumps(value) and "a" * 64 not in json.dumps(value)
    assert calls == ["/session/status?directory=%2Fworkspace", "/config?directory=%2Fworkspace"]
