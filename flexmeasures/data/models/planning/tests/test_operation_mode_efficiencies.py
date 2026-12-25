"""Tests for operation modes that convert at a charging and discharging efficiency of their own."""

from __future__ import annotations

from datetime import timedelta
from itertools import product
from uuid import uuid4

import numpy as np
import pandas as pd
import pytest
from marshmallow import ValidationError

from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType
from flexmeasures.data.models.planning import FlowCommitment, StockCommitment
from flexmeasures.data.models.planning.linear_optimization import device_scheduler
from flexmeasures.data.models.planning.scheduling_problem import (
    PowerBand,
    banded_stock_change_interval,
    commitment_deviation_bounds,
    prepare_scheduling_problem,
)
from flexmeasures.data.models.planning.soc_projection import (
    efficiencies_at_fastest_stock_change,
)
from flexmeasures.data.models.planning.storage import StorageScheduler
from flexmeasures.data.models.planning.utils import initialize_index
from flexmeasures.data.models.time_series import Sensor, TimedBelief
from flexmeasures.data.schemas.scheduling.storage import (
    OperationModeSchema,
    StorageFlexModelSchema,
)
from flexmeasures.data.services.utils import get_or_create_model

#: Run every test in this module under both scheduler backends (see conftest).
RUN_UNDER_EACH_SOLVER = True

START = pd.Timestamp("2026-01-01T00:00+01")
RESOLUTION = timedelta(hours=1)

#: A heat pump of 1.2 kW yielding 4.2 kW of heat, with a resistive backup heater of 3 kW next to it.
OFF = PowerBand(0, 0)
COMPRESSOR = PowerBand(1.2, 1.2, up_efficiency=4.2 / 1.2)
COMPRESSOR_AND_BACKUP = PowerBand(4.2, 4.2, up_efficiency=7.2 / 4.2)


def _problem(
    prices: list[float],
    *,
    power: tuple[float, float],
    stock: tuple[float, float] = (0, 100),
    initial_stock: float = 0,
    usage: list[float] | float = 0,
    end_stock: float | None = None,
    efficiency: float = 1,
    bands: list[PowerBand] | None = None,
) -> dict:
    """The arguments of ``device_scheduler`` for one storage device, with hourly steps and one price per step for consumption and production."""
    index = initialize_index(START, START + len(prices) * RESOLUTION, RESOLUTION)
    device_constraints = pd.DataFrame(
        {
            "min": stock[0] - initial_stock,
            "max": stock[1] - initial_stock,
            "equals": np.nan,
            "derivative min": power[0],
            "derivative max": power[1],
            "derivative equals": np.nan,
            "derivative up efficiency": efficiency,
            "derivative down efficiency": efficiency,
            "stock delta": -np.asarray(usage, dtype=float) * np.ones(len(prices)),
        },
        index=index,
    )
    if end_stock is not None:
        device_constraints.iloc[-1, device_constraints.columns.get_loc("equals")] = (
            end_stock - initial_stock
        )
    return dict(
        device_constraints=[device_constraints],
        ems_constraints=pd.DataFrame(
            {"derivative min": -100, "derivative max": 100}, index=index
        ),
        commitments=[
            FlowCommitment(
                name="energy",
                index=index,
                quantity=0,
                upwards_deviation_price=pd.Series(prices, index=index, dtype=float),
                downwards_deviation_price=pd.Series(prices, index=index, dtype=float),
            )
        ],
        initial_stock=[initial_stock],
        device_power_bands=[bands],
    )


def _solve(**arguments) -> tuple[np.ndarray, float]:
    schedule, costs, results, _ = device_scheduler(**arguments)
    assert "optimal" in str(results.solver.termination_condition)
    return schedule[0].to_numpy(), costs


def test_heat_pump_runs_its_backup_only_where_the_compressor_falls_short():
    """Without room in the buffer, each hour's heat demand dictates the mode, which no single efficiency for the device could meet."""
    power, _ = _solve(
        **_problem(
            [1, 1, 1, 1],
            power=(0, 5),
            stock=(0, 0),
            usage=[4.2, 0, 7.2, 4.2],
            bands=[OFF, COMPRESSOR, COMPRESSOR_AND_BACKUP],
        )
    )
    np.testing.assert_allclose(power, [1.2, 0, 4.2, 1.2], atol=1e-6)


