"""Native HTTP stays separate from ordinary prompts; no network effects."""

from test_prompt_console import console, submission
from test_prompt_console_http import (
    http_console as http_console,  # noqa: PLC0414 - pytest fixture re-export
)
from test_prompt_console_http import request


def test_native_route_requires_its_own_session_and_outbox(http_console):
    server, ordinary_adapter = http_console
    server.inspection, native_adapter = console()
    token = server.inspection.token
    headers = {
        "Origin": f"http://127.0.0.1:{server.server_port}",
        "X-Local-Bridge-CSRF": token,
        "Content-Type": "application/json",
    }
    assert request(server, "POST", "/api/inspections", headers, submission())[0] == 202
    assert len(server.inspection.snapshot()["requests"]) == 1
    assert server.console.snapshot()["requests"] == []
    assert native_adapter.posts == ordinary_adapter.posts == []
    assert request(server, "POST", "/api/inspections", headers, submission())[0] == 202
    assert len(server.inspection.snapshot()["requests"]) == 1
    assert request(server, "POST", "/api/prompts", headers, submission())[0] == 403
    headers["X-Local-Bridge-CSRF"] = server.console.token
    assert request(server, "POST", "/api/inspections", headers, submission())[0] == 403
    headers["X-Local-Bridge-CSRF"] = token
    headers["Origin"] = "https://unrelated.invalid"
    assert request(server, "POST", "/api/inspections", headers, submission())[0] == 403


def test_native_unavailable_does_not_disable_ordinary_console(http_console):
    server, adapter = http_console
    assert request(server, "GET", "/api/inspections")[0] == 503
    assert request(server, "GET", "/api/prompts")[0] == 200
    assert request(server, "POST", "/api/inspections", {}, submission())[0] == 503
    assert adapter.posts == []


def test_get_and_head_never_start_an_inspection(http_console):
    server, ordinary = http_console
    server.inspection, native = console()
    for method in ("GET", "HEAD"):
        assert request(server, method, "/api/inspections")[0] == 200
    assert request(server, "POST", "/api/inspections?op=write", {}, submission())[0] == 405
    assert native.posts == ordinary.posts == []
    assert server.inspection.snapshot()["requests"] == []
