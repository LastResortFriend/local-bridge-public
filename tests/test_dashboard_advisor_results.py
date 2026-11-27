"""Only safe, correctly attributed advisor metadata reaches browser snapshots."""

import json

import pytest

from scripts.lbfast_dashboard_github import project_result


def project(**fields):
    body = "LBFAST RESULT\n```json\n" + json.dumps({"ok": True, "issue": 1, **fields}) + "\n```\n"
    return project_result(body, 1)


def test_credential_presence_is_historical_daemon_evidence_only():
    result, invalid = project(
        operation="advisor-status",
        credential_present=True,
        credential="PRIVATE-CREDENTIAL",
        raw_body="PRIVATE-PROVIDER-BODY",
    )
    assert not invalid and result["credential_present"] is True
    assert "PRIVATE" not in json.dumps(result)
    assert "credential_present" not in project(operation="status", credential_present=True)[0]
    assert project(operation="advisor-status", credential_present="true") == (None, True)


@pytest.mark.parametrize(
    "kind",
    [
        "network_timeout",
        "network_deadline",
        "network_connect_timeout",
        "network_send_timeout",
        "network_headers_timeout",
        "network_body_timeout",
        "network_error",
        "response_invalid",
        "response_too_large",
        "response_encoding",
        "response_protocol",
        "worker_error",
        "http_error",
    ],
)
def test_safe_provider_failure_category_is_preserved(kind):
    result, invalid = project(operation="consult", ok=False, outcome="unknown", error_kind=kind)
    assert not invalid and result["error_kind"] == kind
    assert result["ok"] is False and result["outcome"] == "unknown"


@pytest.mark.parametrize("invalid_kind", ["PRIVATE-EXCEPTION", None, [], {}])
def test_arbitrary_failure_details_do_not_enter_category(invalid_kind):
    assert project(operation="consult", error_kind=invalid_kind) == (None, True)


def test_published_unknown_consultation_is_not_a_known_failure(tmp_path, monkeypatch):
    from scripts.lbfast_dashboard_github import GitHubReader

    reader = GitHubReader(tmp_path, "example-owner/local-bridge", "workbench")
    row = {
        "number": 758,
        "title": "LBFAST Pro",
        "state": "closed",
        "comments": 1,
        "updated_at": "2026-09-09T01:31:00Z",
        "request": {"op": "consult", "workspace": "local-bridge"},
    }
    response = {
        "ok": False,
        "issue": 758,
        "operation": "consult",
        "outcome": "unknown",
        "accounted_usd": "0.132841",
        "usage_complete": False,
    }

    def get(endpoint, _query=None):
        if endpoint.startswith("issues?"):
            items = [row] if "state=closed" in endpoint else []
            return {"count": len(items), "items": items}
        return {
            "count": 1,
            "items": [
                {
                    "body": "LBFAST RESULT\n```json\n" + json.dumps(response) + "\n```\n",
                    "body_truncated": False,
                }
            ],
        }

    monkeypatch.setattr(reader, "get", get)
    value, partial = reader.commands()
    assert not partial
    assert value["items"][0]["status"] == "unknown"
    assert value["items"][0]["result"]["accounted_usd"] == "0.132841"