def test_heat_pump_preheats_with_its_compressor_to_save_on_backup():
    """With room in the buffer, the plan weighs both modes at what they yield, and runs the backup in the cheaper of the hours it can run it in."""
    power, costs = _solve(
        **_problem(
            [1, 1, 2],
            power=(0, 5),
            stock=(0, 4.2),
            usage=[0, 7.2, 7.2],
            bands=[OFF, COMPRESSOR, COMPRESSOR_AND_BACKUP],
        )
    )
    np.testing.assert_allclose(power, [1.2, 4.2, 1.2], atol=1e-6)
    assert costs == pytest.approx(7.8)


#: A storage device that loses half at low power, and a tenth at high power.
LOW_AND_FULL_POWER_CHARGING = [
    PowerBand(0, 0.2, up_efficiency=0.5),
    PowerBand(0.4, 1, up_efficiency=0.9),
]
LOW_AND_FULL_POWER_DISCHARGING = [
    PowerBand(-0.2, 0, down_efficiency=0.5),
    PowerBand(-1, -0.2, down_efficiency=0.9),
]


@pytest.mark.parametrize(
    ["end_stock", "expected_power"],
    [
        # What full power leaves to be charged takes 0.1 MW at low power, rather than the 0.056 MW it would take at the full-power efficiency;
        # running both hours in the efficient mode instead would move too much power to the second hour.
        (0.95, [1, 0.1, 0]),
        # Full power in both hours charges more per MW, also where the second hour is a bit more expensive.
        (1.35, [1, 0.5, 0]),
    ],
)
def test_charging_at_low_power_is_less_efficient(end_stock, expected_power):
    power, _ = _solve(
        **_problem(
            [1, 1.2, 10],
            power=(0, 1),
            end_stock=end_stock,
            bands=LOW_AND_FULL_POWER_CHARGING,
        )
    )
    np.testing.assert_allclose(power, expected_power, atol=1e-6)


def test_discharging_at_low_power_is_less_efficient():
    """Selling 0.45 MW takes 0.5 MWh out of the stock, and the 0.1 MWh that is left yields only half of it."""
    power, costs = _solve(
        **_problem(
            [3, 10],
            power=(-0.45, 0),
            initial_stock=0.6,
            bands=LOW_AND_FULL_POWER_DISCHARGING,
        )
    )
    np.testing.assert_allclose(power, [-0.05, -0.45], atol=1e-6)
    assert costs == pytest.approx(-4.65)


def test_mode_without_own_efficiency_converts_at_that_of_the_device():
    """The second mode charges at the device's 80%, so it takes 0.5 MW to charge 0.4 MWh."""
    power, _ = _solve(
        **_problem(
            [1],
            power=(0, 1),
            end_stock=0.4,
            efficiency=0.8,
            bands=[PowerBand(0, 0.2, up_efficiency=0.5), PowerBand(0.2, 1)],
        )
    )
    np.testing.assert_allclose(power, [0.5], atol=1e-6)


def test_mode_efficiency_may_vary_over_time():
    """The device charges in the hour in which its mode is efficient, rather than in the cheaper hour."""
    power, _ = _solve(
        **_problem(
            [1, 1.5],
            power=(0, 1),
            end_stock=0.8,
            bands=[OFF, PowerBand(0.1, 1, up_efficiency=(0.4, 0.8))],
        )
    )
    np.testing.assert_allclose(power, [0, 1], atol=1e-6)


