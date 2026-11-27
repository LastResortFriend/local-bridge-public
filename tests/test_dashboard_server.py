import http.client
import json
import subprocess
import threading
import time

import pytest

from scripts import lbfast_dashboard as dashboard
from scripts.lbfast_dashboard import ASSETS, MAX_SNAPSHOT_BYTES, DashboardServer, RefreshWorkers


@pytest.fixture
def assets(tmp_path):
    directory = tmp_path / "dashboard"
    directory.mkdir()
    for name, _media in ASSETS.values():
        (directory / name).write_text("<!doctype html><title>Local Bridge</title>")
    return directory


@pytest.fixture
def server(assets):
    instance = DashboardServer(0, assets, lambda: {"schema_version": 1, "sources": {}})
    thread = threading.Thread(target=instance.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    try:
        yield instance
    finally:
        instance.shutdown()
        instance.server_close()
        thread.join(timeout=2)


def request(server, path="/", method="GET", headers=None):
    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=2)
    try:
        connection.request(method, path, headers=headers or {})
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        connection.close()


def test_fixed_assets_and_cached_snapshot_only(server):
    calls = []
    server.snapshot = lambda: calls.append(1) or {"schema_version": 1, "sources": {}}
    for path in ASSETS:
        status, headers, body = request(server, path)
        assert status == 200
        assert body.startswith(b"<!doctype html>")
        assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
        assert headers["X-Content-Type-Options"] == "nosniff"
        assert "Access-Control-Allow-Origin" not in headers
    assert calls == []
    status, headers, body = request(server, "/api/snapshot")
    assert status == 200
    assert json.loads(body)["schema_version"] == 1
    assert headers["Cache-Control"] == "no-store"
    assert calls == [1]
    assert server.server_address[0] == "127.0.0.1"


@pytest.mark.parametrize(
    "method", ["POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT"]
)
def test_unsupported_methods_cannot_call_snapshot(server, method):
    server.snapshot = lambda: pytest.fail("unsupported request reached snapshot")
    status, headers, _body = request(server, "/api/snapshot", method)
    assert status == 405
    assert headers["Allow"] == "GET, HEAD"


@pytest.mark.parametrize(
    "path", ["/.git/config", "/../AGENTS.md", "/%2e%2e/AGENTS.md", "/api/snapshot?run=write"]
)
def test_unlisted_paths_are_not_served(server, path):
    assert request(server, path)[0] == 404


@pytest.mark.parametrize(
    "headers",
    [
        {"Host": "evil.example"},
        {"Origin": "https://evil.example"},
        {"Sec-Fetch-Site": "cross-site"},
    ],
)
def test_cross_origin_or_unexpected_host_is_rejected(server, headers):
    assert request(server, "/api/snapshot", headers=headers)[0] == 403


def test_head_returns_headers_without_body(server):
    status, headers, body = request(server, "/api/snapshot", "HEAD")
    assert status == 200
    assert int(headers["Content-Length"]) > 0
    assert body == b""


@pytest.mark.parametrize("value", [{"bad": float("nan")}, {"large": "x" * MAX_SNAPSHOT_BYTES}])
def test_invalid_or_excessive_snapshot_is_unavailable(server, value):
    server.snapshot = lambda: value
    status, _headers, body = request(server, "/api/snapshot")
    assert status == 503
    assert len(body) < 200


def test_snapshot_exception_does_not_expose_details(server):
    def fail():
        raise ValueError("credential-value-that-must-not-leak")

    server.snapshot = fail
    status, _headers, body = request(server, "/api/snapshot")
    assert status == 503
    assert b"credential" not in body


def test_assets_cannot_be_symlinks(assets, tmp_path):
    index = assets / "index.html"
    index.unlink()
    outside = tmp_path / "secret"
    outside.write_text("private")
    index.symlink_to(outside)
    with pytest.raises(OSError):
        DashboardServer(0, assets, dict)


