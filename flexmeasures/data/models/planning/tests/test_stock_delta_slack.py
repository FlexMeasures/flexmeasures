"""Tests for leaving part of a forecast soc-usage or soc-gain unapplied, rather than failing to schedule.

A forecast stock delta can outrun what a device can deliver.
Applying it in full would push the state of charge past the hard soc-min or soc-max,
so the scheduler may leave part of it out, at the soc-delta-breach-price (see #2919).
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta

import numpy as np
import pandas as pd
import pytest
import pytz

from flexmeasures.data.models.planning import FlowCommitment
from flexmeasures.data.models.planning.exceptions import InfeasibleProblemException
from flexmeasures.data.models.planning.linear_optimization import device_scheduler
from flexmeasures.data.models.planning.storage import StorageScheduler
from flexmeasures.data.models.planning.tests.utils import get_sensors_from_db
from flexmeasures.data.models.planning.utils import initialize_df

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


#: Constant prices, for schedules beyond the days that the market price fixture covers.
#: Selling for more than buying makes the cost curve non-convex, which adds the commitment-sign binaries and their big-M.
NON_CONVEX_PRICES = {
    "consumption-price": "30 EUR/MWh",
    "production-price": "50 EUR/MWh",
}


def schedule(
    battery,
    flex_model: dict,
    flex_context: dict | None = None,
    start: datetime = START,
    end: datetime = END,
):
    scheduler = StorageScheduler(
        battery,
        start,
        end,
        RESOLUTION,
        flex_model={**FLEX_MODEL, **flex_model},
        flex_context=flex_context or {},
    )
    return scheduler.compute()


def slack_warnings(caplog) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if "of forecast soc-usage unserved" in record.getMessage()
    ]


def left_out(warning: str) -> tuple[float, float]:
    """The usage and gain (in MWh) that a slack warning says were left out.

    The numbers are matched in full, with their sign, so that "-0 MWh" does not pass for "0 MWh".
    """
    match = re.search(
        r"leaves (\S+) MWh of forecast soc-usage unserved and (\S+) MWh of forecast soc-gain unabsorbed",
        warning,
    )
    assert match, warning
    usage, gain = match.groups()
    assert not usage.startswith("-") and not gain.startswith("-"), warning
    return float(usage), float(gain)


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
    assert left_out(warning) == (pytest.approx(11), 0)
    # The warning states the price at which the usage was left out, which is the default.
    assert "at a soc-delta-breach-price of 5e+07 EUR/MWh" in warning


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
    assert left_out(warning) == (0, pytest.approx(11))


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


@pytest.mark.parametrize(
    "breach_hours, usage_left_out",
    [
        # Leaving the 2 MWh of usage out costs more than breaching the minimum for a day ...
        (24, 0),
        # ... but not for three days: then the scheduler leaves the 2 MWh out instead.
        (72, 2),
    ],
)
def test_leaving_usage_out_wins_over_a_day_long_soc_minima_breach(
    db, add_battery_assets, add_market_prices, caplog, breach_hours, usage_left_out
):
    """Leaving usage out is a last resort: by default, it costs more than breaching soc-minima for a whole day.

    An empty battery with a usage of 1 MW cannot gain anything at a power of 1 MW,
    so it cannot reach a soc-minima of 2 MWh, other than by leaving 2 MWh of usage unserved.
    A breach is priced per hour of breach, too, so a long enough breach does cost more than that,
    which is why the priority only holds up to about two days at the default prices.
    """
    _, battery = get_sensors_from_db(db, add_battery_assets)
    start = START
    end = START + timedelta(hours=breach_hours + 2)
    with caplog.at_level(logging.WARNING):
        schedule(
            battery,
            {
                "soc-at-start": "0 MWh",
                "soc-usage": ["1 MW"],
                "soc-minima": [
                    {
                        "start": (start + timedelta(hours=2)).isoformat(),
                        "end": end.isoformat(),
                        "value": "2 MWh",
                    }
                ],
            },
            flex_context=NON_CONVEX_PRICES,
            start=start,
            end=end,
        )

    warnings = slack_warnings(caplog)
    if usage_left_out == 0:
        assert warnings == []
    else:
        (warning,) = warnings
        assert left_out(warning) == (pytest.approx(usage_left_out, abs=1e-4), 0)


def test_large_usage_next_to_soc_minima_under_a_non_convex_cost_curve(
    db, add_battery_assets, add_market_prices, caplog
):
    """A usage far beyond the battery's power, next to soc-minima breaches, with the commitment-sign big-M in play.

    Selling for more than buying makes the cost curve non-convex, so the commitment deviations get sign constraints bounded by a big-M.
    The usage (10 MW) is ten times the power (1 MW), so the big-M must cover deviations that do not grow with the forecast:
    the slack absorbs the forecast, and the soc-minima breaches are bounded by the stock.
    The battery starts with 1 MWh, charges at full power throughout and is empty after the first hour,
    so it leaves 24 * (10 - 1) - 1 = 215 MWh of usage unserved, and breaches its soc-minima of 1.5 MWh all day,
    which is cheaper than leaving more usage out to meet it (see the test above).
    """
    _, battery = get_sensors_from_db(db, add_battery_assets)
    with caplog.at_level(logging.WARNING):
        power = schedule(
            battery,
            {
                "soc-usage": ["10 MW"],
                "soc-minima": [
                    {
                        "start": START.isoformat(),
                        "end": END.isoformat(),
                        "value": "1.5 MWh",
                    }
                ],
            },
            flex_context=NON_CONVEX_PRICES,
        )

    assert power.min() == pytest.approx(1, abs=1e-6)
    (warning,) = slack_warnings(caplog)
    assert left_out(warning) == (pytest.approx(215, abs=1e-4), 0)


def test_stock_is_drawn_on_before_usage_is_left_out(app):
    """The plan draws on its stock first, and leaves usage out only once the stock reaches its minimum.

    Leaving the same energy out at any time costs the same,
    so without a tie-break the solver could leave usage out while the battery is still full.
    A battery with 1 MWh above its minimum, charging at most 0.5 MW against a usage of 0.8 MW,
    runs empty after a few hours, and the slack should only start from there.
    """
    start, end, resolution = (
        pd.Timestamp("2020-01-01"),
        pd.Timestamp("2020-01-02"),
        timedelta(hours=1),
    )
    columns = [
        "equals",
        "max",
        "min",
        "derivative equals",
        "derivative max",
        "derivative min",
        "stock delta",
        "stock delta breach price",
    ]
    device_constraints = initialize_df(columns, start, end, resolution)
    device_constraints["min"] = -1  # 1 MWh above the minimum
    device_constraints["max"] = 1
    device_constraints["derivative max"] = 0.5
    device_constraints["derivative min"] = -0.5
    device_constraints["stock delta"] = -0.8
    device_constraints["stock delta breach price"] = 1e4
    index = device_constraints.index
    _, _, results, model = device_scheduler(
        device_constraints=[device_constraints],
        ems_constraints=initialize_df(
            ["derivative max", "derivative min"], start, end, resolution
        ),
        commitments=[
            FlowCommitment(
                name="energy",
                quantity=0,
                upwards_deviation_price=pd.Series(50.0, index=index),
                downwards_deviation_price=pd.Series(50.0, index=index),
                index=index,
            )
        ],
        initial_stock=1,
    )
    assert results.solver.termination_condition == "optimal"

    slack = np.array([model.stock_delta_slack[0, j].value for j in model.j])
    power = np.array([model.ems_power[0, j].value for j in model.j])
    # The stock above its minimum, without losses (both backends expose power and slack, not the stock itself).
    stock = 1 + np.cumsum(power - 0.8 + slack)
    first_slack = int(np.argmax(slack > 1e-6))
    assert slack[first_slack] > 1e-6, "expected some usage to be left out"
    # Usage is left out only from the time step in which the stock runs down to its minimum (0, from an initial stock of 1 MWh above it),
    # and the stock stays at its minimum from then on.
    assert (stock[:first_slack] > 1e-6).all()
    assert stock[first_slack:] == pytest.approx(0, abs=1e-6)


@pytest.mark.parametrize(
    "price, stated_price",
    [("777 EUR/kWh", "777000"), (None, "5e+07")],
    ids=["own price", "default price"],
)
@pytest.mark.parametrize("form", ["commodities", "list"])
def test_soc_delta_breach_price_in_a_commodity_context(
    db, add_battery_assets, add_market_prices, caplog, form, price, stated_price
):
    """In a flex-context with commodity contexts, usage is left out at the soc-delta-breach-price of the device's own commodity context.

    The commodity context sets its own price, or else gets the default one, also in the list form, which has no top level to hold a price.
    The price that applied shows in the warning (in EUR/MWh).
    """
    _, battery = get_sensors_from_db(db, add_battery_assets)
    electricity_context = {
        "commodity": "electricity",
        "consumption-price": "30 EUR/MWh",
        "production-price": "30 EUR/MWh",
        **({"soc-delta-breach-price": price} if price else {}),
    }
    flex_context = (
        {"commodities": [electricity_context]}
        if form == "commodities"
        else [electricity_context]
    )
    with caplog.at_level(logging.WARNING):
        schedule(battery, {"soc-usage": ["1.5 MW"]}, flex_context)

    (warning,) = slack_warnings(caplog)
    assert left_out(warning) == (pytest.approx(11), 0)
    assert f"at a soc-delta-breach-price of {stated_price} EUR/MWh" in warning