@pytest.mark.parametrize("seed", range(8))
def test_plan_is_the_best_over_all_sequences_of_modes(seed):
    """The solver finds the same costs as trying every sequence of modes, each as a problem without modes.

    Given a sequence of modes, the device is an ordinary one, with the power limits and efficiencies of the mode it runs in at each step.
    Deviating downwards pays more than deviating upwards costs, so the commitments' big-Ms are at play, too.
    """
    rng = np.random.default_rng(seed)
    n = 3
    bands = [
        PowerBand(-0.3, 0.4, rng.uniform(0.3, 1), rng.uniform(0.3, 1)),
        PowerBand(0.5, 1, up_efficiency=tuple(rng.uniform(0.5, 3, n))),
        PowerBand(-1, -0.4, down_efficiency=rng.uniform(0.5, 1)),
    ]

    def problem(**kwargs) -> dict:
        prices = np.random.default_rng(seed).uniform(-2, 10, n)
        usage = np.random.default_rng(seed + 100).uniform(-0.1, 0.5, n)
        arguments = _problem(
            list(prices),
            power=(-1, 1),
            stock=(0, 2),
            initial_stock=1,
            usage=list(usage),
            efficiency=0.9,
            **kwargs,
        )
        index = arguments["ems_constraints"].index
        arguments["commitments"] += [
            StockCommitment(
                name="stock",
                index=index,
                quantity=0.2,
                upwards_deviation_price=0.5,
                downwards_deviation_price=1.5,
                device=pd.Series(0, index=index),
            )
        ]
        return arguments

    _, costs = _solve(**problem(bands=bands))

    cheapest = np.inf
    for sequence in product(bands, repeat=n):
        arguments = problem()
        constraints = arguments["device_constraints"][0]
        constraints["derivative min"] = [band.min for band in sequence]
        constraints["derivative max"] = [band.max for band in sequence]
        for column, own in (
            ("derivative up efficiency", "up_efficiency"),
            ("derivative down efficiency", "down_efficiency"),
        ):
            constraints[column] = [
                0.9 if value is None else np.broadcast_to(value, n)[j]
                for j, value in enumerate(getattr(band, own) for band in sequence)
            ]
        _, costs_of_sequence, results, _ = device_scheduler(**arguments)
        if "optimal" in str(results.solver.termination_condition):
            cheapest = min(cheapest, costs_of_sequence)
    assert np.isfinite(cheapest)
    assert costs == pytest.approx(cheapest, abs=1e-6)


def test_only_devices_with_mode_efficiencies_get_power_variables_per_band():
    """Devices without modes, or with modes that all convert at the device's own efficiency, keep the model they had."""

    def converting_bands(bands):
        arguments = _problem([1, 1], power=(0, 5), bands=bands)
        return prepare_scheduling_problem(**arguments).converting_bands

    assert converting_bands(None) == {}
    assert converting_bands([(0, 0), (1, 2)]) == {}
    assert converting_bands([PowerBand(0, 0), PowerBand(1, 2)]) == {}
    assert list(converting_bands([OFF, COMPRESSOR])) == [0]


@pytest.mark.parametrize(
    ["band", "message"],
    [
        (PowerBand(0, 1, up_efficiency=-0.1), "cannot be negative"),
        (PowerBand(0, 1, up_efficiency=(0.9, np.nan)), "cannot be negative"),
        (PowerBand(-1, 0, down_efficiency=0), "must be positive"),
        (PowerBand(0, 1, up_efficiency=(0.9, 0.9, 0.9)), "3 values, for 2 time steps"),
    ],
)
def test_senseless_efficiencies_are_refused(band, message):
    with pytest.raises(ValueError, match=message):
        device_scheduler(**_problem([1, 1], power=(-1, 1), bands=[band]))


def test_stock_change_interval_takes_the_mode_that_moves_the_stock_the_most():
    """The compressor alone would yield more per kW, but the backup yields more in total; within 2 kW, only the compressor fits."""
    bands = [
        band._replace(up_efficiency=band.up_efficiency or 1, down_efficiency=1)
        for band in (OFF, COMPRESSOR, COMPRESSOR_AND_BACKUP)
    ]
    lowest, highest = banded_stock_change_interval(
        bands, np.array([0, 0, 1, 2]), np.array([5, 2, 2, 3])
    )
    np.testing.assert_allclose(lowest, [0, 0, 4.2, -np.inf])
    np.testing.assert_allclose(highest, [7.2, 4.2, 4.2, np.inf])