def test_slow_collection_does_not_block_http_or_duplicate_per_tab(server):
    started = threading.Event()
    release = threading.Event()
    calls = []

    class Collector:
        def refresh_local(self):
            calls.append("local")

        def refresh_github(self):
            calls.append("github")
            started.set()
            release.wait(timeout=3)

    workers = RefreshWorkers(Collector())
    workers.start()
    try:
        assert started.wait(timeout=1)
        before = time.monotonic()
        for _ in range(3):
            assert request(server, "/api/snapshot")[0] == 200
        assert time.monotonic() - before < 1
        assert calls.count("github") == 1
        assert calls.count("local") == 1
    finally:
        release.set()
        workers.close()


@pytest.fixture
def runtime_repo(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=repo, capture_output=True, text=True, check=True
        ).stdout.strip()

    git("init", "-b", "workbench")
    git("config", "user.name", "Dashboard Test")
    git("config", "user.email", "dashboard@example.invalid")
    (repo / "dashboard").mkdir()
    for name, _media in ASSETS.values():
        (repo / "dashboard" / name).write_text("original dashboard asset")
    (repo / "scripts").mkdir()
    (repo / "scripts/lbfast_dashboard.py").write_text("# original dashboard source\n")
    monkeypatch.setattr(
        dashboard,
        "WATCH_PATHS",
        (
            "scripts/lbfast_dashboard.py",
            *(f"dashboard/{name}" for name, _media in ASSETS.values()),
        ),
    )
    git("add", ".")
    git("commit", "-m", "initial")
    return repo, git


def runtime_for(repo):
    loaded = {
        route: ((repo / "dashboard" / name).read_bytes(), media)
        for route, (name, media) in ASSETS.items()
    }
    return dashboard.DashboardRuntime(repo, "workbench", loaded)


def test_committed_asset_update_reports_restart_needed_without_reloading(runtime_repo):
    repo, git = runtime_repo
    runtime = runtime_for(repo)
    original = runtime.snapshot()
    assert original["update_state"] == "unchanged"
    server = DashboardServer(0, repo / "dashboard", runtime.snapshot)
    try:
        (repo / "dashboard/index.html").write_text("updated dashboard asset")
        assert not runtime.refresh()
        assert runtime.snapshot()["update_state"] == "pending"
        git("add", ".")
        git("commit", "-m", "update dashboard")
        assert not runtime.refresh()
        refreshed = runtime.snapshot()
        assert refreshed["update_state"] == "restart_required"
        assert refreshed["startup_checkout_head"] == original["startup_checkout_head"]
        assert refreshed["observed_checkout_head"] == git("rev-parse", "HEAD")
        assert refreshed["observed_checkout_head"] != refreshed["startup_checkout_head"]
        assert refreshed["loaded_head"] is None
        assert refreshed["loaded_code_fingerprint"] == original["loaded_code_fingerprint"]
        # Observation does not restart the server or replace its loaded bundle.
        assert server.assets["/"][0] == b"original dashboard asset"
        assert (
            runtime_for(repo).snapshot()["loaded_code_fingerprint"]
            != refreshed["loaded_code_fingerprint"]
        )
    finally:
        server.server_close()


def test_document_only_commit_needs_no_dashboard_restart(runtime_repo):
    repo, git = runtime_repo
    runtime = runtime_for(repo)
    (repo / "README.md").write_text("documentation update")
    git("add", ".")
    git("commit", "-m", "docs")
    assert not runtime.refresh()
    assert not runtime.refresh()
    assert runtime.snapshot()["update_state"] == "unchanged"
    assert runtime.snapshot()["observed_checkout_head"] == git("rev-parse", "HEAD")


