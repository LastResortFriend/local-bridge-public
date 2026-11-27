"""Offline bounds for the owner-authorized four-role call-volume change."""

import copy
import json
from pathlib import Path

import pytest

from scripts.lbfast_advisor import validate_config
from scripts.lbfast_base import AgentError
from scripts.lbfast_consultation import MAX_RUNS


def configuration():
    return json.loads(
        (Path(__file__).parents[1] / "tests/fixtures/advisors-enabled.json").read_text()
    )


@pytest.mark.parametrize("count", [1, 40, 200, 288, 320, 360, 400])
def test_supported_daily_counts(count):
    config = copy.deepcopy(configuration())
    config["limits"]["max_calls_per_day"] = count
    config["limits"]["max_calls_per_run"] = 1
    assert validate_config(config)["limits"]["max_calls_per_day"] == count


@pytest.mark.parametrize("count", [0, -1, 401, True, "400", 400.0])
def test_invalid_daily_counts_refuse(count):
    config = copy.deepcopy(configuration())
    config["limits"]["max_calls_per_day"] = count
    with pytest.raises(AgentError, match="calls per day"):
        validate_config(config)


def test_four_role_defaults_preserve_monetary_and_run_limits():
    limits = validate_config(configuration())["limits"]
    assert limits == {
        "max_calls_per_run": 3,
        "max_calls_per_day": 400,
        "max_call_usd": "0.20",
        "max_run_usd": "0.50",
        "max_day_usd": "20.00",
    }
    assert MAX_RUNS == 800