def test_loose_big_m_covers_what_the_modes_can_yield():
    """The big-M to fall back on is no tighter than the derived one, also where the modes yield more than the device's power."""
    arguments = _problem(
        [1] * 4, power=(0, 5), bands=[OFF, COMPRESSOR, COMPRESSOR_AND_BACKUP]
    )
    index = arguments["ems_constraints"].index
    arguments["commitments"] = [
        StockCommitment(
            name="stock",
            index=index,
            quantity=0,
            upwards_deviation_price=1,
            downwards_deviation_price=2,
            device=pd.Series(0, index=index),
        )
    ]
    problem = prepare_scheduling_problem(**arguments)
    # Derived from the modes: 7.2 per step, over 4 steps
    assert max(commitment_deviation_bounds(problem)) == pytest.approx(28.8)
    assert problem.loose_Mc >= 28.8


# --- schema ---------------------------------------------------------------------


def test_schema_accepts_the_formats_of_the_device_level_fields():
    mode = OperationModeSchema().load(
        {
            "consumption-range": ["0 kW", "1 kW"],
            "production-range": ["0 kW", "1 kW"],
            "charging-efficiency": "350%",
            "discharging-efficiency": 0.9,
        }
    )
    assert mode["charging_efficiency"].to("dimensionless").magnitude == pytest.approx(
        3.5
    )
    assert mode["discharging_efficiency"].to(
        "dimensionless"
    ).magnitude == pytest.approx(0.9)


@pytest.mark.parametrize(
    ["mode", "field"],
    [
        (
            {"production-range": ["0 kW", "1 kW"], "charging-efficiency": "90%"},
            "charging-efficiency",
        ),
        (
            {"consumption-range": ["0 kW", "1 kW"], "discharging-efficiency": "90%"},
            "discharging-efficiency",
        ),
        (
            {"consumption-range": ["0 kW", "1 kW"], "charging-efficiency": "-1%"},
            "charging-efficiency",
        ),
        (
            {"production-range": ["0 kW", "1 kW"], "discharging-efficiency": "0%"},
            "discharging-efficiency",
        ),
    ],
)
def test_schema_refuses_an_efficiency_that_makes_no_sense(mode, field):
    with pytest.raises(ValidationError) as exc_info:
        OperationModeSchema().load(mode)
    assert list(exc_info.value.messages) == [field]


def test_schema_accepts_reaction_rules_for_modes_with_their_own_efficiency(app):
    flex_model = {
        "react": True,
        "operation-modes": [
            {"consumption-range": ["0 kW", "1 kW"], "charging-efficiency": "90%"}
        ],
    }
    loaded = StorageFlexModelSchema(start=START, sensor=None).load(flex_model)
    assert loaded["react"] is True
    assert "charging_efficiency" in loaded["operation_modes"][0]


# --- storage scheduler ----------------------------------------------------------


@pytest.fixture
def heating_site(db):
    """A site of its own per test, with a heat pump's power and state-of-charge sensor, and a sensor for the efficiency of its compressor.

    The efficiency is recorded for the first two hours only, at 200%.
    """
    name = f"heating site {uuid4().hex[:8]}"
    asset_type = get_or_create_model(GenericAssetType, name="heating test asset")
    site = GenericAsset(name=name, generic_asset_type=asset_type, flex_context={})
    db.session.add(site)
    db.session.flush()
    heat_pump = GenericAsset(
        name=f"{name} heat pump", generic_asset_type=asset_type, parent_asset_id=site.id
    )
    db.session.add(heat_pump)
    sensors = dict(
        power=Sensor(
            "power", unit="kW", event_resolution=RESOLUTION, generic_asset=heat_pump
        ),
        soc=Sensor(
            "soc", unit="kWh", event_resolution=timedelta(0), generic_asset=heat_pump
        ),
        efficiency=Sensor(
            "COP", unit="%", event_resolution=RESOLUTION, generic_asset=heat_pump
        ),
    )
    db.session.add_all(sensors.values())
    source = get_or_create_model(DataSource, name="COP forecaster", type="forecaster")
    db.session.add_all(
        TimedBelief(
            sensor=sensors["efficiency"],
            source=source,
            event_start=START + h * RESOLUTION,
            belief_time=START - RESOLUTION,
            event_value=200,
        )
        for h in range(2)
    )
    db.session.commit()
    return site, sensors


