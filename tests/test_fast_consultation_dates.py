"""Malformed calendar dates cannot manufacture a fresh daily advisory budget."""

import json
from pathlib import Path

import pytest

from scripts.lbfast_consultation import (
    STATE_NAME,
    ConsultationMixin,
    ConsultationStateError,
    _validate_state,
)

RUN_KEY = "local-bridge/selfdev.integrator/date-check"


def state(day="2024-02-29"):
    return {
        "version": 1,
        "day": day,
        "calls": 1,
        "accounted_usd": "0.10",
        "runs": {RUN_KEY: {"day": day, "calls": 1, "accounted_usd": "0.10"}},
        "receipts": {
            "501": {
                "day": day,
                "run_key": RUN_KEY,
                "reservation_usd": "0.10",
                "phase": "reserved",
                "reply": {"operation": "consult", "advisory": True, "ok": False},
            }
        },
    }


def dated_record(value, location):
    return {"ledger": value, "run": value["runs"][RUN_KEY], "receipt": value["receipts"]["501"]}[
        location
    ]


@pytest.mark.parametrize("location", ["ledger", "run", "receipt"])
@pytest.mark.parametrize(
    "invalid",
    ["2026-00-00", "2026-13-01", "2026-01-32", "2026-02-29", "1900-02-29", "0000-01-01"],
)
def test_all_accounting_dates_require_an_actual_calendar_day(location, invalid):
    value = state()
    dated_record(value, location)["day"] = invalid
    with pytest.raises(ConsultationStateError, match="invalid advisor"):
        _validate_state(value)


@pytest.mark.parametrize("day", ["2000-02-29", "2024-02-29", "2026-01-01", "9999-12-31"])
def test_real_leap_days_and_calendar_boundaries_remain_valid(day):
    _validate_state(state(day))


class Accounting(ConsultationMixin):
    def __init__(self, repo):
        self.repo = repo

    def consultation_day(self):
        return "2024-02-29"


@pytest.fixture
def accounting(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "config").mkdir()
    config = Path(__file__).resolve().parents[1] / "tests/fixtures/advisors-enabled.json"
    (tmp_path / "config/advisors.json").write_bytes(config.read_bytes())
    return Accounting(tmp_path)


def reserve(accounting):
    accounting._reserve_consultation(
        502,
        {
            "operation": "consult",
            "advisory": True,
            "workspace": "local-bridge",
            "worker": "selfdev.integrator",
            "run": "date-check",
        },
        "0.10",
        accounting.load_consultation_config()["limits"],
    )


@pytest.mark.parametrize("location", ["ledger", "run", "receipt"])
def test_invalid_persisted_date_blocks_status_and_admission_without_resetting(accounting, location):
    value = state()
    dated_record(value, location)["day"] = "2024-00-00"
    path = accounting.repo / ".git" / STATE_NAME
    original = json.dumps(value)
    path.write_text(original)
    with pytest.raises(ConsultationStateError):
        accounting.advisor_status()
    with pytest.raises(ConsultationStateError):
        reserve(accounting)
    assert path.read_text() == original


def test_healthy_persisted_leap_day_preserves_accounting_and_admits_next_call(accounting):
    accounting.save_consultation_state(state())
    before = accounting.advisor_status()
    assert before["day_calls"] == 1 and before["day_accounted_usd"] == "0.10"
    reserve(accounting)
    after = accounting.advisor_status()
    assert after["accounting_clock_ok"] is True
    assert after["day_calls"] == 2 and after["day_accounted_usd"] == "0.20"
    assert after["pending_outcomes"] == 2
