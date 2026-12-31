"""Tests for what the energy left in storage at the end of a schedule is worth (see the ``end_value`` module)."""

from __future__ import annotations

from datetime import timedelta
from itertools import groupby

import numpy as np
import pandas as pd
import pytest

from flexmeasures.data import db as database
from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType
from flexmeasures.data.models.planning.end_value import DISCOUNT, STOCK_VALUE_NAME
from flexmeasures.data.models.planning.storage import StorageScheduler
from flexmeasures.data.models.time_series import Sensor, TimedBelief
from flexmeasures.data.services.utils import get_or_create_model

# What a stock is worth should not depend on the solver backend that makes the schedule.
RUN_UNDER_EACH_SOLVER = True

START = pd.Timestamp("2026-01-10T00:00:00+01:00")
HOUR = timedelta(hours=1)


def _sensor(db, name: str, unit: str = "kW", resolution: timedelta = HOUR) -> Sensor:
    """A sensor on an asset of its own, or the one a former run (with another solver) made."""
    sensor = db.session.query(Sensor).filter_by(name=name).one_or_none()
    if sensor is None:
        asset = GenericAsset(
            name=name,
            generic_asset_type=get_or_create_model(GenericAssetType, name="battery"),
        )
        sensor = Sensor(
            name=name, unit=unit, event_resolution=resolution, generic_asset=asset
        )
        db.session.add_all([asset, sensor])
        db.session.flush()
    return sensor


def _hourly(values: list[float], unit: str = "EUR/MWh") -> list[dict]:
    """Hourly values from the start of the schedule, as one segment for each run of equal values."""
    segments = []
    i = 0
    for value, run in groupby(values):
        hours = len(list(run))
        segments.append(
            {
                "start": (START + i * HOUR).isoformat(),
                "duration": f"PT{hours}H",
                "value": f"{value} {unit}",
            }
        )
        i += hours
    return segments


def _battery(sensor: Sensor, **extra) -> dict:
    """A battery of 10 kWh and 5 kW without losses, starting half full."""
    return {
        "sensor": sensor.id,
        "soc-at-start": "5 kWh",
        "soc-min": "0 kWh",
        "soc-max": "10 kWh",
        "power-capacity": "5 kW",
        "roundtrip-efficiency": 1,
        **extra,
    }


def _scheduler(
    flex_model: list[dict],
    flex_context: dict,
    hours: int = 24,
    resolution: timedelta = HOUR,
) -> StorageScheduler:
    asset = database.session.get(Sensor, flex_model[0]["sensor"]).generic_asset
    return StorageScheduler(
        asset_or_sensor=asset,
        start=START,
        end=START + hours * HOUR,
        resolution=resolution,
        belief_time=START,
        flex_model=flex_model,
        flex_context={"site-power-capacity": "100 kW", **flex_context},
        return_multiple=True,
    )


def _charged(scheduler: StorageScheduler) -> list[float]:
    """How much energy each device takes in during the schedule (kWh)."""
    schedules = [r for r in scheduler.compute() if r["name"] == "storage_schedule"]
    hours = scheduler.resolution / HOUR
    return [float(r["data"].sum() * hours) for r in schedules]


def _values(scheduler: StorageScheduler) -> dict[int, list[tuple[float, float]]]:
    """Per device that a stock's value is attached to: up to which stock (kWh, relative to the start) a unit is worth how much (EUR/MWh)."""
    commitments = [c for c in scheduler._prepare()[-1] if c.name == STOCK_VALUE_NAME]
    slots_per_hour = HOUR / scheduler.resolution
    values: dict[int, list] = {}
    for c in reversed(commitments):
        # Only the end of the schedule counts.
        assert (c.downwards_deviation_price.iloc[:-1] == 0).all()
        pieces = values.setdefault(c.device.iloc[0], [])
        above = pieces[0][1] if pieces else 0
        fall = -c.downwards_deviation_price.iloc[-1] * slots_per_hour
        pieces.insert(
            0, (c.quantity.iloc[-1] / slots_per_hour * 1000, above + float(fall))
        )
    return values


