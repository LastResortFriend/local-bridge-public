"""Larger history and receipts preserve bounded, truthful dashboard evidence."""

import json
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from scripts import lbfast_dashboard_github as github
from scripts.lbfast_github import MAX_RESULT_BYTES, result_body

REPO = "example-owner/local-bridge"
BRANCH = "workbench"


def comment_body(text):
    return result_body({"ok": True, "issue": 1, "operation": "consult", "text": text})


def project_comments(comments):
    jq = shutil.which("jq")
    if jq is None:
        pytest.skip("jq is needed to execute the bounded GitHub projection fixture")
    result = subprocess.run(
        [jq, "-c", github.COMMAND_COMMENT_QUERY],
        input=json.dumps(comments),
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    return result.stdout, json.loads(result.stdout)


@pytest.mark.parametrize(
    "answer", ["x" * 48000, "\U0001f680" * 4000, "\x01" * 8000], ids=["ascii", "unicode", "control"]
)
def test_expanded_receipt_reaches_safe_projection_without_provider_text(answer):
    body = comment_body(answer)
    assert 32 * 1024 < len(body.encode()) <= MAX_RESULT_BYTES
    result, invalid = github.project_result(body, 1)
    assert not invalid and result["ok"] is True
    assert result["operation"] == "consult"
    assert "text" not in result and not result.get("result_truncated")
    assert len(json.dumps(result).encode()) < 100


def test_full_comment_size_boundary_is_shared_with_transport():
    prefix = 'LBFAST RESULT\n```json\n{"ok":true,"issue":1,"ignored":"'
    suffix = '"}\n```\n'
    body = prefix + "x" * (MAX_RESULT_BYTES - len(prefix) - len(suffix)) + suffix
    assert len(body.encode()) == MAX_RESULT_BYTES
    assert github.project_result(body, 1) == ({"ok": True, "issue": 1}, False)
    assert github.project_result(body + "\n", 1) == (None, True)


def test_latest_result_projection_avoids_full_page_output_overflow(tmp_path, monkeypatch):
    body = comment_body("x" * 48000)
    comments = [{"body": body, "created_at": "2026-09-09T00:00:00Z"} for _ in range(100)]
    assert len(json.dumps(comments).encode()) > 1024 * 1024
    encoded, response = project_comments(comments)
    assert response["count"] == 100 and len(response["items"]) == 1
    assert len(encoded.encode()) < 2 * MAX_RESULT_BYTES
    reader = github.GitHubReader(tmp_path, REPO, BRANCH)
    monkeypatch.setattr(reader, "get", lambda *_args: response)
    detail = reader.details({"number": 1, "comments": 100})
    assert detail["result"]["ok"] is True and not detail["partial"]
    assert "text" not in detail["result"]


@pytest.mark.parametrize("oversized", [False, True], ids=["unicode-valid", "unicode-oversized"])
def test_installed_gh_comment_projection_uses_only_offline_loopback(tmp_path, oversized):
    gh = shutil.which("gh")
    if gh is None:
        pytest.skip("Installed gh is needed to verify its embedded jq engine offline")
    latest = "LBFAST RESULT " + "界" * 30000 if oversized else comment_body("\U0001f680" * 4000)
    payload = json.dumps(
        [
            {"body": comment_body("earlier success")},
            {"body": "Unrelated " + "界" * 65536},
            {"body": latest},
        ]
    ).encode()
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.path, self.headers.get("Authorization")))
            if self.path != "/comments":
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    config = tmp_path / "isolated-gh"
    config.mkdir()
    try:
        result = subprocess.run(
            [
                gh,
                "api",
                "--method",
                "GET",
                f"http://127.0.0.1:{server.server_port}/comments",
                "--jq",
                github.COMMAND_COMMENT_QUERY,
            ],
            cwd=tmp_path,
            # Deliberately do not inherit real credentials, host settings or proxies.
            env={
                "PATH": os.defpath,
                "GH_TOKEN": "offline-test-token",
                "GITHUB_TOKEN": "offline-test-token",
                "GH_CONFIG_DIR": str(config),
                "GH_PROMPT_DISABLED": "1",
                "GH_NO_UPDATE_NOTIFIER": "1",
                "GH_NO_EXTENSION_UPDATE_NOTIFIER": "1",
                "NO_PROXY": "127.0.0.1",
                "no_proxy": "127.0.0.1",
            },
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
    assert not thread.is_alive()
    assert result.returncode == 0, result.stderr
    assert requests and all(path == "/comments" for path, _auth in requests)
    assert all(
        auth in (None, "token offline-test-token", "Bearer offline-test-token")
        for _path, auth in requests
    )
    assert len(result.stdout.encode()) < 2 * MAX_RESULT_BYTES
    response = json.loads(result.stdout)
    assert response["count"] == 3 and len(response["items"]) == 1
    item = response["items"][0]
    assert item["body_truncated"] is oversized
    projected, malformed = github.project_result(item["body"], 1)
    assert malformed is oversized
    if not oversized:
        assert projected["ok"] is True and "text" not in projected


@pytest.mark.parametrize(
    "latest",
    ["LBFAST RESULT malformed", "LBFAST RESULT " + "界" * 30000],
    ids=["malformed", "oversized"],
)
def test_malformed_latest_result_overrides_success_after_projection(tmp_path, monkeypatch, latest):
    comments = [
        {"body": comment_body("prior success")},
        {"body": latest},
        {"body": "Unrelated later discussion " + "界" * 65536},
    ]
    encoded, response = project_comments(comments)
    assert response["count"] == 3 and len(encoded.encode()) < 1000
    reader = github.GitHubReader(tmp_path, REPO, BRANCH)
    monkeypatch.setattr(reader, "get", lambda *_args: response)
    detail = reader.details({"number": 1, "comments": 3})
    assert detail["result"] is None and detail["malformed"]
    assert not detail["retry"]


def test_unrelated_comments_preserve_count_without_becoming_missing_results(tmp_path, monkeypatch):
    _, response = project_comments([{"body": "Discussion only"} for _ in range(100)])
    assert response == {"count": 100, "items": []}
    reader = github.GitHubReader(tmp_path, REPO, BRANCH)
    monkeypatch.setattr(reader, "get", lambda *_args: response)
    assert reader.details({"number": 1, "comments": 100}) == {
        "result": None,
        "result_at": None,
        "partial": False,
        "malformed": False,
        "retry": False,
        "error": None,
    }


@pytest.mark.parametrize(
    "response",
    [
        [],
        {"count": True, "items": []},
        {"count": 101, "items": []},
        {"count": 0, "items": [{"body": "LBFAST RESULT", "body_truncated": False}]},
        {"count": 1, "items": [{"body": "unrelated", "body_truncated": False}]},
        {"count": 1, "items": [{"body": "LBFAST RESULT", "body_truncated": "false"}]},
    ],
)
def test_invalid_comment_projection_does_not_become_queued(tmp_path, monkeypatch, response):
    reader = github.GitHubReader(tmp_path, REPO, BRANCH)
    monkeypatch.setattr(reader, "get", lambda *_args: response)
    with pytest.raises(github.ObservationError):
        reader.details({"number": 1, "comments": 1})


def test_four_hundred_command_window_retains_history_and_fair_detail_budget(tmp_path, monkeypatch):
    reader = github.GitHubReader(tmp_path, REPO, BRANCH)
    listing_calls, detail_calls = [], []

    def get(endpoint, _query=None):
        if endpoint.startswith("issues?"):
            listing_calls.append(endpoint)
            state = "open" if "state=open" in endpoint else "closed"
            page = int(endpoint.rsplit("page=", 1)[1])
            start = (page - 1) * 100 + (0 if state == "open" else 200)
            items = [
                {
                    "number": number,
                    "title": f"LBFAST retained {number}",
                    "state": state,
                    "updated_at": "2026-09-09T00:00:00Z",
                    "comments": 1,
                    "request": {"op": "test", "workspace": "local-bridge"},
                }
                for number in range(start + 1, start + 101)
            ]
            return {"count": 100, "items": items}
        number = int(endpoint.split("/")[1])
        detail_calls.append(number)
        return {
            "count": 1,
            "items": [
                {"body": result_body({"ok": True, "issue": number}), "body_truncated": False}
            ],
        }

    monkeypatch.setattr(reader, "get", get)
    for iteration in range(20):
        prior_reads = len(detail_calls)
        window, partial = reader.commands()
        assert partial  # Full final list pages can omit older remote history.
        assert len(detail_calls) - prior_reads <= 20
        assert len(window["items"]) == 400 and window["omitted_closed"] == 0
        assert len(json.dumps(window).encode()) <= 1024 * 1024
        if iteration == 0:
            assert sum(item["partial"] for item in window["items"]) == 380
    assert set(detail_calls) == set(range(1, 401)) and len(detail_calls) == 400
    assert all(item["status"] == "succeeded" for item in window["items"])
    assert len(listing_calls) == 80
    assert all("per_page=100" in endpoint for endpoint in listing_calls)
    assert sum("state=closed" in endpoint for endpoint in listing_calls) == 40
