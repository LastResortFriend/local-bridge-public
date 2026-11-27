"""Strict HTTP prompt route with mocked delivery; no real paid calls."""

import http.client
import json
import threading

import pytest
from test_prompt_console import console, submission


@pytest.fixture
def http_console(tmp_path):
    from scripts.lbfast_dashboard import ASSETS, DashboardServer

    assets = tmp_path / "assets"
    assets.mkdir()
    for name, _ in ASSETS.values():
        (assets / name).write_text("<!doctype html><title>Console</title>")
    instance = DashboardServer(0, assets, dict)
    instance.console, adapter = console()
    thread = threading.Thread(target=instance.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    try:
        yield instance, adapter
    finally:
        instance.shutdown()
        instance.server_close()
        thread.join(timeout=2)


def request(instance, method="GET", path="/api/prompts", headers=None, value=None):
    client = http.client.HTTPConnection("127.0.0.1", instance.server_port, timeout=2)
    try:
        client.request(
            method,
            path,
            body=json.dumps(value) if value is not None else None,
            headers=headers or {},
        )
        response = client.getresponse()
        return response.status, response.read(), dict(response.getheaders())
    finally:
        client.close()


def test_http_token_origin_and_narrow_post_route(http_console):
    instance, adapter = http_console
    code, body, headers = request(instance)
    assert code == 200 and "Access-Control-Allow-Origin" not in headers
    token = json.loads(body)["csrf"]
    good = {
        "Origin": f"http://127.0.0.1:{instance.server_port}",
        "X-Local-Bridge-CSRF": token,
        "Content-Type": "application/json",
    }
    assert request(instance, "POST", headers=good, value=submission())[0] == 202
    assert adapter.posts == []
    assert request(instance, "POST", headers=good, value=submission())[0] == 202
    assert len(instance.console.snapshot()["requests"]) == 1
    for field, invalid in [
        ("Origin", "https://evil.example"),
        ("X-Local-Bridge-CSRF", "bad"),
        ("Origin", "null"),
    ]:
        assert (
            request(instance, "POST", headers={**good, field: invalid}, value=submission())[0]
            == 403
        )
    for absent in ("Origin", "X-Local-Bridge-CSRF"):
        assert (
            request(
                instance,
                "POST",
                headers={k: v for k, v in good.items() if k != absent},
                value=submission(),
            )[0]
            == 403
        )
    assert request(instance, "POST", "/api/snapshot", good, submission())[0] == 405
    assert (
        request(
            instance, "POST", headers={**good, "Content-Type": "text/plain"}, value=submission()
        )[0]
        == 400
    )
    assert request(instance, "GET", "/console")[0] == 200


def test_expired_token_and_get_never_replay(http_console):
    instance, adapter = http_console
    old = instance.console.token
    instance.console.token = "a" * 43
    headers = {
        "Origin": f"http://127.0.0.1:{instance.server_port}",
        "X-Local-Bridge-CSRF": old,
        "Content-Type": "application/json",
    }
    assert request(instance, "POST", headers=headers, value=submission())[0] == 403
    for _ in range(5):
        assert request(instance)[0] == 200
    assert not adapter.posts