@pytest.mark.parametrize(
    "price_after, expected_charge",
    [
        (300, 5),  # keeps what it has, and buys more
        (50, -5),  # sells what it has
        (100, -5),  # prefers to sell at a price it has over the same price later
    ],
)
def test_known_prices_after_the_schedule_decide_what_to_keep(
    app, db, price_after, expected_charge
):
    """The price is flat during the schedule, and known to differ after it."""
    battery = _battery(_sensor(db, "end value: battery"))
    prices = {"consumption-price": _hourly([100] * 12 + [price_after] * 24)}
    assert _charged(_scheduler([battery], prices, hours=12)) == [
        pytest.approx(expected_charge)
    ]


@pytest.mark.parametrize(
    "prices, expected_charge",
    [
        # The next day starts with dear hours, so the battery ends the day full.
        ([300] * 12 + [100] * 12, 5),
        # The next day starts with cheap hours, so it ends the day empty.
        ([100] * 12 + [300] * 12, -5),
    ],
)
def test_unknown_prices_are_taken_to_repeat_the_last_day(
    app, db, prices, expected_charge
):
    battery = _battery(_sensor(db, "end value: battery"))
    flex_context = {"consumption-price": _hourly(prices)}
    assert _charged(_scheduler([battery], flex_context)) == [
        pytest.approx(expected_charge)
    ]


def _load(db, name: str, values_kw: list[float]) -> Sensor:
    """A sensor with a forecast of an uncontrolled load."""
    sensor = db.session.query(Sensor).filter_by(name=name).one_or_none()
    if sensor is None:
        sensor = _sensor(db, name)
        source = get_or_create_model(DataSource, name="end value", type="forecaster")
        db.session.add_all(
            TimedBelief(
                sensor=sensor,
                source=source,
                event_start=START + i * HOUR,
                belief_time=START - HOUR,
                event_value=value,
            )
            for i, value in enumerate(values_kw)
        )
        db.session.flush()
    return sensor


@pytest.fixture
def morning_load(app, db) -> dict:
    """A site that consumes 1 kW in the first four hours of each day, when power costs 300 EUR/MWh rather than 100, and is paid nothing for its production."""
    sensor = _load(db, "end value: load", [1] * 4 + [0] * 20)
    return {
        "consumption-price": _hourly(([300] * 4 + [100] * 20) * 3),
        "production-price": "0 EUR/MWh",
        "inflexible-consumption": [{"sensor": sensor.id}],
    }


def test_value_falls_as_the_stock_fills_up(app, db, morning_load):
    """The first 4 kWh serve the next morning's load, the next 4 kWh the load a day later (which could be bought at 100 in between), and more has no use."""
    battery = _battery(_sensor(db, "end value: battery"), **{"soc-at-start": "0 kWh"})
    scheduler = _scheduler([battery], morning_load)
    (pieces,) = _values(scheduler).values()
    keep = 1 - DISCOUNT
    assert pieces == [
        (pytest.approx(4), pytest.approx(300 * keep)),
        (pytest.approx(8), pytest.approx(100 * keep)),
    ]
    # Buying at 100 pays for the first 4 kWh only.
    assert _charged(_scheduler([battery], morning_load)) == [pytest.approx(4)]


def test_stocks_share_the_demand_after_the_schedule(app, db, morning_load):
    """Two batteries together keep the 4 kWh that the site needs the next morning, rather than 4 kWh each."""
    batteries = [
        _battery(_sensor(db, f"end value: battery{n}"), **{"soc-at-start": "0 kWh"})
        for n in ("", " 2")
    ]
    assert sum(_charged(_scheduler(batteries, morning_load))) == pytest.approx(4)


