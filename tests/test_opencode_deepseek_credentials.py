"""Credential-safe metadata and additive setup regressions, entirely offline."""

import http.client
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_opencode_deployment import policy_fixture

from scripts import lbfast_opencode as oc
from scripts import lbfast_opencode_deepseek as ds


def test_probe_authenticates_without_exporting_key_or_response_body(monkeypatch, capsys):
    secret = "fixture-key-never-exported"
    calls = []

    class Response:
        status = 200

        def read(self, size):
            return json.dumps(
                {"data": [{"id": name} for name in ds.MODELS], "untrusted_field": secret}
            ).encode()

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
    monkeypatch.setattr(Path, "exists", lambda _self: True)
    monkeypatch.setattr(
        Path, "read_text", lambda _self: json.dumps({"deepseek": {"type": "api", "key": secret}})
    )
    exec(compile(ds.PROBE, "fixed-probe", "exec"), {})  # noqa: S102 - fixed source, mocked I/O
    output = capsys.readouterr().out
    value = json.loads(output)
    assert value["authenticated"] and value["credentials_present"]
    assert value["available_models"] == list(ds.MODELS)
    assert not value["generation_requested"] and secret not in output
    assert calls == [
        ("GET", "/models", {"Accept": "application/json", "Authorization": "Bearer " + secret})
    ]


@pytest.mark.parametrize("empty_output", ["", "[]", "\n"])
def test_setup_reuses_bound_data_and_second_call_does_not_recreate(
    monkeypatch, tmp_path, empty_output
):
    item = policy_fixture(tmp_path)
    item.update(state="running", image="sha256:" + "a" * 64)
    for name in ("workspace", "home"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "keep").write_text("owner data")
    oc.create_file(tmp_path / "image-id", item["image"].encode())
    monkeypatch.setattr(oc, "ROOT", tmp_path)
    monkeypatch.setattr(oc, "prepare", lambda *_args: {})
    monkeypatch.setattr(oc, "container_state", lambda: item)
    monkeypatch.setattr(oc, "docker", lambda *_args: item["image"])
    monkeypatch.setattr(ds, "command", lambda *_args: (0, empty_output))
    monkeypatch.setattr(
        ds,
        "server_defaults",
        lambda: {
            "model": ds.configuration()["model"],
            "small_model": ds.configuration()["small_model"],
            "sessions_idle": True,
        },
    )
    calls = []

    def compose(root, *args, **kwargs):
        calls.append(args)
        if args[0] == "up":
            item["networks"][oc.PROJECT + "_egress"] = {}
            item["mounts"][-1]["Source"] = str(root / "deepseek.json")
        return ""

    monkeypatch.setattr(oc, "compose", compose)
    target = SimpleNamespace(
        require_clean=lambda: None, require_branch=lambda: None, head=lambda: "b" * 40
    )
    assert ds.setup(target)["container_recreated"]
    assert ds.setup(target)["container_recreated"] is False
    assert len(calls) == 2 and calls[0] == ("config", "--quiet")
    assert "--no-build" in calls[1] and "--force-recreate" in calls[1]
    assert (tmp_path / "workspace/keep").read_text() == "owner data"
    assert (tmp_path / "home/keep").read_text() == "owner data"


def test_provider_logs_are_not_exported(tmp_path):
    ds.stage(tmp_path)
    assert oc.startup_diagnostics(tmp_path) == {
        "available": False,
        "reason": "provider_mode_logs_withheld",
    }