def test_active_write_marker_defers_committed_source_verdict(runtime_repo):
    repo, git = runtime_repo
    runtime = runtime_for(repo)
    (repo / "scripts/lbfast_dashboard.py").write_text("# changed dashboard source\n")
    git("add", ".")
    git("commit", "-m", "source update")
    assert not runtime.refresh()
    marker = repo / ".git" / dashboard.ACTIVE_MARKER
    marker.write_text("even a malformed active marker prevents stable source observation")
    assert not runtime.refresh()
    assert runtime.snapshot()["update_state"] == "pending"
    marker.unlink()
    assert not runtime.refresh()
    assert runtime.snapshot()["update_state"] == "restart_required"


def test_checkout_change_during_source_read_defers_verdict(runtime_repo, monkeypatch):
    repo, git = runtime_repo
    runtime = runtime_for(repo)
    fingerprint = runtime._source_fingerprint

    def changing_source(checkout):
        result = fingerprint(checkout)
        (repo / "dashboard/index.html").write_text("a concurrent source update")
        git("add", ".")
        git("commit", "-m", "concurrent update")
        return result

    monkeypatch.setattr(runtime, "_source_fingerprint", changing_source)
    assert not runtime.refresh()
    assert runtime.snapshot()["update_state"] == "pending"
    monkeypatch.setattr(runtime, "_source_fingerprint", fingerprint)
    assert not runtime.refresh()
    assert runtime.snapshot()["update_state"] == "restart_required"


def test_failed_observation_preserves_identity_without_leaking_exception(runtime_repo, monkeypatch):
    repo, _git = runtime_repo
    runtime = runtime_for(repo)
    initial = runtime.snapshot()

    def fail():
        raise dashboard.ObservationError("private credential must not escape")

    monkeypatch.setattr(runtime, "_checkout", fail)
    assert not runtime.refresh()
    snapshot = runtime.snapshot()
    assert snapshot["update_state"] == "unavailable"
    assert snapshot["observed_checkout_head"] == initial["observed_checkout_head"]
    assert "private credential" not in json.dumps(snapshot)
    snapshot["loaded_code_fingerprint"] = "modified by consumer"
    assert runtime.snapshot()["loaded_code_fingerprint"] == initial["loaded_code_fingerprint"]


def test_wrong_branch_and_source_symlink_do_not_reload(runtime_repo):
    repo, git = runtime_repo
    runtime = runtime_for(repo)
    git("checkout", "-b", "unexpected-branch")
    assert not runtime.refresh()
    assert runtime.snapshot()["update_state"] == "unavailable"
    git("checkout", "workbench")
    source = repo / "scripts/lbfast_dashboard.py"
    source.unlink()
    source.symlink_to(repo / "dashboard/index.html")
    git("add", ".")
    git("commit", "-m", "symlink is not a runtime source")
    assert not runtime.refresh()
    assert runtime.snapshot()["update_state"] == "unavailable"


def test_assume_unchanged_disk_edit_does_not_claim_a_committed_update(runtime_repo):
    repo, git = runtime_repo
    runtime = runtime_for(repo)
    original = runtime.snapshot()
    git("update-index", "--assume-unchanged", "scripts/lbfast_dashboard.py")
    (repo / "scripts/lbfast_dashboard.py").write_text("# uncommitted source\n")
    assert git("status", "--porcelain") == ""
    assert not runtime.refresh()
    snapshot = runtime.snapshot()
    assert snapshot["update_state"] == "unchanged"
    assert snapshot["observed_checkout_head"] == original["startup_checkout_head"]
    assert snapshot["loaded_head"] is None
    assert snapshot["loaded_code_fingerprint"] == original["loaded_code_fingerprint"]


def test_runtime_observation_stays_off_the_http_request_path(server):
    entered = threading.Event()
    release = threading.Event()

    class Collector:
        def refresh_local(self):
            pass

        def refresh_github(self):
            pass

    def blocked_runtime():
        entered.set()
        release.wait(timeout=3)

    workers = RefreshWorkers(Collector(), blocked_runtime)
    workers.start()
    try:
        assert entered.wait(timeout=1)
        before = time.monotonic()
        assert request(server, "/api/snapshot")[0] == 200
        assert time.monotonic() - before < 1
    finally:
        release.set()
        workers.close()