def test_a_shared_stock_is_valued_once(app, db, morning_load):
    """A battery behind two inverters of 2.5 kW is worth the same as one behind a single inverter of 5 kW."""
    soc = _sensor(db, "end value: soc", unit="kWh", resolution=timedelta(0))
    stock = {"state-of-charge": {"sensor": soc.id}}
    battery = _battery(_sensor(db, "end value: battery"))
    inverters = [
        {
            "sensor": _sensor(db, f"end value: inverter {n}").id,
            "power-capacity": "2.5 kW",
            "roundtrip-efficiency": 1,
            **stock,
        }
        for n in (1, 2)
    ]
    limits = {f: battery[f] for f in ("soc-at-start", "soc-min", "soc-max")}
    shared = _scheduler([*inverters, {**limits, **stock}], morning_load)
    (expected,) = _values(_scheduler([battery], morning_load)).values()
    (pieces,) = _values(shared).values()
    assert np.array(pieces) == pytest.approx(np.array(expected))
    shared = _scheduler([*inverters, {**limits, **stock}], morning_load)
    # The morning's 4 kWh are used and refilled, and one of the 5 kWh at the start is not worth selling at 0.
    assert sum(_charged(shared)) == pytest.approx(
        sum(_charged(_scheduler([battery], morning_load)))
    )


@pytest.mark.parametrize("price_after, expected_charge", [(200, 5), (50, -5)])
def test_a_heat_buffer_is_worth_the_electricity_it_saves(
    app, db, price_after, expected_charge
):
    """A heat pump with a COP of 4 feeds a building that uses 1 kW of heat, next to a buffer of 10 kWh.

    The heat itself has no price, so the value of the buffer follows from the electricity price and the COP.
    """
    building = _load(db, "end value: building", [1] * 12)
    heat_pump = {"coupling": "heat pump", "power-capacity": "8 kW"}
    flex_model = [
        {
            "sensor": _sensor(db, "end value: heat pump power").id,
            "production-capacity": "0 kW",
            "coupling-coefficient": 1,
            **heat_pump,
        },
        {
            "sensor": _sensor(db, "end value: heat pump heat").id,
            "commodity": "heat",
            "consumption-capacity": "0 kW",
            "coupling-coefficient": 4,
            **heat_pump,
        },
        _battery(_sensor(db, "end value: buffer"), commodity="heat"),
    ]
    flex_context = {
        "commodities": [
            {
                "commodity": "electricity",
                "consumption-price": _hourly([100] * 12 + [price_after] * 48),
                "site-power-capacity": "100 kW",
            },
            {
                "commodity": "heat",
                "inflexible-consumption": [{"sensor": building.id}],
            },
        ]
    }
    scheduler = _scheduler(flex_model, flex_context, hours=12)
    values = _values(scheduler)
    assert values == {
        2: [(pytest.approx(5), pytest.approx(price_after / 4 * (1 - DISCOUNT)))]
    }
    charged = _charged(_scheduler(flex_model, flex_context, hours=12))
    assert charged[-1] == pytest.approx(expected_charge)


def test_a_minimum_after_the_schedule_is_prepared_for(app, db):
    """A car that needs 10 kWh an hour after the schedule, and charges at 2 kW, must have 8 kWh by the end of it, whatever the prices."""
    car = _battery(
        _sensor(db, "end value: battery"),
        **{
            "power-capacity": "2 kW",
            "soc-minima": [
                {"datetime": (START + 13 * HOUR).isoformat(), "value": "10 kWh"}
            ],
        },
    )
    flex_context = {"consumption-price": _hourly([100] * 12 + [50] * 48)}
    assert _charged(_scheduler([car], flex_context, hours=12)) == [pytest.approx(3)]
    # Without that need, it would sell everything.
    del car["soc-minima"]
    assert _charged(_scheduler([car], flex_context, hours=12)) == [pytest.approx(-5)]


