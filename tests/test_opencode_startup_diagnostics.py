"""Startup diagnostics cannot disclose authentication or query another container."""

from types import SimpleNamespace

from scripts import lbfast_opencode as oc


def test_fixed_logs_redact_known_password_before_clipping(tmp_path, monkeypatch):
    password = "a" * 64
    oc.create_file(
        tmp_path / "server.env", ("OPENCODE_SERVER_PASSWORD=" + password + "\n").encode()
    )
    calls = []

    def execute(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(
            stdout="startup " + password, stderr="x" * 4500 + password, returncode=0
        )

    monkeypatch.setattr(oc, "run", execute)
    result = oc.startup_diagnostics(tmp_path)
    assert result["available"] and result["truncated"]
    assert len(result["tail"]) <= 4000 and password not in result["tail"]
    assert "[REDACTED]" in result["tail"]
    assert calls[0][0] == [
        oc.DOCKER,
        "--host",
        "unix:///var/run/docker.sock",
        "logs",
        "--tail",
        "60",
        oc.NAME,
    ]
    assert calls[0][1] == {"timeout": 10, "check": False}


def test_invalid_authentication_file_never_fetches_logs(tmp_path, monkeypatch):
    oc.create_file(tmp_path / "server.env", b"invalid\n")
    calls = []
    monkeypatch.setattr(oc, "run", lambda *args, **kwargs: calls.append(1))
    assert oc.startup_diagnostics(tmp_path) == {"available": False}
    assert calls == []