def _schedule(
    site,
    sensors,
    flex_model: dict,
    n_hours: int = 4,
    prices: str | list[dict] = "100 EUR/MWh",
) -> tuple[np.ndarray, np.ndarray, dict]:
    """Schedule the heat pump: its power (kW), its state of charge (kWh, one value more) and all results by name."""
    results = StorageScheduler(
        asset_or_sensor=site,
        start=START,
        end=START + n_hours * RESOLUTION,
        resolution=RESOLUTION,
        belief_time=START,
        flex_model=[
            {
                "sensor": sensors["power"].id,
                "state-of-charge": {"sensor": sensors["soc"].id},
                "soc-min": "0 kWh",
                "power-capacity": "5 kW",
                "production-capacity": "0 kW",
                **flex_model,
            }
        ],
        flex_context={
            "consumption-price": prices,
            "production-price": prices,
            "site-power-capacity": "100 kW",
        },
        return_multiple=True,
    ).compute()
    by_name = {result["name"]: result for result in results}
    return (
        by_name["storage_schedule"]["data"].to_numpy(),
        by_name["state_of_charge"]["data"].to_numpy(),
        by_name,
    )


HEAT_PUMP_MODES = [
    {"consumption-range": ["0 kW", "0 kW"]},
    {"consumption-range": ["1.2 kW", "1.2 kW"], "charging-efficiency": "350%"},
    {
        "consumption-range": ["4.2 kW", "4.2 kW"],
        "charging-efficiency": f"{100 * 7.2 / 4.2} %",
    },
]


def test_stored_soc_follows_the_modes_of_the_plan(heating_site):
    """The state of charge rises by what each mode yields, and never drops below its minimum or exceeds its maximum."""
    power, soc, _ = _schedule(
        *heating_site,
        {
            "soc-at-start": "2 kWh",
            "soc-max": "2 kWh",
            "soc-usage": ["5.7 kW"],
            "operation-modes": HEAT_PUMP_MODES,
        },
    )
    np.testing.assert_allclose(power, [1.2, 4.2, 1.2, 4.2], atol=1e-4)
    np.testing.assert_allclose(soc, [2, 0.5, 2, 0.5, 2], atol=1e-4)


def test_stored_soc_follows_the_planned_one_of_overlapping_modes(heating_site):
    """Two modes with the same power range: paid to consume, the plan runs in the one that fills the buffer the least.

    The planned power does not tell the modes apart, so the state of charge must come from the mode the solver chose.
    """
    power, soc, _ = _schedule(
        *heating_site,
        {
            "soc-at-start": "0 kWh",
            "soc-max": "10 kWh",
            "operation-modes": [
                {
                    "consumption-range": ["0 kW", "5 kW"],
                    "charging-efficiency": "100%",
                },
                {"consumption-range": ["0 kW", "5 kW"], "charging-efficiency": "50%"},
            ],
        },
        prices="-100 EUR/MWh",
    )
    np.testing.assert_allclose(power, [5, 5, 5, 5], atol=1e-4)
    np.testing.assert_allclose(soc, [0, 2.5, 5, 7.5, 10], atol=1e-4)


def test_react_on_the_asset_goes_with_mode_efficiencies(heating_site, db):
    """The heat pump's asset opts in to reaction rules, while the trigger gives its modes."""
    site, sensors = heating_site
    heat_pump = sensors["power"].generic_asset
    heat_pump.flex_model = {"react": True}
    db.session.commit()
    _, _, results = _schedule(
        site,
        sensors,
        {
            "soc-at-start": "2 kWh",
            "soc-max": "8 kWh",
            "soc-usage": ["5.7 kW"],
            "operation-modes": HEAT_PUMP_MODES,
        },
    )
    rule = results["reaction_rule"]
    assert rule["sensor"] == sensors["power"]
    assert rule["data"]["curve"].notna().any()


