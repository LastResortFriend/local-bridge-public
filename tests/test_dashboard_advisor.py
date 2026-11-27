"""Advisor visibility is a bounded observation, never another paid-call path."""

from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path

import pytest

from scripts import lbfast_dashboard_data as data


@pytest.fixture
def collector(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / ".git").mkdir()
    config = Path(__file__).resolve().parents[1] / "tests/fixtures/advisors-enabled.json"
    (tmp_path / "config/advisors.json").write_bytes(config.read_bytes())
    return data.DashboardCollector(tmp_path, "example-owner/local-bridge", "test")


def ledger(collector, *, day=None, **fields):
    value = {
        "version": 1,
        "day": day or dt.datetime.now(dt.UTC).date().isoformat(),
        "calls": 2,
        "accounted_usd": "0.14",
        "runs": {},
        "receipts": {},
        **fields,
    }
    (collector.repo / ".git" / data.ADVISOR_STATE_NAME).write_text(json.dumps(value))
    return value


def snapshot(collector):
    assert collector._collect("advisor", collector._advisor)
    return collector.snapshot()["sources"]["advisor"]


def test_advisor_observation_matches_config_and_ledger_without_reading_a_key_or_writing(
    collector, monkeypatch
):
    ledger(collector)
    before = {path: path.read_bytes() for path in collector.repo.rglob("*") if path.is_file()}

    def forbidden(*_args, **_kwargs):
        pytest.fail("A dashboard observation must not sync or call an advisor")

    monkeypatch.setattr(os, "fsync", forbidden)
    monkeypatch.setattr("scripts.lbfast_advisor.load_api_key", forbidden)
    monkeypatch.setattr("scripts.lbfast_advisor.fixed_https_transport", forbidden)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "must-not-trust-the-dashboard-environment")
    result = snapshot(collector)
    value = result["data"]
    assert result["state"] == "fresh" and not result["partial"]
    assert value["config_state"] == value["accounting_state"] == "fresh"
    assert value["enabled"] is True
    assert {profile["name"] for profile in value["profiles"]} == {"flash", "pro"}
    assert value["limits"]["max_calls_per_day"] == 400
    assert value["day_calls"] == 2 and value["day_accounted_usd"] == "0.14"
    assert value["accounting_clock_ok"] is True
    assert value["credential_present"] is None
    assert "must-not-trust" not in json.dumps(result)
    assert {path: path.read_bytes() for path in before} == before


def test_absent_accounting_is_initial_empty_state_but_absent_config_is_unknown(collector):
    result = snapshot(collector)
    assert result["data"]["day_calls"] == 0
    assert result["data"]["day_accounted_usd"] == "0"
    assert not (collector.repo / ".git" / data.ADVISOR_STATE_NAME).exists()
    (collector.repo / "config/advisors.json").unlink()
    unknown = data.DashboardCollector(collector.repo, "example-owner/local-bridge", "test")
    result = snapshot(unknown)
    assert result["partial"]
    assert result["data"]["enabled"] is None
    assert result["data"]["config_state"] == "unavailable"
    assert result["data"]["accounting_state"] == "fresh"


@pytest.mark.parametrize("invalid", [None, [], {}, {"version": 1}])
def test_malformed_accounting_never_becomes_zero_or_disabled(collector, invalid):
    (collector.repo / ".git" / data.ADVISOR_STATE_NAME).write_text(json.dumps(invalid))
    result = snapshot(collector)
    assert result["partial"]
    assert result["data"]["enabled"] is True
    assert result["data"]["accounting_state"] == "unavailable"
    assert result["data"]["day_calls"] is None
    assert result["data"]["pending_outcomes"] is None


