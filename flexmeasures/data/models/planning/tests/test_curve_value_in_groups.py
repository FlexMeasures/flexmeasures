"""A device's value of energy counts only what its groups (such as a feeder) leave it to make up for energy in other slots.

Otherwise, a battery behind a feeder that is full later is taken to make up for energy there, and it saves energy it cannot use, or gives away energy it cannot get back.
Its value of a MW more could then exceed its value of a MW less, which bends its curve where the curve builder does not look (see ``StorageScheduler.CHECK_CURVE_SEGMENTS``).
"""

from __future__ import annotations

from datetime import timedelta

import numpy as np
import pandas as pd
import pytest

from flexmeasures.data.models.generic_assets import GenericAsset
from flexmeasures.data.models.planning.storage import StorageScheduler
from flexmeasures.data.models.planning.tests.test_reaction import (
    START,
    _battery_flex_model,
    _build_site,
    _compute_reaction,
)
from flexmeasures.data.models.planning.tests.test_response_curve import evaluate
from flexmeasures.data.models.time_series import Sensor

#: Every test runs under each solver backend (see conftest).
RUN_UNDER_EACH_SOLVER = True


def _sensors(db, site: GenericAsset, *names: str) -> list[Sensor]:
    """The site's sensors by these names, which a run under another solver may have made already."""
    existing = {sensor.name: sensor for sensor in site.sensors}
    if names[0] in existing:
        return [existing[name] for name in names]
    sensors = [
        Sensor(
            name=name,
            generic_asset=site,
            unit="MW",
            event_resolution=timedelta(hours=1),
        )
        for name in names
    ]
    db.session.add_all(sensors)
    db.session.commit()
    return sensors


#: The limits of an 8 kW feeder.
FEEDER_LIMITS = pytest.mark.parametrize(
    "feeder_limits",
    [
        {"power-capacity": "8 kW"},
        {
            "power-capacity": "50 kW",
            "consumption-capacity": "8 kW",
            "production-capacity": "8 kW",
        },
    ],
    ids=["hard", "breach-priced"],
)


@FEEDER_LIMITS
def test_a_battery_behind_a_full_feeder_saves_no_energy_it_cannot_use_later(
    app, db, no_value_after_the_schedule, feeder_limits
):
    """A 10 kW battery behind an 8 kW feeder discharges 4 kW into a 60 EUR/MWh hour, charges 8 kW of sun, and discharges 8 kW at 100 EUR/MWh.

    That takes all its energy (4 kWh at the start and 8 kWh of sun), and its feeder is full in the last two hours.
    If the load turns out 2 kW lower in the first hour, the battery keeps its plan, and the site exports 2 kW at 10 EUR/MWh:
    the battery itself could discharge 2 kW more in the last hour, but its feeder cannot take that,
    so keeping the energy would only let it charge 2 kW less sun, which earns 5 EUR/MWh.
    If the load turns out 2 kW higher, the battery keeps its plan as well, as it has no more energy in the first hour.
    """
    site, battery, load, prices, end = _build_site(
        db,
        site_name=f"Battery behind a full feeder ({len(feeder_limits)} limits)",
        consumption_prices=[60, 60, 100],
        production_prices=[10, 5, 5],
        load_kw=[4, -20, 20],
        n_hours=3,
    )
    (feeder,) = _sensors(db, site, "feeder")
    rules = _compute_reaction(
        site,
        battery,
        load,
        prices,
        end,
        site_power_capacity="100 kW",
        flex_model=[
            _battery_flex_model(
                battery, **{"soc-at-start": "0.004 MWh", "group": {"sensor": feeder.id}}
            ),
            {"sensor": feeder.id, **feeder_limits},
        ],
    )
    data = rules[battery.id]["data"]
    assert list(data["p"]) == pytest.approx([-0.004, 0.008, -0.008], abs=1e-6)
    curve = data["curve"].iloc[0]
    setpoints = [
        -0.004 if curve is None else evaluate(curve, deviation)
        for deviation in (-0.002, 0, 0.002)
    ]
    assert setpoints == pytest.approx([-0.004] * 3, abs=1e-6)