def test_mode_efficiency_from_a_sensor_falls_back_on_that_of_the_device(heating_site):
    """The recorded 200% holds for the first two hours, and the device's 400% afterwards."""
    site, sensors = heating_site
    power, soc, _ = _schedule(
        site,
        sensors,
        {
            "soc-at-start": "0 kWh",
            "soc-max": "0 kWh",
            "soc-usage": ["4 kW"],
            "charging-efficiency": "400%",
            "operation-modes": [
                {
                    "consumption-range": ["0 kW", "5 kW"],
                    "charging-efficiency": {"sensor": sensors["efficiency"].id},
                },
            ],
        },
    )
    np.testing.assert_allclose(power, [2, 2, 1, 1], atol=1e-4)
    np.testing.assert_allclose(soc, 0, atol=1e-4)


def test_mode_efficiency_replaces_the_share_of_the_roundtrip_efficiency(heating_site):
    """The roundtrip efficiency of 64% gives 80% either way, which the mode that charges replaces by 50%."""
    power, soc, _ = _schedule(
        *heating_site,
        {
            "soc-at-start": "0 kWh",
            "soc-max": "1 kWh",
            "soc-targets": [
                {"datetime": (START + RESOLUTION).isoformat(), "value": "1 kWh"},
                {"datetime": (START + 2 * RESOLUTION).isoformat(), "value": "0 kWh"},
            ],
            "consumption-capacity": "5 kW",
            "production-capacity": "5 kW",
            "roundtrip-efficiency": "64%",
            "operation-modes": [
                {"consumption-range": ["0 kW", "5 kW"], "charging-efficiency": "50%"},
                {"production-range": ["0 kW", "5 kW"]},
            ],
        },
        n_hours=2,
    )
    np.testing.assert_allclose(power, [2, -0.8], atol=1e-4)
    np.testing.assert_allclose(soc, [0, 1, 0], atol=1e-4)


def test_unresolved_soc_minima_follow_the_modes_of_the_plan(heating_site):
    """An hour with backup reaches 7.2 kWh, which leaves 0.8 kWh of the minimum unmet."""
    power, _, results = _schedule(
        *heating_site,
        {
            "soc-at-start": "0 kWh",
            "soc-max": "20 kWh",
            "soc-minima": [
                {"datetime": (START + RESOLUTION).isoformat(), "value": "8 kWh"}
            ],
            "operation-modes": HEAT_PUMP_MODES,
        },
        n_hours=1,
    )
    np.testing.assert_allclose(power, [4.2], atol=1e-4)
    assert "'violation': '0.8 kWh'" in str(results["scheduling_result"])


def test_soc_target_between_ticks_is_projected_at_the_rate_of_the_fastest_mode(
    heating_site,
):
    """At most 3.6 kWh can be charged in the half hour before the target, so 6.4 kWh of the 10 kWh must be there an hour before the end.

    So the backup runs in the first hour, although the second one is cheaper.
    Taking the device's 350% at its full capacity instead would call for 1.25 kWh only, which the compressor meets.
    """
    prices = [
        {
            "start": (START + h * RESOLUTION).isoformat(),
            "duration": "PT1H",
            "value": f"{price} EUR/MWh",
        }
        for h, price in enumerate([100, 50])
    ]
    _, soc, _ = _schedule(
        *heating_site,
        {
            "soc-at-start": "0 kWh",
            "soc-max": "20 kWh",
            "soc-minima": [
                {
                    "datetime": (START + 1.5 * RESOLUTION).isoformat(),
                    "value": "10 kWh",
                }
            ],
            "charging-efficiency": "350%",
            "operation-modes": HEAT_PUMP_MODES,
        },
        n_hours=2,
        prices=prices,
    )
    np.testing.assert_allclose(soc, [0, 7.2, 11.4], atol=1e-4)


def test_efficiencies_at_fastest_stock_change():
    index = initialize_index(START, START + 3 * RESOLUTION, RESOLUTION)
    charging, discharging = efficiencies_at_fastest_stock_change(
        [
            PowerBand(1.2, 1.2, (3.5,) * 3, (1.0,) * 3),
            PowerBand(4.2, 4.2, (7.2 / 4.2,) * 3, (1.0,) * 3),
        ],
        consumption_capacity=pd.Series([5, 1.2, 0], index=index, dtype=float),
        production_capacity=pd.Series([5, 1.2, 0], index=index, dtype=float),
    )
    np.testing.assert_allclose(charging, [7.2 / 5, 3.5, np.nan])
    np.testing.assert_allclose(discharging, [np.inf, np.inf, np.nan])