def test_partial_failure_preserves_only_last_good_component_with_original_time(
    collector, monkeypatch
):
    ledger(collector)
    monkeypatch.setattr(data.time, "time", lambda: 100)
    first = snapshot(collector)["data"]
    (collector.repo / ".git" / data.ADVISOR_STATE_NAME).write_text("invalid")
    path = collector.repo / "config/advisors.json"
    config = json.loads(path.read_text())
    config["enabled"] = False
    path.write_text(json.dumps(config))
    monkeypatch.setattr(data.time, "time", lambda: 110)
    second = snapshot(collector)
    assert second["partial"]
    assert second["data"]["enabled"] is False
    assert second["data"]["config_observed_at"] == 110
    assert second["data"]["accounting_state"] == "stale"
    assert second["data"]["accounting_observed_at"] == first["accounting_observed_at"] == 100
    assert second["data"]["day_accounted_usd"] == "0.14"
    monkeypatch.setattr(data.time, "time", lambda: 140)
    aged = collector.snapshot()["sources"]["advisor"]
    assert aged["state"] == "stale"
    assert aged["data"]["config_state"] == aged["data"]["accounting_state"] == "stale"


def test_utc_rollover_does_not_reset_pending_receipts_or_change_accounting(collector):
    yesterday = (dt.datetime.now(dt.UTC).date() - dt.timedelta(days=1)).isoformat()
    receipt = {
        "day": yesterday,
        "run_key": "local-bridge/selfdev.integrator/example",
        "reservation_usd": "0.14",
        "phase": "reserved",
        "reply": {
            "operation": "consult",
            "advisory": True,
            "ok": False,
            "text": "PRIVATE ADVISORY TEXT",
            "reasoning": "PRIVATE REASONING",
        },
    }
    original = ledger(collector, day=yesterday, receipts={"758": receipt})
    value = snapshot(collector)["data"]
    assert value["day_calls"] == 0 and value["day_accounted_usd"] == "0"
    assert value["accounting_day"] == yesterday
    assert value["pending_outcomes"] == 1
    assert value["accounting_clock_ok"] is True
    assert "PRIVATE" not in json.dumps(value)
    assert json.loads((collector.repo / ".git" / data.ADVISOR_STATE_NAME).read_text()) == original


def test_clock_regression_is_visible_and_does_not_show_a_fresh_unused_budget(collector):
    tomorrow = (dt.datetime.now(dt.UTC).date() + dt.timedelta(days=1)).isoformat()
    ledger(collector, day=tomorrow)
    value = snapshot(collector)["data"]
    assert value["accounting_clock_ok"] is False
    assert value["day_calls"] is None and value["day_accounted_usd"] is None


def test_invalid_calendar_day_cannot_appear_as_a_fresh_unused_budget(collector):
    ledger(collector, day="2026-00-00")
    result = snapshot(collector)
    assert result["partial"]
    assert result["data"]["accounting_state"] == "unavailable"
    assert result["data"]["day_calls"] is None
    assert result["data"]["day_accounted_usd"] is None
    assert result["data"]["accounting_clock_ok"] is None


@pytest.mark.parametrize(
    "relative", ["config", ".git", "config/advisors.json", ".git/lbfast-advisor-state.json"]
)
def test_advisor_sources_do_not_follow_parent_or_final_symlinks(collector, relative):
    ledger(collector)
    path = collector.repo / relative
    outside = collector.repo.parent / (path.name + "-outside")
    path.rename(outside)
    path.symlink_to(outside, target_is_directory=outside.is_dir())
    result = snapshot(collector)
    part = "config" if relative.startswith("config") else "accounting"
    assert result["partial"]
    assert result["data"][f"{part}_state"] == "unavailable"


@pytest.mark.parametrize("kind", ["fifo", "oversize"])
def test_accounting_nonregular_and_oversize_fail_without_blocking(collector, kind):
    path = collector.repo / ".git" / data.ADVISOR_STATE_NAME
    if kind == "fifo":
        os.mkfifo(path)
    else:
        with path.open("wb") as handle:
            handle.truncate(data.MAX_ADVISOR_STATE_BYTES + 1)
    result = snapshot(collector)
    assert result["partial"] and result["data"]["accounting_state"] == "unavailable"