def test_energy_is_never_worth_less_than_nothing(app, db):
    """With negative prices after the schedule, a fuller battery is a disadvantage, but the schedule does not pay to empty it."""
    battery = _battery(_sensor(db, "end value: battery"))
    flex_context = {"consumption-price": _hourly([0] * 12 + [-100] * 48)}
    scheduler = _scheduler([battery], flex_context, hours=12)
    assert _values(scheduler) == {}


@pytest.mark.parametrize("minutes", [15, 60, 120])
def test_value_does_not_depend_on_the_resolution(app, db, morning_load, minutes):
    battery = _battery(_sensor(db, "end value: battery"))
    resolution = timedelta(minutes=minutes)
    scheduler = _scheduler([battery], morning_load, resolution=resolution)
    (pieces,) = _values(scheduler).values()
    assert pieces == [
        (pytest.approx(-1), pytest.approx(300 * (1 - DISCOUNT))),
        (pytest.approx(3), pytest.approx(100 * (1 - DISCOUNT))),
    ]


def test_known_prices_come_before_repeated_ones(app, db):
    """The day after the schedule is known to be dear, even though the last known day is cheap."""
    battery = _battery(_sensor(db, "end value: battery"))
    prices = _hourly([100] * 12 + [300] * 24 + [50] * 24)
    scheduler = _scheduler([battery], {"consumption-price": prices}, hours=12)
    assert _charged(scheduler) == [pytest.approx(5)]


def test_a_stock_that_must_be_emptied_is_worth_nothing_rather_than_less(
    app, db, morning_load
):
    """The battery must be empty four hours after the schedule, by which time the site can use 4 kWh, and pays for producing any more."""
    battery = _battery(
        _sensor(db, "end value: battery"),
        **{
            "soc-maxima": [
                {"datetime": (START + 28 * HOUR).isoformat(), "value": "0 kWh"}
            ]
        },
    )
    flex_context = {**morning_load, "production-price": "-100 EUR/MWh"}
    (pieces,) = _values(_scheduler([battery], flex_context)).values()
    assert pieces == [(pytest.approx(-1), pytest.approx(300 * (1 - DISCOUNT)))]


@pytest.mark.parametrize("price_after, expected_charge", [(200, 5), (50, -5)])
def test_usage_from_the_stock_goes_on_after_the_schedule(
    app, db, price_after, expected_charge
):
    """A buffer that can only be charged, at an efficiency of 0.5, and loses 1 kW to its users."""
    buffer = _battery(
        _sensor(db, "end value: battery"),
        **{
            "production-capacity": "0 kW",
            "charging-efficiency": 0.5,
            "discharging-efficiency": 1,
            "soc-usage": ["1 kW"],
        },
    )
    del buffer["roundtrip-efficiency"]
    prices = {"consumption-price": _hourly([100] * 12 + [price_after] * 48)}
    ((_, value),) = _values(_scheduler([buffer], prices, hours=12))[0]
    assert value == pytest.approx(price_after / 0.5 * (1 - DISCOUNT))
    # Next to the change in stock, the buffer takes in what its users draw in 12 hours.
    charged = _charged(_scheduler([buffer], prices, hours=12))
    assert charged == [pytest.approx((12 + expected_charge) / 0.5)]


def test_a_stock_without_a_minimum_does_not_go_below_empty(app, db, morning_load):
    """Without a ``soc-min``, a stock is worth the same as with a minimum of zero, also after the schedule."""
    battery = _battery(_sensor(db, "end value: battery"))
    expected = _values(_scheduler([battery], morning_load))
    del battery["soc-min"]
    assert _values(_scheduler([battery], morning_load)) == expected