def test_modes_that_do_not_fit_the_capacity_do_not_count_as_the_fastest():
    """With 2 kW to spare, neither the backup (from 4.2 kW) nor discharging at full power (from 3 kW) can run, however fast they would be."""
    index = initialize_index(START, START + 2 * RESOLUTION, RESOLUTION)
    capacity = pd.Series([5, 2], index=index, dtype=float)
    charging, discharging = efficiencies_at_fastest_stock_change(
        [
            PowerBand(-1, 1, (1.0,) * 2, (0.5,) * 2),
            PowerBand(4.2, 4.2, (7.2 / 4.2,) * 2, (1.0,) * 2),
            PowerBand(-5, -3, (1.0,) * 2, (0.8,) * 2),
        ],
        consumption_capacity=capacity,
        production_capacity=capacity,
    )
    # Rates of 7.2 and 1 when charging, and of 5 / 0.8 and 1 / 0.5 when discharging
    np.testing.assert_allclose(charging, [7.2 / 5, 1 / 2])
    np.testing.assert_allclose(discharging, [0.8, 2 / 2])


def test_soc_target_between_ticks_counts_only_modes_that_fit_the_capacity(heating_site):
    """The efficient mode needs 4 kW, while only 3 kW may be consumed, so at most 1 kWh can be charged in the half hour before the target.

    So 2 kWh must be there after the first hour, although the second one is cheaper.
    """
    prices = [
        {
            "start": (START + h * RESOLUTION).isoformat(),
            "duration": "PT1H",
            "value": f"{price} EUR/MWh",
        }
        for h, price in enumerate([100, 50])
    ]
    _, soc, _ = _schedule(
        *heating_site,
        {
            "soc-at-start": "0 kWh",
            "soc-max": "30 kWh",
            "consumption-capacity": "3 kW",
            "soc-minima": [
                {
                    "datetime": (START + 1.5 * RESOLUTION).isoformat(),
                    "value": "3 kWh",
                }
            ],
            "operation-modes": [
                {"consumption-range": ["0 kW", "2 kW"], "charging-efficiency": "100%"},
                {"consumption-range": ["4 kW", "5 kW"], "charging-efficiency": "300%"},
            ],
        },
        n_hours=2,
        prices=prices,
    )
    np.testing.assert_allclose(soc, [0, 2, 3], atol=1e-4)


def test_room_to_move_is_worked_out_per_mode(app):
    """Next to a reacting device, the room of a device that does not react itself still counts, in each of its modes at their own efficiency.

    The compressor runs, with room for 4 kWh more in the buffer:
    enough to switch on the backup (3 kWh more), whereas 4.2 kW at the compressor's efficiency would not fit.
    """
    index = initialize_index(START, START + RESOLUTION, RESOLUTION)
    bands = [
        band._replace(up_efficiency=(band.up_efficiency or 1,), down_efficiency=(1,))
        for band in (OFF, COMPRESSOR, COMPRESSOR_AND_BACKUP)
    ]
    constraints = pd.DataFrame(
        {
            "equals": np.nan,
            "min": 0,
            "max": 8.2,
            "efficiency": 1,
            "derivative equals": np.nan,
            "derivative min": 0,
            "derivative max": 5,
            # The efficiencies of the planned mode
            "derivative up efficiency": 3.5,
            "derivative down efficiency": 1,
            "stock delta": 0,
        },
        index=index,
    )
    constraints.attrs["operation_modes"] = bands
    scheduler = StorageScheduler.__new__(StorageScheduler)
    scheduler.stock_groups = {}

    def ranges():
        return scheduler._device_band_ranges(
            0,
            [pd.Series([1.2], index=index)],
            [constraints],
            [0],
            {"consumption-up", "consumption-down"},
            1e-6,
        )[0]

    assert ranges() == [(0, 0), (1.2, 1.2), (4.2, 4.2)]
    constraints["max"] = 7
    assert ranges() == [(0, 0), (1.2, 1.2)]