@FEEDER_LIMITS
@pytest.mark.parametrize("own_efficiencies", [False, True])
def test_a_battery_saves_no_energy_for_an_hour_in_which_its_feeder_is_full(
    app, db, no_value_after_the_schedule, feeder_limits, own_efficiencies
):
    """A 10 kW battery behind an 8 kW feeder discharges 4 kW into a 60 EUR/MWh hour, and its other 8 kWh into a 100 EUR/MWh hour.

    If the load turns out 2 kW lower in the first hour, the battery keeps its plan, and the site exports 2 kW at 10 EUR/MWh, as its feeder is full in the dear hour.
    That also holds for a battery that states its efficiencies per operation mode, whose curve weighs re-planning all later hours (see ``StorageScheduler._device_setpoint_costs``).
    """
    site, battery, load, prices, end = _build_site(
        db,
        site_name=f"Battery with a dear hour ({len(feeder_limits)} limits, {own_efficiencies})",
        consumption_prices=[60, 100],
        production_prices=[10, 5],
        load_kw=[4, 20],
        n_hours=2,
    )
    (feeder,) = _sensors(db, site, "feeder")
    fields = {"soc-at-start": "0.012 MWh", "group": {"sensor": feeder.id}}
    if own_efficiencies:
        fields["operation-modes"] = [
            {
                "consumption-range": ["0 kW", "10 kW"],
                "charging-efficiency": "100%",
                "production-range": ["0 kW", "10 kW"],
                "discharging-efficiency": "100%",
            }
        ]
    rules = _compute_reaction(
        site,
        battery,
        load,
        prices,
        end,
        site_power_capacity="100 kW",
        flex_model=[
            _battery_flex_model(battery, **fields),
            {"sensor": feeder.id, **feeder_limits},
        ],
    )
    data = rules[battery.id]["data"]
    assert list(data["p"]) == pytest.approx([-0.004, -0.008], abs=1e-6)
    curve = data["curve"].iloc[0]
    setpoint = -0.004 if curve is None else evaluate(curve, -0.002)
    assert setpoint == pytest.approx(-0.004, abs=1e-6)


@pytest.mark.parametrize(
    "feeder_limits",
    [
        {"power-capacity": "4 kW"},
        {
            "power-capacity": "50 kW",
            "consumption-capacity": "4 kW",
            "production-capacity": "4 kW",
        },
    ],
    ids=["hard", "breach-priced"],
)
@pytest.mark.parametrize("own_efficiencies", [False, True])
@pytest.mark.parametrize(
    "soc_kwh, cheap_hour_kw, setpoint_kw",
    [(20, -8, -4), (18, -6, -2)],
    ids=["feeder full later", "room later"],
)
def test_a_battery_with_a_share_counts_on_its_share_of_the_room_later(
    app,
    db,
    no_value_after_the_schedule,
    feeder_limits,
    own_efficiencies,
    soc_kwh,
    cheap_hour_kw,
    setpoint_kw,
):
    """Half of a 10 kW battery's power counts towards a 4 kW feeder, so the feeder is full once the battery runs at 8 kW.

    The battery discharges 4 kW into a 60 EUR/MWh hour, what it has left into a 50 EUR/MWh hour, and 8 kW into a 100 EUR/MWh hour.
    If the load turns out 2 kW lower in the first hour, saving that energy for the second hour beats exporting it at 10 EUR/MWh:

    - with 20 kWh, the battery already runs at 8 kW in the second hour, so its feeder has no room for more, and it keeps its plan;
    - with 18 kWh, it runs at 6 kW there, so its feeder has room for 2 kW more of the battery's power, and it saves the 2 kW.
      Counting its power in full, the feeder would seem full already.
    """
    site, battery, load, prices, end = _build_site(
        db,
        site_name="Battery with half its power behind a feeder",
        consumption_prices=[60, 50, 100],
        production_prices=[10, 5, 5],
        load_kw=[4, 20, 20],
        n_hours=3,
    )
    (feeder,) = _sensors(db, site, "feeder")
    fields = {
        "soc-at-start": f"{soc_kwh / 1000} MWh",
        "group": [{"sensor": feeder.id, "share": "1/2"}],
    }
    if own_efficiencies:
        fields["operation-modes"] = [
            {
                "consumption-range": ["0 kW", "10 kW"],
                "charging-efficiency": "100%",
                "production-range": ["0 kW", "10 kW"],
                "discharging-efficiency": "100%",
            }
        ]
    rules = _compute_reaction(
        site,
        battery,
        load,
        prices,
        end,
        site_power_capacity="100 kW",
        flex_model=[
            _battery_flex_model(battery, **fields),
            {"sensor": feeder.id, **feeder_limits},
        ],
    )
    data = rules[battery.id]["data"]
    assert list(data["p"]) == pytest.approx(
        [-0.004, cheap_hour_kw / 1000, -0.008], abs=1e-6
    )
    curve = data["curve"].iloc[0]
    setpoint = -0.004 if curve is None else evaluate(curve, -0.002)
    assert setpoint == pytest.approx(setpoint_kw / 1000, abs=1e-6)