def test_losses_lower_the_value(app, db):
    """At a charging and discharging efficiency of 0.9 each, a stored MWh yields 0.9 MWh to sell."""
    battery = _battery(
        _sensor(db, "end value: battery"),
        **{"roundtrip-efficiency": 0.81, "power-capacity": "50 kW"},
    )
    flex_context = {"consumption-price": "100 EUR/MWh"}
    ((_, value),) = _values(_scheduler([battery], flex_context))[0]
    assert value == pytest.approx(100 * 0.9 * (1 - DISCOUNT))


@pytest.mark.parametrize("price_after, expected_charge", [(300, 5), (50, -5)])
def test_the_change_in_stock_value_is_reported(app, db, price_after, expected_charge):
    """Buying 5 kWh worth 297 EUR/MWh shows as a negative cost, and selling 5 kWh worth 49.50 EUR/MWh as a positive one."""
    battery = _battery(_sensor(db, "end value: battery"))
    prices = {"consumption-price": _hourly([100] * 12 + [price_after] * 24)}
    results = _scheduler([battery], prices, hours=12).compute()
    (costs,) = [r["data"] for r in results if r["name"] == "commitment_costs"]
    value = price_after * (1 - DISCOUNT)
    assert costs[STOCK_VALUE_NAME] == pytest.approx(-expected_charge / 1000 * value)
    assert costs["electricity net energy"] == pytest.approx(
        expected_charge / 1000 * 100
    )


def _reported(scheduler: StorageScheduler) -> list[dict]:
    """What the schedule reports about the value of each stock."""
    return [
        stock
        for result in scheduler.compute()
        if result["name"] == "stock_values"
        for stock in result["data"]
    ]


def test_the_value_of_each_kwh_is_reported(app, db, morning_load):
    """The first 4 kWh are worth more than the next 4 kWh, and the last 2 kWh are worth nothing."""
    sensor = _sensor(db, "end value: battery")
    battery = _battery(sensor, **{"soc-at-start": "0 kWh"})
    assert _reported(_scheduler([battery], morning_load)) == [
        {
            "asset": sensor.generic_asset.id,
            "state-of-charge": None,
            "values": [
                {"from": "0 kWh", "to": "4 kWh", "value": "0.297 EUR/kWh"},
                {"from": "4 kWh", "to": "8 kWh", "value": "0.099 EUR/kWh"},
                {"from": "8 kWh", "to": "10 kWh", "value": "0 EUR/kWh"},
            ],
        }
    ]


def test_the_value_of_a_shared_stock_is_reported_once(app, db, morning_load):
    """Two inverters share a battery, which is known by its state-of-charge sensor."""
    soc = _sensor(db, "end value: soc", unit="kWh", resolution=timedelta(0))
    stock = {"state-of-charge": {"sensor": soc.id}}
    battery = _battery(_sensor(db, "end value: battery"))
    inverters = [
        {
            "sensor": _sensor(db, f"end value: inverter {n}").id,
            "power-capacity": "2.5 kW",
            "roundtrip-efficiency": 1,
            **stock,
        }
        for n in (1, 2)
    ]
    limits = {f: battery[f] for f in ("soc-at-start", "soc-min", "soc-max")}
    (reported,) = _reported(_scheduler([*inverters, {**limits, **stock}], morning_load))
    assert reported["state-of-charge"] == {"sensor": soc.id}


def test_a_stock_that_cannot_change_gets_no_value(app, db):
    """The value of a car that is not connected cannot affect the schedule."""
    car = _battery(
        _sensor(db, "end value: battery"),
        **{"consumption-capacity": "0 kW", "production-capacity": "0 kW"},
    )
    scheduler = _scheduler([car], {"consumption-price": "100 EUR/MWh"})
    assert _values(scheduler) == {}
    assert _reported(scheduler) == []


