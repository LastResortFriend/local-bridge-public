"""Current-day counters and retained ledger dates must not imply lost spending."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.lbfast_consultation import ConsultationMixin


@pytest.mark.parametrize(
    "today,calls,cost,clock_ok",
    [
        ("2026-09-10", 38, "0.831600", True),
        ("2026-09-11", 0, "0", True),
        ("2026-09-09", 0, "0", False),
    ],
)
def test_status_distinguishes_current_day_from_unchanged_ledger(today, calls, cost, clock_ok):
    config = json.loads((Path(__file__).parents[1] / "config/advisors.json").read_text())
    retained = {"day": "2026-09-10", "calls": 38, "accounted_usd": "0.831600", "receipts": {}}
    before = json.dumps(retained, sort_keys=True)
    source = SimpleNamespace(
        load_consultation_config=lambda: config,
        load_consultation_state=lambda: retained,
        consultation_day=lambda: today,
    )
    value = ConsultationMixin.advisor_status(source)
    assert value["current_day"] == today
    assert value["accounting_day"] == "2026-09-10"
    assert value["day_calls"] == calls
    assert value["day_accounted_usd"] == cost
    assert value["ledger_day_calls"] == 38
    assert value["ledger_day_accounted_usd"] == "0.831600"
    assert value["accounting_clock_ok"] is clock_ok
    assert json.dumps(retained, sort_keys=True) == before