@pytest.mark.parametrize("seed", [0, 3, 16])
def test_curves_of_batteries_behind_feeders_miss_no_breakpoint(app, db, seed):
    """Three batteries of different efficiencies behind two 8 kW feeders, with sun in the first hours and load in the last: every curve passes the check of its segments.

    For no battery and slot is a MW more worth more than a MW less, so each curve's cost is convex, as the curve builder counts on.
    """
    rng = np.random.default_rng(seed)
    prices = [float(price) for price in rng.integers(40, 130, 6)]
    sun, load = int(rng.integers(6, 25)), int(rng.integers(6, 20))
    if seed == 0:
        prices, sun, load = [50.0, 60.0, 90.0, 120.0, 70.0, 40.0], 20, 16
    site, first, net, price_fields, end = _build_site(
        db,
        site_name=f"Batteries behind feeders {seed}",
        consumption_prices=prices,
        production_prices="5 EUR/MWh",
        load_kw=[-sun] * 3 + [load] * 3,
        n_hours=6,
    )
    second, third, feeder_1, feeder_2 = _sensors(
        db, site, "battery 2", "battery 3", "feeder 1", "feeder 2"
    )
    assert StorageScheduler.CHECK_CURVE_SEGMENTS, "the tests check every curve"
    rules = _compute_reaction(
        site,
        first,
        net,
        price_fields,
        end,
        site_power_capacity="100 kW",
        flex_model=[
            _battery_flex_model(
                sensor,
                **{
                    "soc-at-start": "0 MWh",
                    "soc-max": "0.04 MWh",
                    "roundtrip-efficiency": efficiency,
                    "group": {"sensor": feeder.id},
                },
            )
            for sensor, efficiency, feeder in (
                (first, "90%", feeder_1),
                (second, "85%", feeder_1),
                (third, "80%", feeder_2),
            )
        ]
        + [
            {"sensor": feeder.id, "power-capacity": "8 kW"}
            for feeder in (feeder_1, feeder_2)
        ],
        start=pd.Timestamp(START),
    )
    assert len(rules) == 3


def test_the_room_a_group_leaves_to_make_up_for_energy():
    """A device planned at 2 MW that can move from -5 to 5 MW, in five slots with one limit each."""
    limits = [
        [],  # a hard capacity, given apart
        [(4.0, 100.0, "group:1", 1)],  # a breach-priced maximum above the plan
        [(2.0, 100.0, "group:1", 1)],  # one at the plan
        [(1.0, 100.0, "group:1", 1)],  # one the plan crosses
        [(2.0, 100.0, "group:1", -1)],  # a breach-priced minimum at the plan
    ]
    low, high, price_below, price_above = StorageScheduler._exchange_room_in_groups(
        np.full(5, 2.0),
        np.full(5, -5.0),
        np.full(5, 5.0),
        limits,
        np.array([-1.0] + [-np.inf] * 4),
        np.array([3.0] + [np.inf] * 4),
        1e-6,
    )
    assert list(low) == [-1, -5, -5, -5, -5]
    assert list(high) == [3, 4, 5, 5, 5]
    # A MW less saves the breach price only where the plan crosses the maximum, and costs it at the minimum.
    assert list(price_below) == [0, 0, 0, 100, -100]
    assert list(price_above) == [0, 0, 100, 100, 0]