@pytest.mark.parametrize("limit", ["power-capacity", "production-capacity"])
@pytest.mark.parametrize("share, sold_at_the_peak", [("50%", 4), ("100%", 2)])
def test_limits_of_a_group_count_each_device_for_its_share(
    app, db, limit, share, sold_at_the_peak
):
    """After the schedule, power sells at 300 for two hours, and at 100 otherwise, through a feeder of 1 kW.

    A battery with half its power on that feeder can sell at 2 kW, so 4 kWh of what it has left are worth the peak price, rather than 2 kWh.
    That holds for a hard limit as well as for a breach-priced one, which is a commitment.
    """
    battery = _battery(_sensor(db, "end value: battery"))
    feeder = _sensor(db, "end value: feeder")
    battery["group"] = {"sensor": feeder.id, "share": share}
    prices = _hourly([100] * 24 + [300] * 2 + [100] * 46)
    scheduler = _scheduler(
        [battery, {"sensor": feeder.id, limit: "1 kW"}],
        {"consumption-price": prices, "production-price": prices},
    )
    (pieces,) = _values(scheduler).values()
    keep = 1 - DISCOUNT
    assert pieces == [
        # Relative to the 5 kWh that the battery starts with.
        (pytest.approx(sold_at_the_peak - 5), pytest.approx(300 * keep)),
        (pytest.approx(10 - 5), pytest.approx(100 * keep)),
    ]


def _heat_buffer(sensor: Sensor, modes: list[tuple[float, float]], **extra) -> dict:
    """A buffer of 40 kWh of heat, a quarter full, which 2 kW of heat is drawn from, with a heat pump that has the given modes: each a power (kW) and an efficiency."""
    return {
        "sensor": sensor.id,
        "soc-at-start": "10 kWh",
        "soc-min": "0 kWh",
        "soc-max": "40 kWh",
        "consumption-capacity": "5 kW",
        "production-capacity": "0 kW",
        "power-capacity": "5 kW",
        "soc-usage": ["2 kW"],
        "operation-modes": [{"consumption-range": ["0 kW", "0 kW"]}]
        + [
            {
                "consumption-range": [f"{power} kW", f"{power} kW"],
                "charging-efficiency": f"{100 * efficiency} %",
            }
            for power, efficiency in modes
        ],
        **extra,
    }


def test_heat_is_worth_what_the_mode_that_makes_it_uses(app, db):
    """A heat pump that states its efficiency on its operation mode only values its heat at the electricity it saves, as if the device stated it."""
    prices = {"consumption-price": "200 EUR/MWh", "production-price": "0 EUR/MWh"}
    sensor = _sensor(db, "heat pump valued by its mode")
    by_mode = _values(_scheduler([_heat_buffer(sensor, [(1.2, 3.5)])], prices))
    by_device = _heat_buffer(sensor, [(1.2, 3.5)])
    del by_device["operation-modes"][1]["charging-efficiency"]
    by_device["charging-efficiency"] = "350 %"
    by_device = _values(_scheduler([by_device], prices))
    ((d, pieces),) = by_mode.items()
    assert max(value for _, value in pieces) == pytest.approx(
        200 / 3.5 * (1 - DISCOUNT)
    )
    np.testing.assert_allclose(pieces, by_device[d])


def test_backup_heater_counts_only_where_the_compressor_falls_short(app, db):
    """A backup heater makes heat expensive after the schedule only if the compressor alone cannot keep up with the use of heat."""
    prices = {"consumption-price": "200 EUR/MWh", "production-price": "0 EUR/MWh"}
    sensor = _sensor(db, "heat pump with a backup heater")
    modes = [(1.2, 3.5), (4.2, 7.2 / 4.2)]
    # The compressor makes 4.2 kW of heat, and the backup heater adds 3 kW, for as much electricity.
    for usage, worth in ((2, 200 / 3.5), (5, 200)):
        buffer = _heat_buffer(sensor, modes, **{"soc-usage": [f"{usage} kW"]})
        ((_, pieces),) = _values(_scheduler([buffer], prices)).items()
        assert max(value for _, value in pieces) == pytest.approx(
            worth * (1 - DISCOUNT)
        )
