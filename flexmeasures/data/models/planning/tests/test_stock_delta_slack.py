"""Tests for leaving part of a forecast soc-usage or soc-gain unapplied, rather than failing to schedule.

A forecast stock delta can outrun what a device can deliver.
Applying it in full would push the state of charge past the hard soc-min or soc-max,
so the scheduler may leave part of it out, at the soc-delta-breach-price (see #2919).
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

import pytest
import pytz

from flexmeasures.data.models.planning.exceptions import InfeasibleProblemException
from flexmeasures.data.models.planning.storage import StorageScheduler
from flexmeasures.data.models.planning.tests.utils import get_sensors_from_db

#: Run every test in this module under both scheduler backends (see conftest).
RUN_UNDER_EACH_SOLVER = True

TZ = pytz.timezone("Europe/Amsterdam")
START = TZ.localize(datetime(2015, 1, 2))
END = TZ.localize(datetime(2015, 1, 3))
RESOLUTION = timedelta(hours=1)

#: A 2 MWh battery that can charge and discharge at 1 MW, without losses.
FLEX_MODEL = {
    "soc-at-start": "1 MWh",
    "soc-min": "0 MWh",
    "soc-max": "2 MWh",
    "power-capacity": "1 MW",
    "roundtrip-efficiency": 1,
    "storage-efficiency": 1,
}


def schedule(battery, flex_model: dict, flex_context: dict | None = None):
    scheduler = StorageScheduler(
        battery,
        START,
        END,
        RESOLUTION,
        flex_model={**FLEX_MODEL, **flex_model},
        flex_context=flex_context or {},
    )
    return scheduler.compute()


def slack_warnings(caplog) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if "outrun what it can deliver" in record.getMessage()
    ]


def test_usage_outrunning_supply_is_left_unserved(
    db, add_battery_assets, add_market_prices, caplog
):
    """A usage of 1.5 MW drains the battery faster than it can charge (1 MW), so part of it is left unserved.

    The battery starts with 1 MWh and loses a net 0.5 MWh per hour, so it is empty after 2 hours.
    Over the 24 hours, 12 MWh more is used than can be charged, of which the stock covers 1 MWh,
    so exactly 11 MWh of usage is left unserved, and the battery charges at full power throughout.
    """
    _, battery = get_sensors_from_db(db, add_battery_assets)
    with caplog.at_level(logging.WARNING):
        power = schedule(battery, {"soc-usage": ["1.5 MW"]})

    assert power.min() == pytest.approx(1, abs=1e-6)
    (warning,) = slack_warnings(caplog)
    assert "leaves 11 MWh of forecast usage unserved" in warning
    assert "0 MWh of forecast gain unabsorbed" in warning


def test_gain_outrunning_absorption_is_left_unabsorbed(
    db, add_battery_assets, add_market_prices, caplog
):
    """A gain of 1.5 MW fills the battery faster than it can discharge (1 MW), so part of it is left unabsorbed.

    By symmetry with the usage case, exactly 11 MWh of gain is left unabsorbed,
    and the battery discharges at full power throughout.
    """
    _, battery = get_sensors_from_db(db, add_battery_assets)
    with caplog.at_level(logging.WARNING):
        power = schedule(battery, {"soc-gain": ["1.5 MW"]})

    assert power.max() == pytest.approx(-1, abs=1e-6)
    (warning,) = slack_warnings(caplog)
    assert "0 MWh of forecast usage unserved" in warning
    assert "11 MWh of forecast gain unabsorbed" in warning


def test_without_soc_relaxation_the_forecast_applies_in_full(
    db, add_battery_assets, add_market_prices
):
    """Turning SoC relaxation off leaves no slack, so a usage outrunning supply makes the problem infeasible, as before."""
    _, battery = get_sensors_from_db(db, add_battery_assets)
    with pytest.raises(InfeasibleProblemException):
        schedule(battery, {"soc-usage": ["1.5 MW"]}, {"relax-soc-constraints": False})


def test_feasible_usage_is_applied_in_full(
    db, add_battery_assets, add_market_prices, caplog
):
    """A usage the battery can keep up with is never left out, however the prices go."""
    _, battery = get_sensors_from_db(db, add_battery_assets)
    with caplog.at_level(logging.WARNING):
        schedule(battery, {"soc-usage": ["0.5 MW"]})

    assert slack_warnings(caplog) == []


def test_short_soc_minima_breach_is_preferred_over_leaving_usage_out(
    db, add_battery_assets, add_market_prices, caplog
):
    """Leaving usage out is a last resort: a short soc-minima breach is cheaper, by default.

    An empty battery with a usage of 0.5 MW gains at most a net 0.5 MWh per hour,
    so a soc-minima of 2 MWh at 03:00 falls 0.5 MWh short.
    Leaving usage out would reach it, but the scheduler should breach the soc-minima instead.
    """
    _, battery = get_sensors_from_db(db, add_battery_assets)
    with caplog.at_level(logging.WARNING):
        schedule(
            battery,
            {
                "soc-at-start": "0 MWh",
                "soc-usage": ["0.5 MW"],
                "soc-minima": [
                    {"datetime": "2015-01-02T03:00:00+01:00", "value": "2 MWh"}
                ],
            },
        )

    assert slack_warnings(caplog) == []
