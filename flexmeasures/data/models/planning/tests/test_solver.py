from __future__ import annotations

from datetime import datetime, timedelta
from unittest import mock
import pytest
import pytz
import logging

import numpy as np
import pandas as pd
from pandas.tseries.frequencies import to_offset
from sqlalchemy import select

from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.generic_assets import GenericAsset
from flexmeasures.data.models.time_series import TimedBelief
from flexmeasures.data.models.time_series import Sensor
from flexmeasures.data.models.planning import Scheduler
from flexmeasures.data.models.planning.exceptions import InfeasibleProblemException
from flexmeasures.data.models.planning.storage import (
    StorageScheduler,
    add_storage_constraints,
    validate_storage_constraints,
    build_device_soc_values,
)
from flexmeasures.data.models.planning.linear_optimization import device_scheduler
from flexmeasures.data.models.planning.tests.utils import (
    check_constraints,
    get_sensors_from_db,
    series_to_ts_specs,
)
from flexmeasures.data.models.planning.utils import (
    initialize_device_commitment,
    initialize_df,
    initialize_energy_commitment,
    initialize_index,
    initialize_series,
)
from flexmeasures.data.schemas.sensors import TimedEventSchema
from flexmeasures.utils.calculations import (
    apply_stock_changes_and_losses,
    integrate_time_series,
)
from flexmeasures.tests.utils import get_power_sensor, get_test_sensor
from flexmeasures.utils.time_utils import as_server_time
from flexmeasures.utils.unit_utils import convert_units, ur

from pyomo.environ import value

TOLERANCE = 0.00001


@pytest.mark.parametrize(
    "initial_stock, stock_deltas, expected_stocks, storage_efficiency",
    [
        (
            1000,
            [100, -100, -100, 100],
            [1000, 1089, 979.11, 870.3189, 960.615711],
            0.99,
        ),
        (
            2.5,
            [-0.5, -0.5, -0.5, -0.5],
            [2.5, 1.8, 1.17, 0.603, 0.0927],
            0.9,
        ),
    ],
)
def test_storage_loss_function(
    initial_stock, stock_deltas, expected_stocks, storage_efficiency
):
    stocks = apply_stock_changes_and_losses(
        initial_stock,
        stock_deltas,
        storage_efficiency=storage_efficiency,
        how="left",
        decimal_precision=6,
    )
    print(stocks)
    assert all(a == b for a, b in zip(stocks, expected_stocks))


@pytest.mark.parametrize("use_inflexible_device", [False, True])
@pytest.mark.parametrize(
    "battery_name, soc_at_start", [("Test battery", 2.5), ("Test small battery", 0.005)]
)
def test_battery_solver_day_1(
    setup_planning_test_data,
    add_battery_assets,
    add_inflexible_device_forecasts,
    use_inflexible_device,
    battery_name,
    soc_at_start,
    db,
):
    epex_da, battery = get_sensors_from_db(
        db, add_battery_assets, battery_name=battery_name
    )
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 1))
    end = tz.localize(datetime(2015, 1, 2))
    resolution = timedelta(minutes=15)
    scheduler: Scheduler = StorageScheduler(
        battery,
        start,
        end,
        resolution,
        flex_model={"soc-at-start": f"{soc_at_start} MWh"},
        flex_context={
            "inflexible-device-sensors": (
                [s.id for s in add_inflexible_device_forecasts.keys()]
                if use_inflexible_device
                else []
            ),
            "site-power-capacity": "2 MW",
        },
    )
    schedule = scheduler.compute()

    # Check if constraints were met
    check_constraints(battery, schedule, soc_at_start)


@pytest.mark.parametrize(
    "roundtrip_efficiency, storage_efficiency",
    [
        (1, 1),
        (1, 0.999),
        (1, 0.5),
        (0.99, 1),
        (0.01, 1),
    ],
)
def test_battery_solver_day_2(
    setup_planning_test_data,
    add_battery_assets,
    roundtrip_efficiency: float,
    storage_efficiency: float,
    db,
):
    """Check battery scheduling results for day 2, which is set up with
    8 expensive, then 8 cheap, then again 8 expensive hours.
    If efficiency losses aren't too bad, we expect the scheduler to:
    - completely discharge within the first 8 hours
    - completely charge within the next 8 hours
    - completely discharge within the last 8 hours
    If efficiency losses are bad, the price difference is not worth cycling the battery,
    and so we expect the scheduler to only:
    - completely discharge within the last 8 hours
    """
    _epex_da, battery = get_sensors_from_db(db, add_battery_assets)
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 2))
    end = tz.localize(datetime(2015, 1, 3))
    resolution = timedelta(minutes=15)
    soc_at_start = 2.5  # MWh
    soc_min = 0.5
    soc_max = 4.5
    scheduler = StorageScheduler(
        battery,
        start,
        end,
        resolution,
        flex_model={
            "soc-at-start": f"{soc_at_start} MWh",
            "soc-min": soc_min,
            "soc-max": soc_max,
            "roundtrip-efficiency": roundtrip_efficiency,
            "storage-efficiency": storage_efficiency,
            "prefer-curtailing-later": False,
        },
    )
    schedule = scheduler.compute()

    # Check if constraints were met
    soc_schedule = check_constraints(
        battery, schedule, soc_at_start, roundtrip_efficiency, storage_efficiency
    )

    db_soc_min_in_mwh = (
        ur.Quantity(battery.get_attribute("soc-min")).to("MWh").magnitude
    )
    db_soc_max_in_mwh = (
        ur.Quantity(battery.get_attribute("soc-max")).to("MWh").magnitude
    )

    # Check whether the resulting soc schedule follows our expectations for 8 expensive, 8 cheap and 8 expensive hours
    assert soc_schedule.iloc[-1] == max(
        soc_min, db_soc_min_in_mwh
    )  # Battery sold out at the end of its planning horizon

    # As long as the efficiencies aren't too bad (I haven't computed the actual switch points)
    if roundtrip_efficiency > 0.9 and storage_efficiency > 0.9:
        np.testing.assert_approx_equal(
            soc_schedule.loc[start + timedelta(hours=8)],
            max(soc_min, db_soc_min_in_mwh),
            significant=3,
        )  # Sell what you begin with
        assert soc_schedule.loc[start + timedelta(hours=16)] == min(
            soc_max, db_soc_max_in_mwh
        )  # Buy what you can to sell later
    elif storage_efficiency > 0.9:
        # If only the roundtrip efficiency is poor, best to stand idle (keep a high SoC as long as possible)
        assert soc_schedule.loc[start + timedelta(hours=8)] == soc_at_start
        assert soc_schedule.loc[start + timedelta(hours=16)] == soc_at_start
    else:
        # If the storage efficiency is poor, regardless of whether the roundtrip efficiency is poor, best to sell asap
        assert soc_schedule.loc[start + timedelta(hours=8)] == max(
            soc_min, db_soc_min_in_mwh
        )
        assert soc_schedule.loc[start + timedelta(hours=16)] == max(
            soc_min, db_soc_min_in_mwh
        )


@pytest.mark.parametrize(
    "soc_value_at_end, expect_full_at_end",
    [
        ("0 EUR/MWh", False),
        ("0.001 EUR/kWh", False),
        ("1000 EUR/MWh", True),
    ],
)
def test_battery_solver_day_2_with_soc_value_at_end(
    setup_planning_test_data,
    add_battery_assets,
    soc_value_at_end: str,
    expect_full_at_end: bool,
    db,
):
    """Check that valuing the SoC at the end of the scheduling horizon counters myopic depletion.

    Day 2 is set up with 8 expensive, then 8 cheap, then again 8 expensive hours.
    Without (or with only a tiny) soc-value-at-end, the battery sells out towards the end of the horizon.
    With a soc-value-at-end that exceeds the highest consumption price, the battery ends the horizon full instead.
    """
    _epex_da, battery = get_sensors_from_db(db, add_battery_assets)
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 2))
    end = tz.localize(datetime(2015, 1, 3))
    resolution = timedelta(minutes=15)
    soc_at_start = 2.5  # MWh
    soc_min = 0.5
    soc_max = 4.5
    scheduler = StorageScheduler(
        battery,
        start,
        end,
        resolution,
        flex_model={
            "soc-at-start": soc_at_start,
            "soc-min": soc_min,
            "soc-max": soc_max,
            "roundtrip-efficiency": 1,
            "storage-efficiency": 1,
            "prefer-curtailing-later": False,
            "soc-value-at-end": soc_value_at_end,
        },
    )
    schedule = scheduler.compute()

    # Check if constraints were met
    soc_schedule = check_constraints(battery, schedule, soc_at_start)

    if expect_full_at_end:
        np.testing.assert_approx_equal(
            soc_schedule.iloc[-1], soc_max, significant=3
        )  # The value of a full battery at the end beats the energy prices
    else:
        np.testing.assert_approx_equal(
            soc_schedule.iloc[-1], soc_min, significant=3
        )  # Battery still sold out at the end of its planning horizon


def test_soc_value_at_end_currency_mismatch(
    setup_planning_test_data,
    add_battery_assets,
    db,
):
    """A soc-value-at-end in a different currency than the flex-context's shared currency is rejected upon deserialization."""
    from marshmallow import ValidationError

    _epex_da, battery = get_sensors_from_db(db, add_battery_assets)
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 2))
    end = tz.localize(datetime(2015, 1, 3))
    resolution = timedelta(minutes=15)
    scheduler = StorageScheduler(
        battery,
        start,
        end,
        resolution,
        flex_model={
            "soc-at-start": 2.5,
            "soc-value-at-end": "1000 USD/MWh",
        },
    )
    with pytest.raises(ValidationError, match="soc-value-at-end"):
        scheduler.compute()


def run_test_charge_discharge_sign(
    battery,
    roundtrip_efficiency,
    consumption_price_sensor_id,
    production_price_sensor_id,
):
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 3))
    end = tz.localize(datetime(2015, 1, 4))
    resolution = timedelta(hours=1)
    storage_efficiency = 1
    # Choose the SoC constraints and starting value such that the battery can fully charge or discharge in a single time step
    soc_min = 0
    capacity = (
        ur.Quantity(
            battery.get_attribute(
                "power-capacity",
                battery.get_attribute("site-power-capacity"),
            )
        )
        .to("MW")
        .magnitude,
    )
    soc_max = capacity
    soc_at_start = capacity

    scheduler: Scheduler = StorageScheduler(
        battery,
        start,
        end,
        resolution,
        flex_model={
            "soc-min": soc_min,
            "soc-max": soc_max,
            "soc-at-start": soc_at_start,
            "roundtrip-efficiency": roundtrip_efficiency,
            "storage-efficiency": storage_efficiency,
            "prefer-charging-sooner": True,
            "prefer-curtailing-later": False,
        },
        flex_context={
            "consumption-price": {"sensor": consumption_price_sensor_id},
            "production-price": {"sensor": production_price_sensor_id},
        },
    )

    (
        sensors,
        start,
        end,
        resolution,
        soc_at_start,
        device_constraints,
        ems_constraints,
        commitments,
    ) = scheduler._prepare(skip_validation=True)

    planned_power_per_device, planned_costs, results, model = device_scheduler(
        device_constraints=device_constraints,
        ems_constraints=ems_constraints,
        commitments=commitments,
        initial_stock=[
            soc_at_start_d * (timedelta(hours=1) / resolution)
            for soc_at_start_d in soc_at_start
        ],
    )
    assert results.solver.termination_condition == "optimal"

    device_power_sign = pd.Series(model.device_power_sign.extract_values())[0]
    device_power_up = pd.Series(model.device_power_up.extract_values())[0]
    device_power_down = pd.Series(model.device_power_down.extract_values())[0]

    is_power_down = ~np.isclose(abs(device_power_down), 0)
    is_power_up = ~np.isclose(abs(device_power_up), 0)

    # only one power active at a time
    assert (~(is_power_down & is_power_up)).all()

    # downwards power not active when the binary variable is 1
    assert (~is_power_down[device_power_sign == 1.0]).all()

    # upwards power not active when the binary variable is 0
    assert (~is_power_up[device_power_sign == 0.0]).all()

    schedule = initialize_series(
        data=[model.ems_power[0, j].value for j in model.j],
        start=start,
        end=end,
        resolution=to_offset(resolution),
    )

    # Check if constraints were met
    soc_schedule = check_constraints(
        battery, schedule, soc_at_start[0], roundtrip_efficiency, storage_efficiency
    )

    return schedule.tz_convert(tz), soc_schedule.tz_convert(tz)


def test_battery_solver_day_3(
    setup_planning_test_data, add_battery_assets, add_inflexible_device_forecasts, db
):
    """Check battery scheduling results for day 3, which is set up with
    8 hours with negative prices, followed by 16 expensive hours.

    Under certain conditions, batteries can be used to "burn" energy in form of heat, due to the conversion
    losses of the inverters. Nonetheless, this doesn't come for free as this is shortening the lifetime of the asset.
    For this reason, the constraints `device_up_derivative_sign` and `device_down_derivative_sign' make sure that
    the storage can only charge or discharge within the same time period.

    These constraints don't avoid burning energy in Case 1) in which a storage with conversion losses operating under the
    same buy/sell prices.

    Nonetheless, as shown in Cases 3) and 4), the oscillatory dynamic is gone when having Consumption Price > Production Price.
    This is because even though the energy consumed is bigger than that produced, the difference between the cost of consuming and the
    revenue of producing doesn't create a profit.
    """

    roundtrip_efficiency = 0.9
    epex_da = get_test_sensor(db)
    epex_da_production = db.session.execute(
        select(Sensor).filter_by(name="epex_da_production")
    ).scalar_one_or_none()
    battery = add_battery_assets["Test battery"].sensors[0]

    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 3))

    # Case 1: Consumption Price = Production Price, roundtrip_efficiency < 1
    schedule_1, soc_schedule_1 = run_test_charge_discharge_sign(
        battery, roundtrip_efficiency, epex_da.id, epex_da.id
    )

    # For the negative price period, the schedule shows oscillations
    # discharge in even hours
    assert all(schedule_1[:8:2] < 0)  # 12am, 2am, 4am, 6am

    # charge in odd hours
    assert all(schedule_1[1:8:2] > 0)  # 1am, 3am, 5am, 7am

    # in positive price hours, the battery will only discharge to sell the energy charged in the negative hours
    assert all(schedule_1.loc[start + timedelta(hours=8) :] <= 0)

    # Case 2: Consumption Price = Production Price, roundtrip_efficiency = 1
    schedule_2, soc_schedule_2 = run_test_charge_discharge_sign(
        battery, 1, epex_da.id, epex_da.id
    )
    assert all(np.isclose(schedule_2[:8], 0))  # no oscillation

    # Case 3: Consumption Price > Production Price, roundtrip_efficiency < 1
    # In this case, we expect the battery to hold the energy that has initially and sell it during the period of
    # positive prices.
    schedule_3, soc_schedule_3 = run_test_charge_discharge_sign(
        battery, roundtrip_efficiency, epex_da.id, epex_da_production.id
    )
    assert all(np.isclose(schedule_3[:8], 0))  # no oscillation
    assert all(schedule_3[8:] <= 0)

    # discharge the whole battery in 1 time period
    capacity = (
        ur.Quantity(
            battery.get_attribute(
                "power-capacity",
                battery.get_attribute("site-power-capacity"),
            )
        )
        .to("MW")
        .magnitude
    )
    assert np.isclose(
        schedule_3.min(),
        -capacity * np.sqrt(roundtrip_efficiency),
    )

    # Case 4: Consumption Price > Production Price, roundtrip_efficiency < 1
    schedule_4, soc_schedule_4 = run_test_charge_discharge_sign(
        battery, 1, epex_da.id, epex_da_production.id
    )

    assert all(np.isclose(schedule_4[:8], 0))  # no oscillation
    assert all(schedule_4[8:] <= 0)

    # discharge the whole battery in 1 time period, with no conversion losses
    assert np.isclose(schedule_4.min(), -capacity)


@pytest.mark.parametrize(
    "target_soc, charging_station_name",
    [
        (1, "Test charging station"),
        (5, "Test charging station"),
        (0, "Test charging station (bidirectional)"),
        (5, "Test charging station (bidirectional)"),
    ],
)
def test_charging_station_solver_day_2(
    target_soc, charging_station_name, setup_planning_test_data, db
):
    """Starting with a state of charge 1 kWh, within 2 hours we should be able to reach
    any state of charge in the range [1, 5] kWh for a unidirectional station,
    or [0, 5] for a bidirectional station, given a charging capacity of 2 kW.
    """
    soc_at_start = 1
    duration_until_target = timedelta(hours=2)

    epex_da = get_test_sensor(db)
    charging_station = setup_planning_test_data[charging_station_name].sensors[0]
    capacity = (
        ur.Quantity(
            charging_station.get_attribute(
                "power-capacity",
                charging_station.get_attribute("site-power-capacity"),
            )
        )
        .to("MW")
        .magnitude
    )
    assert capacity == 2
    assert charging_station.get_attribute("consumption-price") == {"sensor": epex_da.id}
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 2))
    end = tz.localize(datetime(2015, 1, 3))
    resolution = timedelta(minutes=15)
    target_soc_datetime = start + duration_until_target
    soc_targets = initialize_series(np.nan, start, end, resolution, inclusive="right")
    soc_targets.loc[target_soc_datetime] = target_soc
    scheduler = StorageScheduler(
        charging_station,
        start,
        end,
        resolution,
        flex_model={
            "soc_at_start": soc_at_start,
            "soc_min": ur.Quantity(charging_station.get_attribute("soc-min", "0 kWh"))
            .to("MWh")
            .magnitude,
            "soc_max": ur.Quantity(
                charging_station.get_attribute(
                    "soc-max", f"{max(soc_targets.values)} MWh"
                )
            )
            .to("MWh")
            .magnitude,
            "roundtrip_efficiency": ur.Quantity(
                charging_station.get_attribute("roundtrip-efficiency", 1)
            )
            .to("dimensionless")
            .magnitude,
            "storage_efficiency": ur.Quantity(
                charging_station.get_attribute("storage-efficiency", 1)
            )
            .to("dimensionless")
            .magnitude,
            "soc_targets": soc_targets,
        },
        flex_context={
            "ems_power_capacity_in_mw": ur.Quantity("2 MVA"),
            "consumption_price": epex_da,
            "shared_currency_unit": "EUR",
        },
    )
    # soc targets are already a DataFrame, names get underscore, shared currency unit is set
    scheduler.config_deserialized = True

    consumption_schedule = scheduler.compute()
    soc_schedule = integrate_time_series(
        consumption_schedule, soc_at_start, decimal_precision=6
    )

    # Check if constraints were met
    assert min(consumption_schedule.values) >= capacity * -1
    assert max(consumption_schedule.values) <= capacity + TOLERANCE
    print(consumption_schedule.head(12))
    print(soc_schedule.head(12))
    assert abs(soc_schedule.loc[target_soc_datetime] - target_soc) < TOLERANCE


@pytest.mark.parametrize(
    "target_soc, charging_station_name",
    [
        (9, "Test charging station"),
        (15, "Test charging station"),
        (5, "Test charging station (bidirectional)"),
        (15, "Test charging station (bidirectional)"),
    ],
)
def test_storage_scheduler_reports_unsolvable_problem_without_fallback(
    target_soc, charging_station_name, setup_planning_test_data, db
):
    """Starting with a state of charge 10 kWh, within 2 hours we should be able to reach
    any state of charge in the range [10, 14] kWh for a unidirectional station,
    or [6, 14] for a bidirectional station, given a charging capacity of 2 kW.
    Here we test target states of charge outside that range.
    The StorageScheduler should report this infeasible problem without hiding it behind
    a fallback schedule.
    """
    soc_at_start = 10
    duration_until_target = timedelta(hours=2)

    epex_da = get_test_sensor(db)
    charging_station = setup_planning_test_data[charging_station_name].sensors[0]
    capacity = (
        ur.Quantity(
            charging_station.get_attribute(
                "power-capacity",
                charging_station.get_attribute("site-power-capacity"),
            )
        )
        .to("MW")
        .magnitude
    )
    assert capacity == 2
    assert charging_station.get_attribute("consumption-price") == {"sensor": epex_da.id}
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 2))
    end = tz.localize(datetime(2015, 1, 3))
    resolution = timedelta(minutes=15)
    target_soc_datetime = start + duration_until_target
    soc_targets = initialize_series(np.nan, start, end, resolution, inclusive="right")
    soc_targets.loc[target_soc_datetime] = target_soc
    kwargs = {
        "asset_or_sensor": charging_station,
        "start": start,
        "end": end,
        "resolution": resolution,
        "flex_model": {
            "soc_at_start": soc_at_start,
            "soc_min": ur.Quantity(charging_station.get_attribute("soc-min", "0 kWh"))
            .to("MWh")
            .magnitude,
            "soc_max": ur.Quantity(
                charging_station.get_attribute(
                    "soc-max", f"{max(soc_targets.values)} MWh"
                )
            )
            .to("MWh")
            .magnitude,
            "roundtrip_efficiency": ur.Quantity(
                charging_station.get_attribute("roundtrip-efficiency", 1)
            )
            .to("dimensionless")
            .magnitude,
            "storage_efficiency": ur.Quantity(
                charging_station.get_attribute("storage-efficiency", 1)
            )
            .to("dimensionless")
            .magnitude,
            "soc_targets": soc_targets,
        },
        "flex_context": {
            "ems_power_capacity_in_mw": ur.Quantity(f"{capacity} MVA"),
            "consumption_price": epex_da,
            "shared_currency_unit": "EUR",
        },
    }
    scheduler = StorageScheduler(**kwargs)

    # soc targets are already a DataFrame, names get underscore, shared currency unit is set
    scheduler.config_deserialized = True

    # calling the scheduler with an infeasible problem raises an Exception
    with pytest.raises(InfeasibleProblemException):
        scheduler.compute(skip_validation=True)
    assert scheduler.fallback_scheduler_class is None


@pytest.mark.parametrize(
    "market_scenario",
    [
        "dynamic contract",
        "fixed contract",
    ],
)
def test_building_solver_day_2(
    db,
    add_battery_assets,
    add_market_prices,
    create_test_tariffs,
    add_inflexible_device_forecasts,
    inflexible_devices,
    flexible_devices,
    market_scenario: str,
):
    """Check battery scheduling results within the context of a building with PV, for day 2, against the following market scenarios:
    1) a dynamic tariff with equal consumption and feed-in tariffs, that is set up with 8 expensive, then 8 cheap, then again 8 expensive hours.
    2) a fixed consumption tariff and a fixed feed-in tariff that is lower, which incentives to maximize self-consumption of PV power into the battery.
    In the test data:
    - Hours with net production coincide with low dynamic market prices.
    - Hours with net consumption coincide with high dynamic market prices.
    So when the prices are low (in scenario 1), we have net production, and when they are high, net consumption.
    That means we have first net consumption, then net production, and then net consumption again.
    In either scenario, we expect the scheduler to:
    - completely discharge within the first 8 hours (either due to 1) high prices, or 2) net consumption)
    - completely charge within the next 8 hours (either due to 1) low prices, or 2) net production)
    - completely discharge within the last 8 hours (either due to 1) high prices, or 2) net consumption)
    """
    battery = flexible_devices["battery power sensor"]
    building = battery.generic_asset
    default_consumption_price_sensor = get_test_sensor(db)
    assert battery.get_attribute("consumption-price") == {
        "sensor": default_consumption_price_sensor.id
    }
    if market_scenario == "dynamic contract":
        consumption_price_sensor = default_consumption_price_sensor
        production_price_sensor = consumption_price_sensor
    elif market_scenario == "fixed contract":
        consumption_price_sensor = create_test_tariffs["consumption_price_sensor"]
        production_price_sensor = create_test_tariffs["production_price_sensor"]
    else:
        raise NotImplementedError(
            f"Missing test case for market conditions '{market_scenario}'"
        )
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 2))
    end = tz.localize(datetime(2015, 1, 3))
    resolution = timedelta(minutes=15)
    soc_at_start = 2.5
    soc_min = 0.5
    soc_max = 4.5
    scheduler = StorageScheduler(
        battery,
        start,
        end,
        resolution,
        flex_model={
            "soc_at_start": soc_at_start,
            "soc_min": soc_min,
            "soc_max": soc_max,
            "roundtrip_efficiency": ur.Quantity(
                battery.get_attribute("roundtrip-efficiency", 1)
            )
            .to("dimensionless")
            .magnitude,
            "storage_efficiency": ur.Quantity(
                battery.get_attribute("storage-efficiency", 1)
            )
            .to("dimensionless")
            .magnitude,
        },
        flex_context={
            "ems_power_capacity_in_mw": ur.Quantity("2 MVA"),
            "inflexible_device_sensors": inflexible_devices.values(),
            "production_price": production_price_sensor,
            "consumption_price": consumption_price_sensor,
            "shared_currency_unit": "EUR",
        },
    )
    # inflexible device sensors are already objects, names get underscore, shared currency unit is set
    scheduler.config_deserialized = True

    schedule = scheduler.compute()
    soc_schedule = integrate_time_series(schedule, soc_at_start, decimal_precision=6)

    with pd.option_context("display.max_rows", None, "display.max_columns", 3):
        print(soc_schedule)

    unit_factors = np.expand_dims(
        [
            convert_units(1, s.unit, "MW")
            for s in add_inflexible_device_forecasts.keys()
        ],
        axis=1,
    )
    inflexible_devices_power = np.array(list(add_inflexible_device_forecasts.values()))

    # Check if constraints were met
    capacity = pd.DataFrame(
        data=inflexible_devices_power.T.dot(
            unit_factors
        ),  # convert to MW and sum column-wise
        columns=["inflexible"],
    ).tail(
        -4 * 24
    )  # remove first 96 quarter-hours (the schedule is about the 2nd day)
    building_capacity = (
        ur.Quantity(
            building.get_attribute(
                "power-capacity",
                building.get_attribute("site-power-capacity"),
            )
        )
        .to("MW")
        .magnitude
    )
    battery_capacity = (
        ur.Quantity(battery.get_attribute("power-capacity")).to("MW").magnitude
    )
    capacity["max"] = building_capacity
    capacity["min"] = -building_capacity
    capacity["production headroom"] = capacity["max"] - capacity["inflexible"]
    capacity["consumption headroom"] = capacity["inflexible"] - capacity["min"]
    capacity["battery production headroom"] = capacity["production headroom"].clip(
        upper=battery_capacity
    )
    capacity["battery consumption headroom"] = capacity["consumption headroom"].clip(
        upper=battery_capacity
    )
    capacity["schedule"] = (
        schedule.values
    )  # consumption is positive, production is negative
    with pd.option_context(
        "display.max_rows", None, "display.max_columns", None, "display.width", 2000
    ):
        print(capacity)
    assert (capacity["schedule"] >= -capacity["battery production headroom"]).all()
    assert (capacity["schedule"] <= capacity["battery consumption headroom"]).all()

    for soc in soc_schedule.values:
        assert soc >= max(
            soc_min, ur.Quantity(battery.get_attribute("soc-min")).to("MWh").magnitude
        )
        assert soc <= ur.Quantity(battery.get_attribute("soc-max")).to("MWh").magnitude

    # Check whether the resulting soc schedule follows our expectations for.
    # To recap, in scenario 1 and 2, the schedule should mainly be influenced by:
    # 1) 8 expensive, 8 cheap and 8 expensive hours
    # 2) 8 net-consumption, 8 net-production and 8 net-consumption hours

    soc_min_value = max(
        soc_min, ur.Quantity(battery.get_attribute("soc-min")).to("MWh").magnitude
    )
    soc_max_value = min(
        soc_max, ur.Quantity(battery.get_attribute("soc-max")).to("MWh").magnitude
    )

    # In both scenarios the battery should fully discharge in the first 8 hours,
    # fully charge in the next 8, and fully discharge again in the last 8 (driven by
    # 1) the dynamic price profile, or 2) the net-consumption/net-production profile of
    # the inflexible devices, which are part of the electricity commodity device group).
    # Result after 8 hours: discharged as far as possible.
    assert soc_schedule.loc[start + timedelta(hours=8)] == soc_min_value
    # Result after second 8 hour-interval: charged as far as possible.
    assert soc_schedule.loc[start + timedelta(hours=16)] == soc_max_value
    # Result at end of day: discharged as far as possible.
    assert soc_schedule.iloc[-1] == soc_min_value


def test_soc_bounds_timeseries(db, add_battery_assets, add_market_prices):
    """Check that the maxima and minima timeseries alter the result
    of the optimization.

    Two schedules are run:
    - with global maximum and minimum values
    - with global maximum and minimum values +  maxima / minima time series constraints
    """

    # get the sensors from the database
    epex_da, battery = get_sensors_from_db(db, add_battery_assets)

    # time parameters
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 2))
    end = tz.localize(datetime(2015, 1, 3))
    resolution = timedelta(hours=1)

    # soc parameters
    soc_unit = "MWh"
    soc_at_start = 2.5  # MWh
    soc_min = 0.5
    soc_max = 4.5

    def compute_schedule(flex_model):
        scheduler = StorageScheduler(
            battery,
            start,
            end,
            resolution,
            flex_model=flex_model,
        )
        schedule = scheduler.compute()

        soc_schedule = integrate_time_series(
            schedule,
            soc_at_start,
            decimal_precision=6,
        )

        return soc_schedule

    flex_model = {
        "soc-unit": soc_unit,
        "soc-at-start": soc_at_start,
        "soc-min": soc_min,
        "soc-max": soc_max,
    }

    soc_schedule_1 = compute_schedule(flex_model)

    # soc maxima and soc minima
    soc_maxima = [
        {"datetime": "2015-01-02T12:00:00+01:00", "value": 1.0},
        {"datetime": "2015-01-02T13:00:00+01:00", "value": 1.0},
    ]

    soc_minima = [{"datetime": "2015-01-02T08:00:00+01:00", "value": 3.5}]

    soc_targets = [{"datetime": "2015-01-02T19:00:00+01:00", "value": 2.0}]

    flex_model = {
        "soc-unit": soc_unit,
        "soc-at-start": soc_at_start,
        "soc-min": soc_min,
        "soc-max": soc_max,
        "soc-maxima": soc_maxima,
        "soc-minima": soc_minima,
        "soc-targets": soc_targets,
    }

    soc_schedule_2 = compute_schedule(flex_model)

    # check that, in this case, adding the constraints alters the SOC profile
    assert not soc_schedule_2.equals(soc_schedule_1)

    # check that global minimum is achieved
    assert soc_schedule_1.min() == soc_min
    assert soc_schedule_2.min() == soc_min

    # check that global maximum is achieved
    assert soc_schedule_1.max() == soc_max
    assert soc_schedule_2.max() == soc_max

    # test for soc_minima
    # check that the local minimum constraint is respected
    assert soc_schedule_2.loc["2015-01-02T08:00:00+01:00"] >= 3.5

    # test for soc_maxima
    # check that the local maximum constraint is respected
    assert soc_schedule_2.loc["2015-01-02T13:00:00+01:00"] <= 1.0

    # test for soc_targets
    # check that the SOC target (at 19 pm, local time) is met
    assert soc_schedule_2.loc["2015-01-02T19:00:00+01:00"] == 2.0


@pytest.mark.parametrize(
    "value_soc_min, value_soc_minima, value_soc_target, value_soc_maxima, value_soc_max",
    [
        (-1, -0.5, 0, 0.5, 1.0),
        (-1, -2, 0, 0.5, 1.0),
        (-1, -0.5, 0.5, 0.5, 1.0),
    ],
)
def test_add_storage_constraints(
    value_soc_min, value_soc_minima, value_soc_target, value_soc_maxima, value_soc_max
):
    """Check that the storage constraints are generated properly"""

    # from 00:00 to 04.00, both inclusive.
    start = datetime(2023, 5, 18, tzinfo=pytz.utc)
    end = datetime(2023, 5, 18, 5, tzinfo=pytz.utc)
    # hourly resolution
    resolution = timedelta(hours=1)

    soc_at_start = 0.0

    test_date = start + timedelta(hours=1)

    soc_targets = initialize_series(np.nan, start, end, resolution)
    soc_targets[test_date] = value_soc_target

    soc_maxima = initialize_series(np.nan, start, end, resolution)
    soc_maxima[test_date] = value_soc_maxima

    soc_minima = initialize_series(np.nan, start, end, resolution)
    soc_minima[test_date] = value_soc_minima

    soc_max = value_soc_max
    soc_min = value_soc_min

    storage_device_constraints = add_storage_constraints(
        start,
        end,
        resolution,
        soc_at_start,
        soc_targets,
        soc_maxima,
        soc_minima,
        soc_max,
        soc_min,
    )

    assert (storage_device_constraints["max"] <= soc_max).all()
    assert (storage_device_constraints["min"] >= soc_min).all()

    equals_not_nan = ~storage_device_constraints["equals"].isna()

    assert (storage_device_constraints["min"] <= storage_device_constraints["equals"])[
        equals_not_nan
    ].all()
    assert (storage_device_constraints["equals"] <= storage_device_constraints["max"])[
        equals_not_nan
    ].all()


def test_battery_solver_defaults_soc_min_to_zero(
    setup_planning_test_data,
    add_battery_assets,
    db,
    monkeypatch,
):
    """A battery whose flex-model sets no soc-min should not be scheduled below an empty state of charge.

    Day 2 starts with 8 expensive hours, so without a lower bound, the scheduler would sell more than the battery holds.
    """
    _epex_da, battery = get_sensors_from_db(db, add_battery_assets)
    # Leave soc-min out of the asset's flex-model, too
    asset_flex_model = {
        k: v for k, v in battery.generic_asset.flex_model.items() if k != "soc-min"
    }
    monkeypatch.setattr(battery.generic_asset, "flex_model", asset_flex_model)
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 2))
    end = tz.localize(datetime(2015, 1, 3))
    resolution = timedelta(minutes=15)
    soc_at_start = 2.5  # MWh
    scheduler = StorageScheduler(
        battery,
        start,
        end,
        resolution,
        flex_model={
            "soc-at-start": f"{soc_at_start} MWh",
            "soc-max": "4.5 MWh",
        },
    )
    schedule = scheduler.compute()

    soc_schedule = check_constraints(
        battery, schedule, soc_at_start, soc_min=0, soc_max=4.5
    )

    # The battery sells what it holds during the expensive hours, and no more
    assert soc_schedule.min() == pytest.approx(0, abs=1e-6)


def test_add_storage_constraints_skips_global_minimum_when_soc_min_is_missing():
    """Missing soc-min should not imply a zero lower bound."""
    start = datetime(2023, 5, 18, tzinfo=pytz.utc)
    end = datetime(2023, 5, 18, 5, tzinfo=pytz.utc)
    resolution = timedelta(hours=1)
    soc_at_start = 0.0
    soc_max = 10
    soc_min = None

    storage_device_constraints = add_storage_constraints(
        start,
        end,
        resolution,
        soc_at_start,
        soc_targets=None,
        soc_maxima=None,
        soc_minima=None,
        soc_max=soc_max,
        soc_min=soc_min,
    )

    assert storage_device_constraints["min"].isna().all()
    assert (storage_device_constraints["max"] == soc_max).all()
    assert (
        validate_storage_constraints(
            storage_device_constraints,
            soc_at_start=soc_at_start,
            soc_min=soc_min,
            soc_max=soc_max,
            resolution=resolution,
        )
        == []
    )


def test_add_storage_constraints_skips_global_maximum_when_soc_max_is_missing():
    """Missing soc-max should not imply a constant upper bound."""
    start = datetime(2023, 5, 18, tzinfo=pytz.utc)
    end = datetime(2023, 5, 18, 5, tzinfo=pytz.utc)
    resolution = timedelta(hours=1)
    soc_at_start = 0.0
    soc_min = 0
    soc_max = None

    storage_device_constraints = add_storage_constraints(
        start,
        end,
        resolution,
        soc_at_start,
        soc_targets=None,
        soc_maxima=None,
        soc_minima=None,
        soc_max=soc_max,
        soc_min=soc_min,
    )

    assert (storage_device_constraints["min"] == soc_min).all()
    assert storage_device_constraints["max"].isna().all()
    assert (
        validate_storage_constraints(
            storage_device_constraints,
            soc_at_start=soc_at_start,
            soc_min=soc_min,
            soc_max=soc_max,
            resolution=resolution,
        )
        == []
    )


def test_add_storage_constraints_skips_bounds_when_soc_min_and_soc_max_are_missing():
    """Missing soc-min and soc-max should not imply constant bounds."""
    start = datetime(2023, 5, 18, tzinfo=pytz.utc)
    end = datetime(2023, 5, 18, 5, tzinfo=pytz.utc)
    resolution = timedelta(hours=1)
    soc_at_start = 0.0
    soc_min = None
    soc_max = None

    storage_device_constraints = add_storage_constraints(
        start,
        end,
        resolution,
        soc_at_start,
        soc_targets=None,
        soc_maxima=None,
        soc_minima=None,
        soc_max=soc_max,
        soc_min=soc_min,
    )

    assert storage_device_constraints["min"].isna().all()
    assert storage_device_constraints["max"].isna().all()
    assert (
        validate_storage_constraints(
            storage_device_constraints,
            soc_at_start=soc_at_start,
            soc_min=soc_min,
            soc_max=soc_max,
            resolution=resolution,
        )
        == []
    )


def test_add_storage_constraints_with_soc_min_missing_and_soc_minima_has_gaps():
    """Timed minima should not turn missing soc-minima into a global lower bound."""
    start = datetime(2023, 5, 18, tzinfo=pytz.utc)
    end = datetime(2023, 5, 18, 5, tzinfo=pytz.utc)
    resolution = timedelta(hours=1)
    soc_at_start = 1.0
    soc_max = 10
    soc_min = None

    soc_minima = initialize_series(np.nan, start, end, resolution)
    soc_minima[start + resolution] = 4

    storage_device_constraints = add_storage_constraints(
        start,
        end,
        resolution,
        soc_at_start,
        soc_targets=None,
        soc_maxima=None,
        soc_minima=soc_minima,
        soc_max=soc_max,
        soc_min=soc_min,
    )

    assert storage_device_constraints["min"].notna().sum() == 1
    assert storage_device_constraints["min"].dropna().iloc[0] == 3
    assert storage_device_constraints["min"].isna().any()
    assert (
        validate_storage_constraints(
            storage_device_constraints,
            soc_at_start=soc_at_start,
            soc_min=soc_min,
            soc_max=soc_max,
            resolution=resolution,
        )
        == []
    )


def test_add_storage_constraints_with_soc_max_missing_and_soc_maxima_has_gaps():
    """Timed maxima should not turn missing soc-max into a constant upper bound."""
    start = datetime(2023, 5, 18, tzinfo=pytz.utc)
    end = datetime(2023, 5, 18, 5, tzinfo=pytz.utc)
    resolution = timedelta(hours=1)
    soc_at_start = 1.0
    soc_min = 0
    soc_max = None

    soc_maxima = initialize_series(np.nan, start, end, resolution)
    soc_maxima[start + resolution] = 6

    storage_device_constraints = add_storage_constraints(
        start,
        end,
        resolution,
        soc_at_start,
        soc_targets=None,
        soc_maxima=soc_maxima,
        soc_minima=None,
        soc_max=soc_max,
        soc_min=soc_min,
    )

    assert storage_device_constraints["max"].notna().sum() == 1
    assert storage_device_constraints["max"].dropna().iloc[0] == 5
    assert storage_device_constraints["max"].isna().any()
    assert (
        validate_storage_constraints(
            storage_device_constraints,
            soc_at_start=soc_at_start,
            soc_min=soc_min,
            soc_max=soc_max,
            resolution=resolution,
        )
        == []
    )


@pytest.mark.parametrize(
    "value_min1, value_equals1, value_max1, value_min2, value_equals2, value_max2, expected_constraint_type_violations",
    [
        (1, np.nan, 9, 1, np.nan, 9, []),  # base case
        (1, np.nan, 10, 1, np.nan, 10, []),  # exact equality
        (
            1,
            np.nan,
            10 + 0.5e-6,
            1,
            np.nan,
            10,
            [],
        ),  # equality considering the precision (6 decimal figures)
        (
            1,
            np.nan,
            10 + 1e-5,
            1,
            np.nan,
            10,
            ["max(t) <= soc_max(t)"],
        ),  # difference of 0.5e-5 > 1e-6
        (1, np.nan, 9, 2, np.nan, 20, ["max(t) <= soc_max(t)"]),
        (-1, np.nan, 9, 1, np.nan, 9, ["soc_min(t) <= min(t)"]),
        (1, 10, 9, 1, np.nan, 9, ["equals(t) <= max(t)"]),
        (1, 0, 9, 1, np.nan, 9, ["min(t) <= equals(t)"]),
        (
            1,
            np.nan,
            9,
            9,
            np.nan,
            1,
            ["min(t) <= max(t)"],
        ),
        (
            9,
            5,
            1,
            1,
            np.nan,
            9,
            ["min(t) <= equals(t)", "equals(t) <= max(t)", "min(t) <= max(t)"],
        ),
        (1, np.nan, 9, 1, np.nan, 9, []),  # same interval, should not fail
        (1, np.nan, 9, 3, np.nan, 7, []),  # should not fail, containing interval
        (1, np.nan, 3, 3, np.nan, 5, []),  # difference = 0 < 1, should not fail
        (1, np.nan, 3, 4, np.nan, 5, []),  # difference == max, should not fail
        (
            1,
            np.nan,
            3,
            5,
            np.nan,
            7,
            ["min(t) - max(t-1) <= derivative_max(t) * factor_w_wh(t)"],
        ),  # difference > max = 1, this should fail
        (3, np.nan, 5, 2, np.nan, 3, []),  # difference = 0 < 1, should not fail
        (3, np.nan, 5, 1, np.nan, 2, []),  # difference = -1 >= -1, should not fail
        (
            3,
            np.nan,
            5,
            1,
            np.nan,
            1,
            ["derivative_min(t) * factor_w_wh(t) <= max(t) - min(t-1)"],
        ),  # difference = -2 < -1, should fail,
        (1, 4, 9, 1, 4, 9, []),  # same target value (4), should not fail
        (
            1,
            6,
            9,
            1,
            4,
            9,
            ["derivative_min(t) * factor_w_wh(t) <= equals(t) - equals(t-1)"],
        ),  # difference = -2 < -1, should fail,
        (
            1,
            4,
            9,
            1,
            6,
            9,
            ["equals(t) - equals(t-1) <= derivative_max(t) * factor_w_wh(t)"],
        ),  # difference 2 > 1, should fail,
    ],
)
def test_validate_constraints(
    value_min1,
    value_equals1,
    value_max1,
    value_min2,
    value_equals2,
    value_max2,
    expected_constraint_type_violations,
):
    """Check the validation of constraints.
    Two consecutive SOC ranges are parametrized (min, equals, max) and the different conditions are tested.
    """
    # from 00:00 to 04.00, both inclusive.
    start = datetime(2023, 5, 18, tzinfo=pytz.utc)
    end = datetime(2023, 5, 18, 5, tzinfo=pytz.utc)

    # hourly resolution
    resolution = timedelta(hours=1)

    columns = ["equals", "max", "min", "derivative max", "derivative min"]

    storage_device_constraints = initialize_df(columns, start, end, resolution)

    test_time = start + resolution * 2

    storage_device_constraints["min"] = 0.0
    storage_device_constraints["max"] = 10.0

    storage_device_constraints["derivative max"] = 1.0
    storage_device_constraints["derivative min"] = -1.0

    storage_device_constraints.loc[
        storage_device_constraints.index == test_time, "min"
    ] = value_min1
    storage_device_constraints.loc[
        storage_device_constraints.index == test_time, "max"
    ] = value_max1
    storage_device_constraints.loc[
        storage_device_constraints.index == test_time, "equals"
    ] = value_equals1

    storage_device_constraints.loc[
        storage_device_constraints.index == test_time + resolution, "min"
    ] = value_min2
    storage_device_constraints.loc[
        storage_device_constraints.index == test_time + resolution, "max"
    ] = value_max2
    storage_device_constraints.loc[
        storage_device_constraints.index == test_time + resolution, "equals"
    ] = value_equals2

    constraint_violations = validate_storage_constraints(
        constraints=storage_device_constraints,
        soc_at_start=0.0,
        soc_min=0,
        soc_max=10,
        resolution=resolution,
    )

    constraint_type_violations_output = set(
        constraint_violation["condition"]
        for constraint_violation in constraint_violations
    )

    assert set(expected_constraint_type_violations) == constraint_type_violations_output


def test_infeasible_problem_error(db, add_battery_assets, add_market_prices):
    """Try to create a schedule with infeasible constraints. soc-max is 4.5 and soc-target is 8.0

    Note that this only yields an infeasible problem when constraint relaxation is off;
    with relaxation on (the default), an unreachable target is breached at a price. See
    ``test_unreachable_soc_target_is_relaxed_by_default``.
    """

    # get the sensors from the database
    _epex_da, battery = get_sensors_from_db(db, add_battery_assets)

    # time parameters
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 2))
    end = tz.localize(datetime(2015, 1, 3))
    resolution = timedelta(hours=1)

    def compute_schedule(flex_model):
        scheduler = StorageScheduler(
            battery,
            start,
            end,
            resolution,
            flex_model=flex_model,
            flex_context={"relax-constraints": False},
        )
        schedule = scheduler.compute()

        soc_schedule = integrate_time_series(
            schedule,
            soc_at_start,
            decimal_precision=1,
        )

        return soc_schedule

    # soc parameters
    soc_at_start = 2.5  # MWh
    infeasible_max_soc_targets = [
        {"datetime": "2015-01-02T16:00:00+01:00", "value": 8.0}
    ]

    flex_model = {
        "soc-at-start": f"{soc_at_start} MWh",
        "soc-min": 0.5,
        "soc-max": 4.5,
        "soc-targets": infeasible_max_soc_targets,
    }

    with pytest.raises(
        ValueError, match="The input data yields an infeasible problem."
    ):
        compute_schedule(flex_model)


def test_unreachable_soc_target_is_relaxed_by_default(
    db, add_battery_assets, add_market_prices
):
    """An unreachable soc-target no longer makes the problem infeasible.

    Same setup as ``test_infeasible_problem_error`` (soc-max 4.5, soc-target 8.0), but
    with the default ``relax-constraints``. The target becomes a stock commitment, so
    the scheduler charges as far as the (hard) soc-max allows and breaches the target
    at a price, instead of failing to produce a schedule at all.
    """
    _epex_da, battery = get_sensors_from_db(db, add_battery_assets)

    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 2))
    end = tz.localize(datetime(2015, 1, 3))
    resolution = timedelta(hours=1)

    soc_at_start = 2.5  # MWh
    scheduler = StorageScheduler(
        battery,
        start,
        end,
        resolution,
        flex_model={
            "soc-at-start": f"{soc_at_start} MWh",
            "soc-min": 0.5,
            "soc-max": 4.5,
            "soc-targets": [{"datetime": "2015-01-02T16:00:00+01:00", "value": 8.0}],
        },
    )
    schedule = scheduler.compute()
    soc_schedule = integrate_time_series(schedule, soc_at_start, decimal_precision=3)

    # The hard soc-max still holds, and the scheduler gets as close to the target as it can.
    assert soc_schedule.max() <= 4.5 + TOLERANCE
    assert soc_schedule.loc[pd.Timestamp("2015-01-02T16:00:00+01:00")] == pytest.approx(
        4.5, abs=1e-3
    )


def test_numerical_errors(app_with_each_solver, setup_planning_test_data, db):
    """Test that a soc-target = soc-max can exceed this value due to numerical errors in the operations
    to compute the device constraint DataFrame.
    In the case of HiGHS, the tiny difference creates an infeasible constraint.
    """

    epex_da = get_test_sensor(db)
    charging_station = setup_planning_test_data[
        "Test charging station (bidirectional)"
    ].sensors[0]
    capacity = (
        ur.Quantity(
            charging_station.get_attribute(
                "power-capacity",
                charging_station.get_attribute("site-power-capacity"),
            )
        )
        .to("MW")
        .magnitude
    )
    assert capacity == 2
    assert charging_station.get_attribute("consumption-price") == {"sensor": epex_da.id}

    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 2))
    end = tz.localize(datetime(2015, 1, 3))
    resolution = timedelta(minutes=5)

    duration_until_next_target = timedelta(hours=1)
    target_soc_datetime_1 = pd.Timestamp(start + duration_until_next_target).isoformat()
    target_soc_datetime_2 = pd.Timestamp(
        start + 2 * duration_until_next_target
    ).isoformat()

    scheduler = StorageScheduler(
        charging_station,
        start,
        end,
        resolution,
        flex_model={
            "soc-at-start": 0.01456,
            "soc-min": 0.01295,
            "soc-max": 0.056,
            "roundtrip-efficiency": 0.85,
            "storage-efficiency": 1,
            "soc-targets": [
                {"value": 0.01295, "datetime": target_soc_datetime_1},
                {"value": 0.056, "datetime": target_soc_datetime_2},
            ],
            "soc-unit": "MWh",
        },
        # This test is about numerical error in the hard "equals" constraint, so opt
        # out of the relaxation that would turn soc-targets into stock commitments.
        flex_context={"relax-constraints": False},
    )

    (
        sensors,
        start,
        end,
        resolution,
        soc_at_start,
        device_constraints,
        ems_constraints,
        commitments,
    ) = scheduler._prepare(skip_validation=True)

    _, _, results, model = device_scheduler(
        device_constraints=device_constraints,
        ems_constraints=ems_constraints,
        commitments=commitments,
        initial_stock=[
            soc_at_start_d * (timedelta(hours=1) / resolution)
            for soc_at_start_d in soc_at_start
        ],
    )
    assert results.solver.termination_condition == "optimal"

    assert device_constraints[0]["equals"].max() > device_constraints[0]["max"].max()
    assert device_constraints[0]["equals"].min() < device_constraints[0]["min"].min()
    assert results.solver.status == "ok"


@pytest.mark.parametrize(
    "power_sensor_name,capacity,expected_capacity,site_capacity,site_consumption_capacity,site_production_capacity,expected_site_consumption_capacity, expected_site_production_capacity",
    [
        (
            "Battery (with symmetric site limits)",
            "100kW",
            0.1,
            "300kW",
            None,
            None,
            0.3,
            -0.3,
        ),
        (
            "Battery (with symmetric site limits)",
            "0.2 MW",
            0.2,
            "42 kW",
            None,
            None,
            0.042,
            -0.042,
        ),
        (
            "Battery (with symmetric site limits)",
            "0.2 MW",
            0.2,
            "42 kW",
            "10kW",
            "100kW",
            0.01,
            -0.042,
        ),
        (
            "Battery (with symmetric site limits)",
            "0.2 MW",
            0.2,
            None,
            "10kW",
            "100kW",
            0.01,
            -0.1,
        ),
        (
            "Battery (with symmetric site limits)",
            "0.2 MW",
            0.2,
            None,
            None,
            None,
            2,
            -2,
        ),
        (
            "Battery (with asymmetric site limits)",
            "0.2 MW",
            0.2,
            None,
            None,
            None,
            0.9,
            -0.75,
        ),  # default from the asset attributes
        (
            "Battery (with asymmetric site limits)",
            "0.2 MW",
            0.2,
            "42 kW",
            None,
            None,
            0.042,
            -0.042,
        ),
        (
            "Battery (with asymmetric site limits)",
            "0.2 MW",
            0.2,
            "42 kW",
            "30kW",
            None,
            0.03,
            -0.042,
        ),
        (
            "Battery (with asymmetric site limits)",
            "0.2 MW",
            0.2,
            "42 kW",
            None,
            "30kW",
            0.042,
            -0.03,
        ),
    ],
)
def test_capacity(
    app,
    power_sensor_name,
    add_assets_with_site_power_limits,
    add_market_prices,
    capacity,
    expected_capacity,
    site_capacity,
    site_consumption_capacity,
    site_production_capacity,
    expected_site_consumption_capacity,
    expected_site_production_capacity,
):
    """Test that the power limits of the site and storage device are set properly using the
    flex-model and flex-context.

    Priority for fetching the production and consumption capacity:

    "site-{direction}-capacity" (flex-context) -> "site-power-capacity" (flex-context) ->
    "{direction}_capacity_in_mw" (asset attribute) -> "capacity_in_mw" (asset attribute)

    direction = "production" or "consumption"
    """

    flex_model = {
        "soc-at-start": 0.01,
    }

    flex_context = {
        "production-price": {"sensor": add_market_prices["epex_da_production"].id},
        "consumption-price": {"sensor": add_market_prices["epex_da"].id},
        # This test asserts hard-capacity semantics (constraint DataFrames), so opt out
        # of the default constraint relaxation (which would use the physical capacity
        # as the hard bound and penalize the contracted capacity only softly).
        "relax-constraints": False,
    }

    def set_if_not_none(dictionary, key, value):
        if value is not None:
            dictionary[key] = value

    set_if_not_none(flex_model, "power-capacity", capacity)
    set_if_not_none(flex_context, "site-power-capacity", site_capacity)
    set_if_not_none(
        flex_context, "site-consumption-capacity", site_consumption_capacity
    )
    set_if_not_none(flex_context, "site-production-capacity", site_production_capacity)

    device = add_assets_with_site_power_limits[power_sensor_name]

    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 3))
    end = tz.localize(datetime(2015, 1, 4))
    resolution = timedelta(minutes=5)

    scheduler = StorageScheduler(
        device,
        start,
        end,
        resolution,
        flex_model=flex_model,
        flex_context=flex_context,
    )

    (
        sensors,
        start,
        end,
        resolution,
        soc_at_start,
        device_constraints,
        ems_constraints,
        commitments,
    ) = scheduler._prepare(skip_validation=True)

    assert all(device_constraints[0]["derivative min"] == -expected_capacity)
    assert all(device_constraints[0]["derivative max"] == expected_capacity)

    # EMS constraints are kept per commodity; this single-battery case has only the
    # default "electricity" commodity, so its constraints are in ems_constraints[0].
    assert all(
        ems_constraints[0]["derivative min"] == expected_site_production_capacity
    )
    assert all(
        ems_constraints[0]["derivative max"] == expected_site_consumption_capacity
    )


@pytest.mark.parametrize(
    "configured_capacities, expected_capacity, expected_derivative_min, expected_derivative_max",
    [
        (
            {"production-capacity": "300 kW", "consumption-capacity": "700 kW"},
            0.7,
            -0.3,
            0.7,
        ),
        (
            {"production-capacity": "1.1 MW", "consumption-capacity": "200 kW"},
            1.1,
            -1.1,
            0.2,
        ),
        ({"consumption-capacity": "700 kW"}, 0.7, 0, 0.7),
        ({"production-capacity": "300 kW"}, 0.3, -0.3, 0),
        ({"consumption-capacity": "0 kW"}, 2, -2, 0),
        ({"production-capacity": "0 kW"}, 2, 0, 2),
    ],
)
def test_device_power_capacity_uses_directional_capacity_before_site_fallback(
    db,
    add_battery_assets,
    configured_capacities,
    expected_capacity,
    expected_derivative_min,
    expected_derivative_max,
):
    _, battery = get_sensors_from_db(db, add_battery_assets)

    start = pytz.timezone("Europe/Amsterdam").localize(datetime(2015, 1, 2))
    end = pytz.timezone("Europe/Amsterdam").localize(datetime(2015, 1, 3))
    resolution = timedelta(minutes=15)
    scheduler = StorageScheduler(
        asset_or_sensor=battery,
        start=start,
        end=end,
        resolution=resolution,
        flex_model={
            "soc-at-start": 0,
            "soc-min": 0,
            "soc-max": 5,
            **configured_capacities,
        },
        # relax-constraints False: this test asserts hard-capacity semantics.
        flex_context={"consumption-price": "1 EUR/MWh", "relax-constraints": False},
    )
    scheduler.deserialize_config()

    power_capacity = scheduler._get_device_power_capacity(
        [scheduler.flex_model],
        [battery.generic_asset],
        query_window=(start, end),
        resolution=resolution,
        beliefs_before=scheduler.belief_time,
    )[0]

    if isinstance(power_capacity, ur.Quantity):
        actual_capacity = power_capacity.to("MW").magnitude
    else:
        actual_capacity = power_capacity.values
    assert np.allclose(actual_capacity, expected_capacity)

    device_constraints = scheduler._prepare(skip_validation=True)[5]

    assert np.allclose(device_constraints[0]["derivative min"], expected_derivative_min)
    assert np.allclose(device_constraints[0]["derivative max"], expected_derivative_max)


@pytest.mark.parametrize(
    "direction, capacity_field, expected_derivative_col, expected_bound",
    [
        ("production", "production-capacity", "derivative min", 0.0),
        ("consumption", "consumption-capacity", "derivative max", 0.0),
    ],
)
def test_explicit_zero_directional_capacity_stays_hard_under_relax_constraints(
    db,
    add_battery_assets,
    direction,
    capacity_field,
    expected_derivative_col,
    expected_bound,
):
    """Explicit zero directional capacity is physical, not economic (#2323).

    With ``relax-constraints`` defaulting to True, non-zero capacity limits may be softened via breach prices.
    An explicit ``production-capacity: 0`` (or consumption-capacity: 0) must remain a hard bound,
    otherwise a consumption-only device (e.g. heat pump) can be scheduled to produce,
    when site breaches are more expensive than device breaches.
    """
    _, battery = get_sensors_from_db(db, add_battery_assets)

    start = pytz.timezone("Europe/Amsterdam").localize(datetime(2015, 1, 2))
    end = pytz.timezone("Europe/Amsterdam").localize(datetime(2015, 1, 3))
    resolution = timedelta(minutes=15)

    # Opposite direction stays open so the symmetric power-capacity fallback is not zero.
    opposite_field = (
        "consumption-capacity" if direction == "production" else "production-capacity"
    )
    scheduler = StorageScheduler(
        asset_or_sensor=battery,
        start=start,
        end=end,
        resolution=resolution,
        flex_model={
            "soc-at-start": "1 MWh",
            "soc-min": "0 MWh",
            "soc-max": "2 MWh",
            "power-capacity": "2 MW",
            capacity_field: "0 kW",
            opposite_field: "2 MW",
        },
        # Default relax-constraints=True injects device breach prices.
        flex_context={
            "consumption-price": "1 EUR/MWh",
            "production-price": "1000 EUR/MWh",  # strong incentive to produce
            # Cheap device breaches vs expensive site breaches — the incentive that
            # previously made soft zero-capacity look rational to the LP.
            "production-breach-price": "100 EUR/kW",
            "consumption-breach-price": "100 EUR/kW",
            "site-production-breach-price": "10000 EUR/kW",
            "site-consumption-breach-price": "10000 EUR/kW",
            "site-power-capacity": "1 kW",
        },
    )
    scheduler.deserialize_config()

    (
        _sensors,
        _start,
        _end,
        _resolution,
        _soc_at_start,
        device_constraints,
        _ems_constraints,
        commitments,
    ) = scheduler._prepare(skip_validation=True)

    assert np.allclose(
        device_constraints[0][expected_derivative_col], expected_bound
    ), (
        f"explicit zero {capacity_field} must stay a hard {expected_derivative_col} "
        f"bound under relax-constraints, got "
        f"{device_constraints[0][expected_derivative_col].unique()}"
    )

    # Whether soft breach commitments are still constructed is left unasserted on purpose.
    # They are harmless next to the hard bound:
    # their quantity is 0 on these slots, so the pinned flow cannot deviate from them, which makes them unbreachable and free.
    # The bound asserted above is what the device actually obeys.


@pytest.mark.parametrize(
    "direction, capacity_field, expected_derivative_col",
    [
        ("production", "production-capacity", "derivative min"),
        ("consumption", "consumption-capacity", "derivative max"),
    ],
)
def test_non_zero_directional_capacity_still_softens_under_breach_price(
    db,
    add_battery_assets,
    direction,
    capacity_field,
    expected_derivative_col,
):
    """Non-zero directional capacity remains soft when breach prices are set (#2323).

    Companion to ``test_explicit_zero_directional_capacity_stays_hard_under_relax_constraints``:
    only the all-zero case stays hard.
    Economic (non-zero) limits must still create soft breach commitments,
    and must not pin the hard derivative bound to that capacity.
    """
    _, battery = get_sensors_from_db(db, add_battery_assets)

    start = pytz.timezone("Europe/Amsterdam").localize(datetime(2015, 1, 2))
    end = pytz.timezone("Europe/Amsterdam").localize(datetime(2015, 1, 3))
    resolution = timedelta(minutes=15)

    opposite_field = (
        "consumption-capacity" if direction == "production" else "production-capacity"
    )
    scheduler = StorageScheduler(
        asset_or_sensor=battery,
        start=start,
        end=end,
        resolution=resolution,
        flex_model={
            "soc-at-start": "1 MWh",
            "soc-min": "0 MWh",
            "soc-max": "2 MWh",
            "power-capacity": "2 MW",
            capacity_field: "0.1 MW",  # non-zero economic limit
            opposite_field: "2 MW",
        },
        flex_context={
            "consumption-price": "1 EUR/MWh",
            "production-price": "1 EUR/MWh",
            "production-breach-price": "100 EUR/kW",
            "consumption-breach-price": "100 EUR/kW",
            "site-power-capacity": "2 MW",
        },
    )
    scheduler.deserialize_config()

    (
        _sensors,
        _start,
        _end,
        _resolution,
        _soc_at_start,
        device_constraints,
        _ems_constraints,
        commitments,
    ) = scheduler._prepare(skip_validation=True)

    soft_breach_names = [
        c.name
        for c in commitments
        if c.name is not None and f"{direction} breach device" in c.name
    ]
    assert soft_breach_names, (
        f"non-zero {capacity_field} must still create soft "
        f"{direction} breach commitments under breach prices"
    )

    # Hard bound should stay at power-capacity (±2 MW), not be pinned to the soft 0.1 MW.
    if expected_derivative_col == "derivative min":
        assert np.allclose(device_constraints[0][expected_derivative_col], -2.0), (
            f"hard {expected_derivative_col} should remain power-capacity when "
            f"non-zero {capacity_field} is softened"
        )
    else:
        assert np.allclose(device_constraints[0][expected_derivative_col], 2.0), (
            f"hard {expected_derivative_col} should remain power-capacity when "
            f"non-zero {capacity_field} is softened"
        )


@pytest.mark.parametrize(
    [
        "capacity_field",
        "open_field",
        "breach_price_field",
        "prices",
        "forbidden_direction",
    ],
    [
        (
            "production-capacity",
            "consumption-capacity",
            "production-breach-price",
            {
                # Strong incentive to discharge (produce) if allowed.
                "consumption-price": "1 EUR/MWh",
                "production-price": "1000 EUR/MWh",
            },
            "produce",
        ),
        (
            "consumption-capacity",
            "production-capacity",
            "consumption-breach-price",
            {
                # Paid to consume — strong incentive to charge if allowed.
                "consumption-price": "-1000 EUR/MWh",
                "production-price": "1 EUR/MWh",
            },
            "consume",
        ),
    ],
)
def test_explicit_zero_directional_capacity_not_breached_in_schedule(
    db,
    add_battery_assets,
    capacity_field,
    open_field,
    breach_price_field,
    prices,
    forbidden_direction,
):
    """Regression for #2323: never schedule in a direction with explicit capacity 0.

    A soft interpretation of an all-zero directional capacity (via breach prices that ``relax-constraints`` would inject),
    would allow power in a physically impossible direction.
    Zero must stay hard for both production and consumption.

    Same failure mode as EV chargers scheduled to discharge despite ``production-capacity: 0 W`` in #2329.
    """
    _, battery = get_sensors_from_db(db, add_battery_assets)

    start = pytz.timezone("Europe/Amsterdam").localize(datetime(2015, 1, 1))
    end = pytz.timezone("Europe/Amsterdam").localize(datetime(2015, 1, 2))
    resolution = timedelta(minutes=15)

    scheduler = StorageScheduler(
        asset_or_sensor=battery,
        start=start,
        end=end,
        resolution=resolution,
        flex_model={
            "soc-at-start": "1 MWh",
            "soc-min": "0 MWh",
            "soc-max": "2 MWh",
            "power-capacity": "0.1 MW",
            capacity_field: "0 kW",
            open_field: "0.1 MW",
            "prefer-charging-sooner": False,
        },
        flex_context={
            **prices,
            # Breach price that would soften non-zero limits; must not soften
            # an explicit zero. Keep other constraints hard for a simple LP.
            breach_price_field: "100 EUR/kW",
            "site-power-capacity": "2 MW",
            "relax-constraints": False,
        },
    )
    schedule = scheduler.compute()
    if forbidden_direction == "produce":
        assert (schedule >= -TOLERANCE).all(), (
            f"{capacity_field}: 0 must forbid negative (production) power even when "
            f"{breach_price_field} is set; min scheduled power was {schedule.min()}"
        )
    else:
        assert (schedule <= TOLERANCE).all(), (
            f"{capacity_field}: 0 must forbid positive (consumption) power even when "
            f"{breach_price_field} is set; max scheduled power was {schedule.max()}"
        )


@pytest.mark.parametrize(
    "capacity_field, expected_derivative_col, hard_bound",
    [
        ("production-capacity", "derivative min", -2),
        ("consumption-capacity", "derivative max", 2),
    ],
)
def test_windowed_zero_directional_capacity_stays_soft(
    db, add_battery_assets, capacity_field, expected_derivative_col, hard_bound
):
    """A zero covering only part of the window is a preference, and must stay breachable.

    The whole-window reading of a zero only holds when the device declares it for the whole window.
    A zero punched into part of an otherwise non-zero capacity says "not right now", not "never":
    V2G-Liberty uses exactly this shape to keep a charger idle during a calendar car reservation,
    so that the user can unplug without waiting (see the "Car reservations" section of the V2G tutorial).
    Hardening those windows would turn a preference into an infeasibility,
    whenever a soc-minimum needs the device to act during one.
    """
    _, battery = get_sensors_from_db(db, add_battery_assets)

    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 2))
    end = tz.localize(datetime(2015, 1, 3))
    resolution = timedelta(minutes=15)

    # Non-zero for the window, except for one hour in the middle.
    windowed_capacity = [
        {"value": "2 MW", "start": start.isoformat(), "duration": "PT24H"},
        {
            "value": "0 kW",
            "start": tz.localize(datetime(2015, 1, 2, 12)).isoformat(),
            "duration": "PT1H",
        },
    ]

    scheduler = StorageScheduler(
        asset_or_sensor=battery,
        start=start,
        end=end,
        resolution=resolution,
        flex_model={
            "soc-at-start": "1 MWh",
            "soc-min": "0 MWh",
            "soc-max": "2 MWh",
            "power-capacity": "2 MW",
            capacity_field: windowed_capacity,
        },
        flex_context={
            "consumption-price": "1 EUR/MWh",
            "production-price": "1 EUR/MWh",
            "site-power-capacity": "2 MW",
            "relax-capacity-constraints": True,
        },
    )
    scheduler.deserialize_config()
    (
        _sensors,
        _start,
        _end,
        _resolution,
        _soc_at_start,
        device_constraints,
        _ems_constraints,
        commitments,
    ) = scheduler._prepare(skip_validation=True)

    # The hard bound stays at the symmetric power-capacity, including during the zero hour.
    assert np.allclose(device_constraints[0][expected_derivative_col], hard_bound), (
        f"a windowed zero {capacity_field} must not pin the hard "
        f"{expected_derivative_col}, got "
        f"{device_constraints[0][expected_derivative_col].unique()}"
    )

    # And the capacity is still expressed as a breachable commitment.
    direction = capacity_field.split("-")[0]
    assert [
        c.name
        for c in commitments
        if c.name is not None and f"{direction} breach device" in c.name
    ], f"a windowed zero {capacity_field} must still create soft breach commitments"


@pytest.mark.parametrize(
    ["soc_values", "log_message", "expected_num_targets"],
    [
        (
            [
                {
                    "start": datetime(2023, 5, 19, tzinfo=pytz.utc),
                    "end": datetime(2023, 5, 23, tzinfo=pytz.utc),
                    "value": 1.0,
                },
            ],
            "Disregarding target datetimes that exceed 2023-05-20 00:00:00+00:00 (within the window 2023-05-19 00:00:00+00:00 until 2023-05-23 00:00:00+00:00).",
            1 * 24 * 60 / 5
            + 1,  # every 5-minute mark on the 19th including both midnights
        ),
        (
            [
                {"datetime": datetime(2023, 5, 19, tzinfo=pytz.utc), "value": 1.0},
                {"datetime": datetime(2023, 5, 23, tzinfo=pytz.utc), "value": 1.0},
            ],
            "Disregarding target datetime 2023-05-23 00:00:00+00:00, because it exceeds 2023-05-20 00:00:00+00:00.",
            1,  # only the 19th
        ),
        (
            [
                {"datetime": datetime(2023, 5, 19, tzinfo=pytz.utc), "value": 1.0},
                {"datetime": datetime(2023, 5, 22, tzinfo=pytz.utc), "value": 1.0},
                {"datetime": datetime(2023, 5, 23, tzinfo=pytz.utc), "value": 1.0},
                {"datetime": datetime(2023, 5, 21, tzinfo=pytz.utc), "value": 1.0},
            ],
            "Disregarding target datetimes that exceed 2023-05-20 00:00:00+00:00 (within the window 2023-05-21 00:00:00+00:00 until 2023-05-23 00:00:00+00:00 spanning 3 targets).",
            1,  # only the 19th
        ),
    ],
)
def test_build_device_soc_values(caplog, soc_values, log_message, expected_num_targets):
    caplog.set_level(logging.WARNING)
    soc_at_start = 3.0
    start_of_schedule = datetime(2023, 5, 18, tzinfo=pytz.utc)
    end_of_schedule = datetime(2023, 5, 20, tzinfo=pytz.utc)
    resolution = timedelta(minutes=5)

    # Convert SoC datetimes to periods with a start and end.
    for soc in soc_values:
        TimedEventSchema().check_time_window(soc)

    with caplog.at_level(logging.WARNING):
        device_values = build_device_soc_values(
            soc_values=soc_values,
            soc_at_start=soc_at_start,
            start_of_schedule=start_of_schedule,
            end_of_schedule=end_of_schedule,
            resolution=resolution,
        )
    print(device_values)
    assert log_message in caplog.text

    # Check test assumption
    for soc in soc_values:
        assert soc["value"] == 1
    soc_delta = 1 - soc_at_start
    soc_delta_per_resolution = soc_delta * timedelta(hours=1) / resolution

    assert soc_delta_per_resolution in device_values
    assert np.count_nonzero(~np.isnan(device_values)) == expected_num_targets


@pytest.mark.parametrize(
    [
        "battery_name",
        "production_sensor",
        "consumption_sensor",
        "production_quantity",
        "consumption_quantity",
        "expected_production",
        "expected_consumption",
        "site_production_capacity_sensor",
        "site_consumption_capacity_sensor",
        "expected_site_production",
        "expected_site_consumption",
    ],
    [
        (
            "Test battery with dynamic power capacity",
            False,
            False,
            None,
            None,
            -8,  # from the power sensor attribute 'production_capacity'
            0.5,  # from the power sensor attribute 'consumption_capacity'
            False,
            False,
            -1.1,
            1.1,
        ),
        (
            "Test battery with dynamic power capacity",
            True,
            False,
            None,
            None,
            # from the flex model field 'production-capacity' (a sensor),
            # and when absent, defaulting to the max value from the power sensor attribute capacity_in_mw
            [-0.2] * 4 * 4 + [-0.3] * 4 * 4 + [-10] * 16 * 4,
            # from the power sensor attribute 'consumption_capacity'
            0.5,
            False,
            False,
            -1.1,
            1.1,
        ),
        (
            "Test battery with dynamic power capacity",
            False,
            True,
            None,
            None,
            # from the power sensor attribute 'production_capacity'
            [-8] * 24 * 4,
            # from the flex model field 'consumption-capacity' (a sensor),
            # and when absent, defaulting to the max value from the power sensor attribute capacity_in_mw
            [0.25] * 4 * 4 + [0.15] * 4 * 4 + [10] * 16 * 4,
            False,
            True,
            -1.1,
            # the first period with consumption capacity of 1.3 MVA is clipped by a site-power-capacity of 1.1 MVA,
            # the second period with consumption capacity of 1.05 MVA is kept as is, and
            # the third period with missing consumption capacity defaults to 1.1 MVA
            [1.1] * 4 * 4 + [1.05] * 4 * 4 + [1.1] * 16 * 4,
        ),
        (
            "Test battery with dynamic power capacity",
            False,
            False,
            "100 kW",
            "200 kW",
            # from the flex model field 'production-capacity' (a quantity)
            -0.1,
            # from the flex model field 'consumption-capacity' (a quantity)
            0.2,
            False,
            False,
            -1.1,
            1.1,
        ),
        (
            "Test battery with dynamic power capacity",
            False,
            False,
            "1 MW",
            "2 MW",
            # from the flex model field 'production-capacity' (a quantity)
            -1,
            # from the power sensor attribute 'consumption_capacity' (a quantity)
            2,
            False,
            False,
            -1.1,
            1.1,
        ),
        (
            "Test battery",
            False,
            False,
            None,
            None,
            # from the asset attribute 'capacity_in_mw'
            -2,
            # from the asset attribute 'capacity_in_mw'
            2,
            False,
            False,
            -1.1,
            1.1,
        ),
        (
            "Test battery",
            False,
            False,
            "10 kW",
            None,
            # from the flex model field 'production-capacity' (a quantity)
            -0.01,
            # missing consumption-capacity defaults to zero when production-capacity is provided
            0,
            False,
            False,
            -1.1,
            1.1,
        ),
        (
            "Test battery",
            False,
            False,
            "10 kW",
            "100 kW",
            # from the flex model field 'production-capacity' (a quantity)
            -0.01,
            # from the flex model field 'consumption-capacity' (a quantity)
            0.1,
            True,
            True,
            [-1.1] * 4 * 4 + [-1.05] * 4 * 4 + [-1.1] * 16 * 4,
            [1.1] * 4 * 4 + [1.05] * 4 * 4 + [1.1] * 16 * 4,
        ),
    ],
)
def test_battery_power_capacity_as_sensor(
    db,
    add_battery_assets,
    add_market_prices,
    add_inflexible_device_forecasts,
    capacity_sensors,
    battery_name,
    production_sensor,
    consumption_sensor,
    production_quantity,
    consumption_quantity,
    expected_production,
    expected_consumption,
    site_consumption_capacity_sensor,
    site_production_capacity_sensor,
    expected_site_production,
    expected_site_consumption,
):
    epex_da, battery = get_sensors_from_db(
        db, add_battery_assets, battery_name=battery_name
    )

    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 2))
    end = tz.localize(datetime(2015, 1, 3))
    resolution = timedelta(minutes=15)
    soc_at_start = 10

    flex_context = {
        "site-power-capacity": "1100 kVA",  # 1.1 MW
        # relax-constraints False: this test asserts hard-capacity semantics.
        "relax-constraints": False,
    }
    if site_consumption_capacity_sensor:
        flex_context["site-consumption-capacity"] = {
            "sensor": capacity_sensors["site_power_capacity"].id
        }
    if site_production_capacity_sensor:
        flex_context["site-production-capacity"] = {
            "sensor": capacity_sensors["site_power_capacity"].id
        }

    flex_model = {
        "soc-at-start": soc_at_start,
        "roundtrip-efficiency": "100%",
        "prefer-charging-sooner": False,
    }

    if production_sensor:
        flex_model["production-capacity"] = {
            "sensor": capacity_sensors["production"].id
        }

    if consumption_sensor:
        flex_model["consumption-capacity"] = {
            "sensor": capacity_sensors["consumption"].id
        }

    if production_quantity is not None:
        flex_model["production-capacity"] = production_quantity

    if consumption_quantity is not None:
        flex_model["consumption-capacity"] = consumption_quantity

    scheduler: Scheduler = StorageScheduler(
        battery,
        start,
        end,
        resolution,
        flex_model=flex_model,
        flex_context=flex_context,
    )

    data_to_solver = scheduler._prepare()
    device_constraints = data_to_solver[5][0]
    # EMS constraints are kept per commodity; index [0] selects the "electricity" group.
    ems_constraints = data_to_solver[6][0]

    assert all(device_constraints["derivative min"].values == expected_production)
    assert all(device_constraints["derivative max"].values == expected_consumption)
    assert all(ems_constraints["derivative min"].values == expected_site_production)
    assert all(ems_constraints["derivative max"].values == expected_site_consumption)


def test_battery_bothways_power_capacity_as_sensor(
    db,
    add_battery_assets,
    add_market_prices,
    add_inflexible_device_forecasts,
    capacity_sensors,
):
    """Check that the charging and discharging power capacities are limited by the power capacity."""
    epex_da, battery = get_sensors_from_db(
        db, add_battery_assets, battery_name="Test battery"
    )

    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 2))
    end = tz.localize(datetime(2015, 1, 2, 7, 45))
    resolution = timedelta(minutes=15)
    soc_at_start = 10

    flex_model = {
        "soc-at-start": soc_at_start,
        "roundtrip-efficiency": "100%",
        "prefer-charging-sooner": False,
    }

    flex_model["power-capacity"] = {"sensor": capacity_sensors["production"].id}
    flex_model["consumption-capacity"] = {"sensor": capacity_sensors["consumption"].id}
    flex_model["production-capacity"] = {
        "sensor": capacity_sensors["power_capacity"].id
    }

    scheduler: Scheduler = StorageScheduler(
        battery, start, end, resolution, flex_model=flex_model
    )

    data_to_solver = scheduler._prepare()
    device_constraints = data_to_solver[5][0]

    max_capacity = (
        capacity_sensors["power_capacity"]
        .search_beliefs(event_starts_after=start, event_ends_before=end)
        .event_value.values
    )

    assert all(device_constraints["derivative min"].values >= -max_capacity)
    assert all(device_constraints["derivative max"].values <= max_capacity)


def get_efficiency_problem_device_constraints(
    extra_flex_model, efficiency_sensors, add_battery_assets, db
) -> pd.DataFrame:
    _, battery = get_sensors_from_db(db, add_battery_assets)
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 1))
    end = tz.localize(datetime(2015, 1, 2))
    resolution = timedelta(minutes=15)
    base_flex_model = {
        "soc-max": 2,
        "soc-min": 0,
    }
    base_flex_model.update(extra_flex_model)
    scheduler: Scheduler = StorageScheduler(
        battery, start, end, resolution, flex_model=base_flex_model
    )

    scheduler_data = scheduler._prepare()
    return scheduler_data[5][0]


def test_dis_charging_efficiency_as_sensor(
    db,
    add_battery_assets,
    add_inflexible_device_forecasts,
    add_market_prices,
    efficiency_sensors,
):
    """
    Check that the charging and discharging efficiency can be defined in the flex-model.
    For missing values, the fallback value is 100%.
    """

    tz = pytz.timezone("Europe/Amsterdam")

    end = tz.localize(datetime(2015, 1, 2))
    resolution = timedelta(minutes=15)

    extra_flex_model = {
        "charging-efficiency": {"sensor": efficiency_sensors["efficiency"].id},
        "discharging-efficiency": "200%",
    }

    device_constraints = get_efficiency_problem_device_constraints(
        extra_flex_model, efficiency_sensors, add_battery_assets, db
    )

    assert all(
        device_constraints[: end - timedelta(hours=1) - resolution][
            "derivative up efficiency"
        ]
        == 0.9
    )
    assert all(
        device_constraints[end - timedelta(hours=1) :]["derivative up efficiency"] == 1
    )

    assert all(device_constraints["derivative down efficiency"] == 2)


@pytest.mark.parametrize(
    "stock_delta_sensor",
    ["delta fails", "delta", "delta hourly", "delta 5min", None],
)
def test_battery_stock_delta_sensor(
    add_battery_assets, add_market_prices, add_stock_delta, stock_delta_sensor, db
):
    """
    Test the SOC delta feature using sensors.

    An empty battery is made to fulfill a usage signal under a flat tariff.
    The battery is only allowed to charge (production-capacity = 0).

    Set up the same constant delta (capacity_in_mw) in different resolutions.

    The problem is defined with the following settings:
        - Battery empty at the start of the schedule (soc-at-start = 0).
        - Battery of size 2 MWh.
        - Consumption capacity of the battery is 2 MW.
        - The battery cannot discharge.
    With these settings, the battery needs to charge at a power equal or greater than the usage forecast
    to keep the SOC within bounds ([0, 2 MWh]).
    """
    epex_da, battery = get_sensors_from_db(db, add_battery_assets)
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 1))
    end = tz.localize(datetime(2015, 1, 2))
    resolution = timedelta(minutes=15)
    if stock_delta_sensor is not None:
        stock_delta_sensor_obj = add_stock_delta[stock_delta_sensor]
    else:
        stock_delta_sensor_obj = add_stock_delta["delta"]
    capacity = (
        ur.Quantity(
            stock_delta_sensor_obj.get_attribute(
                "power-capacity",
                stock_delta_sensor_obj.get_attribute("site-power-capacity"),
            )
        )
        .to("MW")
        .magnitude
    )
    flex_model = {
        "soc-max": 2,
        "soc-min": 0,
        "roundtrip-efficiency": 1,
        "storage-efficiency": 1,
        "production-capacity": "0kW",
        "soc-at-start": 0,
    }
    if stock_delta_sensor is not None:
        flex_model = {
            **flex_model,
            **{"soc-usage": [{"sensor": stock_delta_sensor_obj.id}]},
        }

    scheduler: Scheduler = StorageScheduler(
        battery,
        start,
        end,
        resolution,
        flex_model=flex_model,
    )

    if stock_delta_sensor == "delta fails":
        # The usage outruns the battery's power, so, by default, the scheduler leaves part of it unserved,
        # and charges at full power throughout (see test_stock_delta_slack.py).
        schedule = scheduler.compute()
        assert all(schedule == capacity)

        # Without SoC relaxation, the usage applies in full, which makes the problem infeasible.
        scheduler = StorageScheduler(
            battery,
            start,
            end,
            resolution,
            flex_model=flex_model,
            flex_context={"relax-soc-constraints": False},
        )
        with pytest.raises(InfeasibleProblemException):
            scheduler.compute()
    elif stock_delta_sensor is None:
        # No usage -> the battery only charges when energy is free
        free_hour = "2015-01-01 17:00:00+00:00"
        prices = epex_da.search_beliefs(start, end, resolution=resolution)
        zero_prices = prices[prices.event_value == 0]
        assert all(
            zero_prices.event_starts.hour == pd.Timestamp(free_hour).hour
        ), "this test assumes a single hour of free energy from 5 to 6 PM UTC"
        schedule = scheduler.compute()
        assert all(
            schedule[~schedule.index.isin(zero_prices.event_starts)] == 0
        ), "no charging expected when energy is not free, given no soc-usage"
        assert all(
            schedule[schedule.index.isin(zero_prices.event_starts)] == capacity
        ), "max charging expected when energy is free, because of preference to have a full SoC"
    else:
        # Some usage -> the battery needs to charge
        schedule = scheduler.compute()
        assert all(schedule == capacity)


@pytest.mark.parametrize(
    "gain,usage,expected_delta",
    [
        (["1 MW"], ["1MW"], 0),  # delta stock is 0 (1 MW - 1 MW)
        (["0.5 MW", "0.5 MW"], None, 1),  # 1 MW stock gain
        (["100 kW"], None, 0.1),  # 100 MW stock gain
        (None, ["100 kW"], -0.1),  # 100 kW stock usage
        (None, None, 0),  # no gain/usage defined -> the fallback usage is set to 0
    ],
)
def test_battery_stock_delta_quantity(
    add_battery_assets, add_market_prices, gain, usage, expected_delta, db
):
    """
    Test the stock gain field when a constant value is provided.

    We expect a constant gain/usage to happen in every time period equal to the energy
    value provided.
    """
    _, battery = get_sensors_from_db(db, add_battery_assets)
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 1))
    end = tz.localize(datetime(2015, 1, 2))
    resolution = timedelta(minutes=15)
    flex_model = {
        "soc-max": 2,
        "soc-min": 0,
        "roundtrip-efficiency": 1,
        "storage-efficiency": 1,
    }

    if gain is not None:
        flex_model["soc-gain"] = gain
    if usage is not None:
        flex_model["soc-usage"] = usage

    scheduler: Scheduler = StorageScheduler(
        battery, start, end, resolution, flex_model=flex_model
    )
    scheduler_info = scheduler._prepare()

    if expected_delta is not None:
        assert all(scheduler_info[5][0]["stock delta"] == expected_delta)
    else:
        assert all(scheduler_info[5][0]["stock delta"].isna())


@pytest.mark.parametrize(
    "efficiency,expected_efficiency",
    [
        ("100%", 1),
        (
            "110%",
            1,
        ),  # value exceeding the upper bound (100%). It clips the values above 100%.
        (
            "90%",
            0.9,
        ),  # percentage unit to dimensionless units within the [0,1] interval
        (0.9, 0.9),  # numeric values are interpreted as dimensionless
        (
            None,
            None,
        ),  # if the `storage-efficiency` is not defined, the constraint dataframe
        # uses NaN.
    ],
)
def test_battery_efficiency_quantity(
    add_battery_assets, add_market_prices, efficiency, expected_efficiency, db
):
    """
    Test to ensure correct handling of storage efficiency quantities in the StorageScheduler.

    The test covers the handling of percentage values, dimensionless numeric values, and the
    case where the efficiency is not defined.
    """

    _, battery = get_sensors_from_db(db, add_battery_assets)
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 1))
    end = tz.localize(datetime(2015, 1, 2))
    resolution = timedelta(minutes=15)
    flex_model = {
        "soc-max": 2,
        "soc-min": 0,
        "roundtrip-efficiency": 1,
    }

    if efficiency is not None:
        flex_model["storage-efficiency"] = efficiency

    scheduler: Scheduler = StorageScheduler(
        battery, start, end, resolution, flex_model=flex_model
    )
    scheduler_info = scheduler._prepare()

    if efficiency is not None:
        assert all(scheduler_info[5][0]["efficiency"] == expected_efficiency)
    else:
        assert all(scheduler_info[5][0]["efficiency"].isna())


@pytest.mark.parametrize(
    "efficiency_sensor_name, expected_efficiency",
    [
        ("storage efficiency 90%", 0.9),  # regular value
        ("storage efficiency 110%", 1),  # clip values that exceed 100%
        ("storage efficiency negative", 0),  # clip negative values
        pytest.param(
            "storage efficiency hourly",
            0.974003,
            marks=pytest.mark.xfail(
                reason="resampling storage efficiency is not supported"
            ),
        ),  # this one fails.
        # We should resample making sure that the efficiencies are equivalent.
        # For example, 90% defined in 1h is equivalent to 97% in a 15min period (0.97^4≈0.9).
        # Plans to support resampling efficiencies can be found here https://github.com/FlexMeasures/flexmeasures/issues/720
    ],
)
def test_battery_storage_efficiency_sensor(
    add_battery_assets,
    add_market_prices,
    add_storage_efficiency,
    efficiency_sensor_name,
    expected_efficiency,
    db,
):
    """
    Test the handling of different storage efficiency sensors in the StorageScheduler.

    It checks if the scheduler correctly handles regular values, values exceeding 100%, negative values,
    and values with different resolutions compared to the scheduling resolution.
    """
    _, battery = get_sensors_from_db(db, add_battery_assets)
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 1))
    end = tz.localize(datetime(2015, 1, 2))
    resolution = timedelta(minutes=15)
    storage_efficiency_sensor_obj = add_storage_efficiency[efficiency_sensor_name]

    scheduler: Scheduler = StorageScheduler(
        battery,
        start,
        end,
        resolution,
        flex_model={
            "soc-max": 2,
            "soc-min": 0,
            "roundtrip-efficiency": 1,
            "storage-efficiency": {"sensor": storage_efficiency_sensor_obj.id},
            "production-capacity": "0kW",
            "soc-at-start": 0,
        },
    )

    scheduler_info = scheduler._prepare()
    assert all(scheduler_info[5][0]["efficiency"] == expected_efficiency)


@pytest.mark.parametrize(
    "sensor_name, expected_start, expected_end, n_constraints",
    [
        # A value defined in a coarser resolution is upsampled to match the power sensor resolution.
        (
            "soc-targets (1h)",
            "14:00:00",
            "15:00:00",
            5,
        ),
        # A value defined in a finer resolution is downsampled to match the power sensor resolution.
        # Only a single value coincides with the power sensor resolution.
        pytest.param(
            "soc-targets (5min)",
            "14:00:00",
            "14:00:00",  # not "14:15:00"
            1,
            marks=pytest.mark.xfail(
                reason="timely-beliefs doesn't yet make it possible to resample to a certain frequency and event resolution simultaneously"
            ),
        ),
        # A simple case, SOC constraint sensor in the same resolution as the power sensor.
        (
            "soc-targets (15min)",
            "14:00:00",
            "14:15:00",
            2,
        ),
        # For an instantaneous sensor, the value is set to the interval containing the instantaneous event.
        (
            "soc-targets (instantaneous)",
            "14:00:00",
            "14:00:00",
            1,
        ),
        # This is an event at 14:05:00 with a duration of 15min.
        # This constraint should span the intervals from 14:00 to 14:15 and from 14:15 to 14:30, but we are not reindexing properly.
        pytest.param(
            "soc-targets (15min lagged)",
            "14:00:00",
            "14:15:00",
            1,
            marks=pytest.mark.xfail(
                reason="we should re-index the series so that values of the original index that overlap are used."
            ),
        ),
    ],
)
def test_add_storage_constraint_from_sensor(
    add_battery_assets,
    add_market_prices,
    add_soc_targets,
    sensor_name,
    expected_start,
    expected_end,
    n_constraints,
    db,
):
    """
    Test the handling of different values for the target SOC constraints as sensors in the StorageScheduler.
    """
    _, battery = get_sensors_from_db(db, add_battery_assets)
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 1))
    end = tz.localize(datetime(2015, 1, 2))
    resolution = timedelta(minutes=15)
    soc_targets = add_soc_targets[sensor_name]
    soc_at_start = 0

    flex_model = {
        "soc-max": 2,
        "soc-min": 0,
        "roundtrip-efficiency": 1,
        "production-capacity": "0kW",
        "soc-at-start": soc_at_start,
    }

    flex_model["soc-targets"] = {"sensor": soc_targets.id}
    flex_model["soc-maxima"] = [
        {
            "datetime": "2015-01-01T13:45:00+01:00",
            "value": "0.4 MWh",
        }
    ]

    scheduler: Scheduler = StorageScheduler(
        battery,
        start,
        end,
        resolution,
        flex_model=flex_model,
        # This test inspects the hard "equals" constraint, so opt out of the
        # relaxation that would turn soc-targets into stock commitments instead.
        flex_context={"relax-constraints": False},
    )

    scheduler_info = scheduler._prepare()
    storage_constraints = scheduler_info[5][0]

    # Start (date) + start (time) - resolution (due to device_constraints indexing states by the start of their preceding time slot)
    expected_target_start = start + pd.Timedelta(expected_start) - resolution
    expected_target_end = start + pd.Timedelta(expected_end) - resolution
    expected_soc_target_value = 0.5 * timedelta(hours=1) / resolution

    # convert dates from UTC to local time (Europe/Amsterdam)
    equals = storage_constraints["equals"].tz_convert(tz)

    # check that no value before expected_target_start is non-nan
    assert all(equals[: expected_target_start - resolution].isna())

    # check that no value after expected_target_end is non-nan
    assert all(equals[expected_target_end + resolution :].isna())

    # check that the values in the (expected_target_start, expected_target_end) are equal to the expected value
    assert all(
        equals[expected_target_start + resolution : expected_target_end]
        == expected_soc_target_value
    )

    # Check the resulting schedule against the constraints
    consumption_schedule = scheduler.compute()
    soc_schedule = integrate_time_series(
        consumption_schedule, soc_at_start, decimal_precision=6
    )
    # Note the equality constraints are shifted back to account for how they define the index to denote
    # the start of the event that ends in the given equality state, whereas the index of the soc_schedule
    # denotes the exact time of the given SoC state
    comparison_df = pd.concat([equals.shift(1), soc_schedule], axis=1).dropna()
    assert (
        len(comparison_df)
    ) == n_constraints, f"we expect {n_constraints} device constraints"
    assert all(
        comparison_df.iloc[:, 0] == comparison_df.iloc[:, 1] * 4
    ), "the device constraint values should be 1/4th of the actual SoC values, due to the 15-minute resolution of the battery's power sensor"


def test_soc_maxima_minima_targets(
    db, add_battery_assets, add_market_prices, soc_sensors
):
    """
    Check that the SOC maxima, minima and targets can be defined as sensors in the StorageScheduler.

    The SOC is forced to follow a certain trajectory both by means of the SOC target and by setting SOC maxima = SOC minima = SOC targets.

    Moreover, the SOC maxima constraints are defined in MWh to check that the unit conversion works well.
    """
    power = get_power_sensor(
        add_battery_assets["Test battery with dynamic power capacity"]
    )
    epex_da = get_test_sensor(db)

    soc_maxima, soc_minima, soc_targets, expected_soc_schedule = soc_sensors

    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 1))
    end = tz.localize(datetime(2015, 1, 2))
    resolution = timedelta(minutes=15)
    soc_at_start = 0.0
    soc_max = 10
    soc_min = 0

    flex_model = {
        "soc-at-start": soc_at_start,
        "soc-max": soc_max,
        "soc-min": soc_min,
        "power-capacity": "2 MW",
        "production-capacity": "2 MW",
        "consumption-capacity": "2 MW",
        "storage-efficiency": 1,
        "charging-efficiency": "100%",
        "discharging-efficiency": "100%",
    }

    def compute_schedule(flex_model):
        scheduler: Scheduler = StorageScheduler(
            power,
            start,
            end,
            resolution,
            flex_model=flex_model,
            flex_context={
                "site-power-capacity": "100 MW",
                "production-price": {"sensor": epex_da.id},
                "consumption-price": {"sensor": epex_da.id},
            },
        )
        return scheduler.compute()

    flex_model["soc-targets"] = {"sensor": soc_targets.id}
    schedule = compute_schedule(flex_model)

    soc = check_constraints(power, schedule, soc_at_start)

    # soc targets are achieved
    assert all(abs(soc[8:].values - expected_soc_schedule) < 1e-5)

    # remove soc-targets and use soc-maxima and soc-minima
    del flex_model["soc-targets"]
    flex_model["soc-minima"] = {"sensor": soc_minima.id}
    flex_model["soc-maxima"] = {"sensor": soc_maxima.id}
    schedule = compute_schedule(flex_model)

    soc = check_constraints(power, schedule, soc_at_start)

    # soc-maxima and soc-minima constraints are respected
    # this yields the same results as with the SOC targets
    # because soc-maxima = soc-minima = soc-targets
    assert all(abs(soc[8:].values - expected_soc_schedule) < 1e-5)


@pytest.mark.parametrize("unit", [None, "MWh", "kWh"])
@pytest.mark.parametrize("soc_unit", ["kWh", "MWh"])
@pytest.mark.parametrize("power_sensor_name", ["power", "power (kW)"])
def test_battery_storage_different_units(
    add_battery_assets,
    add_market_prices,
    db,
    power_sensor_name,
    soc_unit,
    unit,
):
    """
    Test scheduling a 1 MWh battery for 2h with a low -> high price transition with
    different units for the soc-min, soc-max, soc-at-start and power sensor.
    """

    soc_min = ur.Quantity("100 kWh")
    soc_max = ur.Quantity("1 MWh")
    soc_at_start = ur.Quantity("100 kWh")

    if unit is not None:
        soc_min = str(soc_min.to(unit))
        soc_max = str(soc_max.to(unit))
        soc_at_start = str(soc_at_start.to(unit))
    else:
        soc_min = soc_min.to(soc_unit).magnitude
        soc_max = soc_max.to(soc_unit).magnitude
        soc_at_start = soc_at_start.to(soc_unit).magnitude

    epex_da, battery = get_sensors_from_db(
        db,
        add_battery_assets,
        battery_name="Test battery",
        power_sensor_name=power_sensor_name,
    )
    tz = pytz.timezone(epex_da.timezone)

    # transition from cheap to expensive (90 -> 100)
    start = tz.localize(datetime(2015, 1, 2, 14, 0, 0))
    end = tz.localize(datetime(2015, 1, 2, 16, 0, 0))
    assert len(epex_da.search_beliefs(start, end)) == 2
    assert epex_da.search_beliefs(start, end).values[0][0] == 90
    assert epex_da.search_beliefs(start, end).values[1][0] == 100
    resolution = timedelta(minutes=15)

    flex_model = {
        "soc-min": soc_min,
        "soc-max": soc_max,
        "soc-at-start": soc_at_start,
        "soc-unit": soc_unit,
        "roundtrip-efficiency": 1,
        "storage-efficiency": 1,
        "power-capacity": "1 MW",
    }

    scheduler: Scheduler = StorageScheduler(
        battery,
        start,
        end,
        resolution,
        flex_model=flex_model,
        flex_context={
            "site-power-capacity": "1 MW",
        },
    )
    schedule = scheduler.compute()

    if power_sensor_name == "power (kW)":
        schedule /= 1000

    # Check if constraints were met
    if isinstance(soc_at_start, str):
        soc_at_start = ur.Quantity(soc_at_start).to("MWh").magnitude
    elif isinstance(soc_at_start, float) or isinstance(soc_at_start, int):
        soc_at_start = soc_at_start * convert_units(1, soc_unit, "MWh")
    check_constraints(battery, schedule, soc_at_start)

    # charge fully in the cheap price period (100 kWh -> 1000kWh)
    assert schedule[:4].sum() * 0.25 == 0.9

    # discharge fully in the expensive price period (1000 kWh -> 100 kWh)
    assert schedule[4:].sum() * 0.25 == -0.9


@pytest.mark.parametrize(
    "ts_field, ts_specs",
    [
        # The battery only has time to charge up to 950 kWh halfway
        (
            "power-capacity",
            [
                {
                    "start": "2015-01-02T15:00+01",
                    "end": "2015-01-02T17:00+01",
                    "value": "850 kW",
                }
            ],
        ),
        # Same, but the event time is specified with a duration instead of an end time
        (
            "power-capacity",
            [
                {
                    "start": "2015-01-02T15:00+01",
                    "duration": "PT2H",
                    "value": "850 kW",
                }
            ],
        ),
        # Can only charge up to 950 kWh halfway
        (
            "soc-maxima",
            [
                {
                    "datetime": "2015-01-02T16:00+01",
                    "value": "950 kWh",
                }
            ],
        ),
        # Must end up at a maximum of 200 kWh, for which it is cheapest to charge to 950 and then to discharge to 200
        (
            "soc-maxima",
            [
                {
                    "start": "2015-01-02T16:45+01",
                    "duration": "PT15M",
                    "value": "200 kWh",
                }
            ],
        ),
    ],
)
def test_battery_storage_with_time_series_in_flex_model(
    add_battery_assets,
    add_market_prices,
    db,
    ts_field,
    ts_specs,
):
    """
    Test scheduling a 1 MWh battery for 2h with a low -> high price transition with
    a time series used for the various flex-model fields.
    """

    soc_min = "100 kWh"
    soc_max = "1 MWh"
    soc_at_start = "100 kWh"

    epex_da, battery = get_sensors_from_db(
        db,
        add_battery_assets,
        battery_name="Test battery",
        power_sensor_name="power",
    )
    tz = pytz.timezone("Europe/Amsterdam")

    # transition from cheap to expensive (90 -> 100)
    start = tz.localize(datetime(2015, 1, 2, 15, 0, 0))
    end = tz.localize(datetime(2015, 1, 2, 17, 0, 0))
    resolution = timedelta(minutes=15)

    flex_model = {
        "soc-min": soc_min,
        "soc-max": soc_max,
        "soc-at-start": soc_at_start,
        "roundtrip-efficiency": 1,
        "storage-efficiency": 1,
        "power-capacity": "1 MW",
    }
    flex_model[ts_field] = ts_specs

    scheduler: Scheduler = StorageScheduler(
        battery,
        start,
        end,
        resolution,
        flex_model=flex_model,
        flex_context={
            "site-power-capacity": "1 MW",
        },
    )
    schedule = scheduler.compute()

    # Check if constraints were met
    soc_at_start = ur.Quantity(soc_at_start).to("MWh").magnitude
    check_constraints(battery, schedule, soc_at_start)

    # charge 850 kWh in the cheap price period (100 kWh -> 950kWh)
    assert schedule[:4].sum() * 0.25 == pytest.approx(0.85)

    # discharge fully or to what's needed in the expensive price period (950 kWh -> 100 or 200 kWh)
    if ts_field == "soc-minima":
        assert schedule[4:].sum() * 0.25 == pytest.approx(-0.75)
    else:
        assert schedule[4:].sum() * 0.25 == pytest.approx(-0.85)


def test_unavoidable_capacity_breach():
    """Check our ability to limit a capacity breach.

    We want to check two behaviours:
    1) The breach should be as small as possible (i.e. flattened from the top).
    2) The breach should not be repeated if that can be avoided (i.e. no taking advantage of created slacks).
    """
    start = pd.Timestamp("2020-01-01T00:00:00+01")
    end = pd.Timestamp("2020-01-02T00:00:00+01")
    resolution = timedelta(hours=1)
    soc_at_start = 0.4
    soc_max = 1
    soc_min = 0
    power_capacity = 0.1

    # This target means we must breach the consumption capacity (from 0.1 to 0.2)
    soc_target = 0.6
    soc_target_datetime = pd.Timestamp("2020-01-01T01:00:00+01")

    device_constraints = [
        initialize_df(StorageScheduler.COLUMNS, start, end, resolution)
    ]
    ems_constraints = initialize_df(StorageScheduler.COLUMNS, start, end, resolution)
    empty_commitment = initialize_df(
        [
            "quantity",
            "downwards deviation price",
            "upwards deviation price",
            "group",
        ],
        start,
        end,
        resolution,
    )
    # All commitments in this test are EMS-level and apply to device 0.
    # The new grouped_commitment_equalities requires a device column to couple
    # commitments to device flows.
    empty_commitment["device"] = 0
    commitments = []
    commitments.append(empty_commitment.copy())

    device_constraints[0]["max"] = soc_max - soc_at_start
    device_constraints[0]["min"] = soc_min - soc_at_start
    device_constraints[0]["derivative max"] = 1
    device_constraints[0]["derivative min"] = -1

    slope = np.arange(0, len(commitments[0])) / (len(commitments[0]) - 1)

    # Introduce an amazing chance to consume without costs
    slope[10] = -100

    # Day Ahead market commitment
    commitments[0]["quantity"] = 0
    commitments[0]["downwards deviation price"] = 90 + slope
    commitments[0]["upwards deviation price"] = 100 + slope
    # `len(commitments[0])` is the number of time slots. Each slot is part of a unique group.
    commitments[0]["group"] = list(range(len(commitments[0])))

    # Consumption Capacity Breach Commitment (1 group, so penalized once)
    commitments.append(empty_commitment.copy())
    commitments[-1]["quantity"] = power_capacity
    # positive price because breaching in the upwards (consumption) direction is penalized
    commitments[-1]["upwards deviation price"] = 1000
    # todo: also allow None values to model a one-sided commitment
    commitments[-1]["downwards deviation price"] = np.nan
    commitments[-1]["group"] = 1

    def run_scheduler(device_constraints):
        _, _, results, model = device_scheduler(
            device_constraints=device_constraints,
            ems_constraints=ems_constraints,
            commitments=commitments,
            initial_stock=soc_at_start,
        )
        assert results.solver.termination_condition == "optimal"

        schedule = initialize_series(
            data=[model.ems_power[0, j].value for j in model.j],
            start=start,
            end=end,
            resolution=resolution,
        )
        print(schedule)
        return schedule, results

    schedule, results = run_scheduler(device_constraints)

    # Discharge the whole battery, right at the end
    assert np.isclose(sum(schedule), -0.4)
    assert np.isclose(schedule.values[-1], -0.5)
    # Take advantage of the free consumption
    assert np.isclose(schedule.values[10], 0.1)
    # Do nothing otherwise
    assert all(np.isclose(schedule.values[:10], 0))
    assert all(np.isclose(schedule.values[11:-1], 0))

    targets = initialize_series(None, start, end, resolution)
    targets[soc_target_datetime] = soc_target
    # device_constraints[0]["equals"] = targets - soc_at_start

    # Convert SoC datetimes to periods with a start and end.
    soc_values = [{"datetime": soc_target_datetime, "value": soc_target}]
    for soc in soc_values:
        TimedEventSchema().check_time_window(soc)
    device_constraints[0]["equals"] = build_device_soc_values(
        soc_values=soc_values,
        soc_at_start=soc_at_start,
        start_of_schedule=start,
        end_of_schedule=end,
        resolution=resolution,
    )

    schedule, results = run_scheduler(device_constraints)

    # Discharge the whole battery
    assert np.isclose(max(schedule), 0.2)  # this is the breach
    # the breach should happen twice:
    # - once for reaching the SoC target, and
    # - once for exploiting the slack that was created for reaching the SoC target
    assert len(schedule[np.isclose(schedule, 0.2)]) == 2
    assert np.isclose(sum(schedule), -0.4)
    # Reach the target (from 0.4 to 0.6)
    assert np.isclose(schedule.values[0], 0.2)
    # Take (too much) advantage of the free consumption
    assert np.isclose(schedule.values[10], 0.2)
    # Do nothing otherwise
    assert all(np.isclose(schedule.values[1:10], 0))
    assert all(np.isclose(schedule.values[11:-1], 0))

    # Consumption Capacity Breach Commitment (n groups, so penalized with every breach)
    commitments.append(empty_commitment.copy())
    commitments[-1]["quantity"] = power_capacity
    # positive price because breaching in the upwards (consumption) direction is penalized
    commitments[-1]["upwards deviation price"] = 1000
    # todo: also allow None values to model a one-sided commitment
    commitments[-1]["downwards deviation price"] = np.nan
    commitments[-1]["group"] = list(range(len(commitments[0])))

    schedule, results = run_scheduler(device_constraints)

    # Discharge the whole battery
    assert np.isclose(max(schedule), 0.2)  # this is the breach
    # the breach should now happen only once, for reaching the SoC target
    assert len(schedule[np.isclose(schedule, 0.2)]) == 1
    assert np.isclose(sum(schedule), -0.4)
    # Reach the target (from 0.4 to 0.6)
    assert np.isclose(schedule.values[0], 0.2)
    # Take advantage of the free consumption
    assert np.isclose(schedule.values[10], 0.1)
    # Do nothing otherwise
    assert all(np.isclose(schedule.values[1:10], 0))
    assert all(np.isclose(schedule.values[11:-1], 0))


def test_multiple_commitments_per_group():
    """Check draining a battery while expanding the number of commitments:

    1) against increasing prices -> discharge all in the last step
    2) also with a limited capacity -> discharge as late as possible
    3) also with peak pricing -> discharge at a constant rate
    """
    start = pd.Timestamp("2020-01-01T00:00:00")
    end = pd.Timestamp("2020-01-02T00:00:00")
    resolution = timedelta(hours=1)
    soc_at_start = 0.4
    soc_max = 1
    soc_min = 0

    device_constraints = [
        initialize_df(StorageScheduler.COLUMNS, start, end, resolution)
    ]
    ems_constraints = initialize_df(StorageScheduler.COLUMNS, start, end, resolution)
    empty_commitment = initialize_df(
        [
            "quantity",
            "downwards deviation price",
            "upwards deviation price",
            "group",
        ],
        start,
        end,
        resolution,
    )
    # All commitments in this test apply to device 0.
    empty_commitment["device"] = 0
    commitments = []
    commitments.append(empty_commitment.copy())

    device_constraints[0]["max"] = soc_max - soc_at_start
    device_constraints[0]["min"] = soc_min - soc_at_start
    device_constraints[0]["derivative max"] = 1
    device_constraints[0]["derivative min"] = -1

    slope = np.arange(0, len(commitments[0])) / (len(commitments[0]) - 1)

    # Day Ahead market commitment
    commitments[0]["quantity"] = 0
    commitments[0]["downwards deviation price"] = 90 + slope
    commitments[0]["upwards deviation price"] = 100 + slope
    commitments[0]["group"] = list(range(len(commitments[0])))

    def run_scheduler():
        _, _, results, model = device_scheduler(
            device_constraints=device_constraints,
            ems_constraints=ems_constraints,
            commitments=commitments,
            initial_stock=soc_at_start,
        )
        assert results.solver.termination_condition == "optimal"

        schedule = initialize_series(
            data=[model.ems_power[0, j].value for j in model.j],
            start=start,
            end=end,
            resolution=resolution,
        )
        print(schedule)
        costs = value(model.costs)
        commitment_costs = model.commitment_costs
        return schedule, results, costs, commitment_costs

    schedule, results, costs, commitment_costs = run_scheduler()

    # Discharge the whole battery
    assert np.isclose(sum(schedule), -0.4)
    assert np.isclose(schedule.values[-1], -0.4)

    # Check costs
    assert costs == -36.4

    # Production Capacity Breach Commitment
    commitments.append(empty_commitment.copy())
    commitments[-1]["quantity"] = -0.1
    # negative price because breaching in the downwards (production) direction is penalized
    commitments[-1]["downwards deviation price"] = -1000
    # positive price because breaching in the upwards (consumption) direction is penalized
    # todo: also allow None values to model a one-sided commitment
    commitments[-1]["upwards deviation price"] = np.nan
    commitments[-1]["group"] = 1

    schedule, results, costs, commitment_costs = run_scheduler()

    # Discharge the whole battery
    assert np.isclose(sum(schedule), -0.4)
    assert all(np.isclose(schedule.values[-4:], [-0.1, -0.1, -0.1, -0.1]))

    # Check costs
    assert costs == (commitments[0]["downwards deviation price"][-4:] * -0.1).sum()

    # Peak Power Commitment
    commitments.append(empty_commitment.copy())
    commitments[-1]["quantity"] = 0
    # negative price because peaking in the downwards (production) direction is penalized
    commitments[-1]["downwards deviation price"] = -80
    # positive price because breaching in the upwards (consumption) direction is penalized
    commitments[-1]["upwards deviation price"] = 80
    commitments[-1]["group"] = 1

    schedule, results, costs, commitment_costs = run_scheduler()

    # Discharge the whole battery
    assert np.isclose(sum(schedule), -0.4)
    assert all(np.isclose(schedule.values, [-0.4 / len(schedule)] * len(schedule)))

    # Check costs
    cost_of_energy = (
        commitments[0]["downwards deviation price"] * (-0.4 / len(schedule))
    ).sum()
    cost_of_energy_peak = -80 * -0.4 / len(schedule)
    expected_cost = cost_of_energy + cost_of_energy_peak
    assert costs == pytest.approx(expected_cost)

    assert len(commitment_costs) == len(commitments)
    assert sum(commitment_costs.values()) == pytest.approx(expected_cost)


def test_multiple_devices_simultaneous_scheduler():
    """
    Test the device_scheduler for simultaneously scheduling multiple devices (2):
    - Schedules are created for each device.
    - Costs are calculated accurately.

    Test cases:
    1. All devices will reach target SOC
    2. Lower EMS capacity, some unmet demand
    """
    # Test configuration
    start = pd.Timestamp("2020-01-01T00:00:00")
    end = pd.Timestamp("2020-01-02T00:00:00")
    resolution = timedelta(hours=1)
    num_devices = 2

    # Device parameters
    soc_at_start = [0] * num_devices
    soc_max, soc_min = [1] * num_devices, [0] * num_devices
    start_datetime = ["2020-01-01 01:00:00"] * num_devices
    target_datetime = ["2020-01-01 06:00:00", "2020-01-01 03:00:00"]
    target_value = [1] * num_devices

    market_prices = [
        0.8598,
        1.4613,  # cheap from 01:00 to 02:00
        2430.3887,
        3000.1779,
        18.6619,  # cheap from 04:00 to 0:500
        369.3274,
        169.8719,
        174.2279,
        174.2279,
        174.2279,
        175.4258,
        1.5697,
        174.2763,
        174.2279,
        175.2564,
        202.6992,
        218.4413,
        229.9242,
        295.1069,
        240.7174,
        249.2479,
        238.2732,
        229.8395,
        216.5779,
    ]
    soc_target_penalty = 10000

    def initialize_combined_constraints(
        num_devices: int, max_derivative: float = 1, min_derivative: float = 0
    ):
        device_constraints = []
        for d in range(num_devices):
            constraints = initialize_df(
                StorageScheduler.COLUMNS, start, end, resolution
            )
            start_time = pd.Timestamp(start_datetime[d]) - timedelta(hours=1)
            constraints["max"] = soc_max[d] - soc_at_start[d]
            constraints["min"] = soc_min[d] - soc_at_start[d]
            constraints["derivative max"] = max_derivative
            constraints["derivative min"] = min_derivative
            constraints.loc[
                :start_time, ["max", "min", "derivative max", "derivative min"]
            ] = 0
            device_constraints.append(constraints)

        return device_constraints

    def initialize_combined_commitments(num_devices: int):
        commitments = []

        # Model energy contract for the site
        energy_commitment = initialize_energy_commitment(
            start=start,
            end=end,
            resolution=resolution,
            market_prices=market_prices,
        )
        # Couple the energy commitment to all devices so grouped_commitment_equalities
        # can properly link it to device flows. A scalar device_group label is required
        # to avoid creating a multi-dimensional Pyomo index from the device tuple.
        energy_commitment["device"] = [tuple(range(num_devices))] * len(
            energy_commitment
        )
        energy_commitment["device_group"] = "site"
        commitments.append(energy_commitment)

        # Model penalties for demand unmet per device
        for d in range(num_devices):
            device_commitment = initialize_device_commitment(
                start=start,
                end=end,
                resolution=resolution,
                device=d,
                target_datetime=target_datetime[d],
                target_value=target_value[d],
                soc_at_start=soc_at_start[d],
                soc_target_penalty=soc_target_penalty,
            )
            commitments.append(device_commitment)

        return commitments

    ems_constraints = initialize_df(StorageScheduler.COLUMNS, start, end, resolution)
    ems_constraints["derivative max"] = 1
    ems_constraints["derivative min"] = 0

    device_constraints = initialize_combined_constraints(num_devices)
    commitments = initialize_combined_commitments(num_devices)

    # Test case 1: No unmet demand
    initial_stocks = soc_at_start
    _, _, results, model = device_scheduler(
        device_constraints=device_constraints,
        ems_constraints=ems_constraints,
        commitments=commitments,
        initial_stock=initial_stocks,
    )
    assert results.solver.termination_condition == "optimal"

    schedules = [
        initialize_series(
            data=[model.ems_power[d, j].value for j in model.j],
            start=start,
            end=end,
            resolution=resolution,
        )
        for d in range(num_devices)
    ]

    individual_costs = [
        (
            d,
            sum(schedule.iloc[j] * market_prices[j] for j in range(len(market_prices))),
        )
        for d, schedule in enumerate(schedules)
    ]

    # Expected results with no unmet demand
    expected_schedules = [
        [0] * 4
        + [1]
        + [0] * 19,  # the first EV leaves later, and takes the second-cheapest slot
        [0, 1] + [0] * 22,  # the second EV leaves earlier, and gets the cheapest slot
    ]
    total_expected_demand = np.array(expected_schedules).sum()
    expected_individual_costs = [(0, 18.66), (1, 1.46)]

    # Assertions
    assert all(
        np.isclose(schedule, expected_schedules[d]).all()
        for d, schedule in enumerate(schedules)
    ), "Schedules mismatch: Device schedules do not match the expected schedules."

    assert all(
        device == d and pytest.approx(cost, 0.01) == expected_individual_costs[d][1]
        for d, (device, cost) in enumerate(individual_costs)
    ), "Individual costs mismatch: Costs for one or more devices are not calculated as expected."

    # Test case 2: With lower EMS capacity and unmet demand
    ems_constraints = initialize_df(StorageScheduler.COLUMNS, start, end, resolution)
    ems_constraints["derivative max"] = 0.25
    ems_constraints["derivative min"] = 0

    device_constraints = initialize_combined_constraints(
        num_devices,
        max_derivative=0.25,
        min_derivative=0,  # todo: change does not seem required
    )
    _, _, results, model = device_scheduler(
        device_constraints=device_constraints,
        ems_constraints=ems_constraints,
        commitments=commitments,
        initial_stock=initial_stocks,
    )
    assert results.solver.termination_condition == "optimal"

    schedules = [
        initialize_series(
            data=[model.ems_power[d, j].value for j in model.j],
            start=start,
            end=end,
            resolution=resolution,
        )
        for d in range(num_devices)
    ]

    individual_costs = [
        (
            d,
            sum(schedule.iloc[j] * market_prices[j] for j in range(len(market_prices))),
        )
        for d, schedule in enumerate(schedules)
    ]

    # Expected results with unfair unmet demand and not entirely unfair costs.
    # NB This problem has multiple optima: only the site-level (aggregate) schedule is unique,
    # while the per-device allocation of the charging slots
    # (and thereby the per-device costs, and even which device's demand goes unmet)
    # is an arbitrary tie-break that depends on the solver backend.
    # We therefore only check solver-independent properties here.
    expected_aggregate_schedule = [0, 0.25, 0.25, 0.25, 0.25, 0.25, 0.25] + [0] * 17
    total_expected_demand_unmet = total_expected_demand - np.array(
        expected_aggregate_schedule
    ).sum(dtype=float)
    assert total_expected_demand_unmet > 0
    expected_total_energy_costs = sum(
        power * price
        for power, price in zip(expected_aggregate_schedule, market_prices)
    )
    expected_total_costs = (
        expected_total_energy_costs + total_expected_demand_unmet * soc_target_penalty
    )

    # Assertions
    aggregate_schedule = sum(schedules)
    assert np.isclose(
        aggregate_schedule, expected_aggregate_schedule
    ).all(), "Schedules mismatch: The aggregate schedule does not match the expected aggregate schedule."

    total_costs = sum(cost for _, cost in individual_costs) + sum(
        model.commitment_costs[c] for c in (1, 2)  # the device (target) commitments
    )
    assert (
        pytest.approx(total_costs, 0.01) == expected_total_costs
    ), "Costs mismatch: Total costs are not calculated as expected."


def test_prefer_full_storage_skips_non_storage_devices(db, building):
    """Do not apply SoC-based storage preferences to non-storage devices such as PV."""

    battery = Sensor(
        name="mixed battery power sensor",
        generic_asset=building,
        event_resolution=timedelta(hours=1),
        unit="MW",
    )
    pv = Sensor(
        name="mixed pv power sensor",
        generic_asset=building,
        event_resolution=timedelta(hours=1),
        unit="MW",
        attributes={"is_strictly_non_positive": True},
    )
    db.session.add_all([battery, pv])
    db.session.commit()

    start = pd.Timestamp("2020-01-01T00:00:00", tz="Europe/Amsterdam")
    end = start + timedelta(hours=4)
    resolution = timedelta(hours=1)

    scheduler = StorageScheduler(
        asset_or_sensor=building,
        start=start,
        end=end,
        resolution=resolution,
        flex_model=[
            {
                "sensor": battery,
                "soc_at_start": 1.0,
                "soc_min": 0.0,
                "soc_max": 2.0,
                "power_capacity_in_mw": ur.Quantity("1 MW"),
                "consumption_capacity": ur.Quantity("1 MW"),
                "production_capacity": ur.Quantity("1 MW"),
                "prefer_charging_sooner": True,
                "prefer_curtailing_later": True,
            },
            {
                "sensor": pv,
                "power_capacity_in_mw": ur.Quantity("1 MW"),
                "consumption_capacity": ur.Quantity("0 MW"),
                "production_capacity": ur.Quantity("1 MW"),
                "prefer_charging_sooner": True,
                "prefer_curtailing_later": True,
            },
        ],
        flex_context={
            "consumption_price": ur.Quantity("100 EUR/MWh"),
            "production_price": ur.Quantity("100 EUR/MWh"),
            "shared_currency_unit": "EUR",
            "ems_power_capacity_in_mw": ur.Quantity("2 MW"),
        },
        return_multiple=True,
    )
    scheduler.config_deserialized = True

    schedule = scheduler.compute()

    assert isinstance(schedule, list)
    assert any(
        result.get("name") == "storage_schedule" and result.get("sensor") == battery
        for result in schedule
    )


def _add_parent_site(db, building, name: str) -> GenericAsset:
    """Add a fresh parent site for an alignment test.

    Note that we deliberately do not schedule on the shared (module-scoped) ``building``
    fixture asset directly: earlier tests move legacy sensor attributes into its
    flex-model, which ``collect_flex_config`` would then inject into our flex-model
    as an extra asset-only device entry.
    """
    site = GenericAsset(
        name=name,
        generic_asset_type=building.generic_asset_type,
        owner=building.owner,
        flex_context={},
    )
    db.session.add(site)
    db.session.flush()
    return site


def _add_battery_device(
    db, parent, battery_type, name: str, with_soc_sensor: bool = True
) -> tuple[Sensor, Sensor | None]:
    """Add a child battery asset with a power sensor and (optionally) a SoC sensor."""
    asset = GenericAsset(
        name=name,
        generic_asset_type=battery_type,
        owner=parent.owner,
        parent_asset_id=parent.id,
    )
    db.session.add(asset)
    db.session.flush()
    power_sensor = Sensor(
        name=f"{name} power",
        generic_asset=asset,
        event_resolution=timedelta(hours=1),
        unit="kW",
    )
    sensors = [power_sensor]
    soc_sensor = None
    if with_soc_sensor:
        soc_sensor = Sensor(
            name=f"{name} soc",
            generic_asset=asset,
            event_resolution=timedelta(0),
            unit="kWh",
        )
        sensors.append(soc_sensor)
    db.session.add_all(sensors)
    db.session.flush()
    return power_sensor, soc_sensor


def test_stock_only_entry_first_keeps_device_alignment(
    db, building, setup_generic_asset_types
):
    """A stock-only entry listed before the device entries must not shift device properties.

    The flex-model lists a stock-only entry first (carrying decoy power-capacity and
    charging-efficiency values), followed by two devices feeding the shared stock:

    - Device A: 1 kW power capacity, perfect charging efficiency (by default).
    - Device B: 9 kW power capacity, poor (10%) charging efficiency.

    Reaching the 2 kWh soc-minimum through device A is 10x cheaper, so a correctly
    aligned scheduler uses device A only. On misaligned code, each device inherits the
    previous entry's properties (A gets the decoys, B gets A's), flipping the optimum.
    """
    battery_type = setup_generic_asset_types["battery"]
    site = _add_parent_site(db, building, "alignment test site")
    a_power, a_soc = _add_battery_device(db, site, battery_type, "alignment test A")
    b_power, _ = _add_battery_device(
        db, site, battery_type, "alignment test B", with_soc_sensor=False
    )
    db.session.commit()

    resolution = timedelta(hours=1)
    start = pd.Timestamp("2020-01-01T00:00:00", tz="Europe/Amsterdam")
    end = start + 4 * resolution

    flex_model = [
        {
            # Stock-only entry (no power sensor): SoC parameters for the shared stock,
            # plus decoy device properties that no device should inherit.
            "state-of-charge": {"sensor": a_soc.id},
            "soc-at-start": "0 kWh",
            "soc-min": "0 kWh",
            "soc-max": "100 kWh",
            "soc-minima": [{"datetime": end.isoformat(), "value": "2 kWh"}],
            "power-capacity": "9 kW",  # decoy
            "charging-efficiency": "50%",  # decoy
        },
        {
            "sensor": a_power.id,
            "state-of-charge": {"sensor": a_soc.id},
            "power-capacity": "1 kW",
        },
        {
            "sensor": b_power.id,
            "state-of-charge": {"sensor": a_soc.id},
            "power-capacity": "9 kW",
            "charging-efficiency": "10%",
            # Lossy in both directions, so no free charge/discharge cycle exists and
            # the optimum is unique (otherwise "A charges 2" and "A charges 3 while
            # B discharges 1" are cost-equal under net site metering).
            "discharging-efficiency": "10%",
        },
    ]

    scheduler: Scheduler = StorageScheduler(
        asset_or_sensor=site,
        start=start,
        end=end,
        resolution=resolution,
        flex_model=flex_model,
        flex_context={
            "consumption-price": "100 EUR/MWh",
            "production-price": "0 EUR/MWh",
            "site-power-capacity": "100 kW",
        },
        return_multiple=True,
    )
    results = scheduler.compute()

    a_schedule = next(
        r["data"]
        for r in results
        if r.get("name") == "storage_schedule" and r.get("sensor") is a_power
    )
    b_schedule = next(
        r["data"]
        for r in results
        if r.get("name") == "storage_schedule" and r.get("sensor") is b_power
    )

    # Device A does all the charging (2 kWh), respecting its own 1 kW capacity.
    np.testing.assert_allclose(a_schedule.sum(), 2, atol=1e-3)
    assert (a_schedule <= 1 + 1e-3).all(), (
        "Device A charged above its own 1 kW power capacity, "
        "indicating it inherited the stock-only entry's decoy capacity."
    )
    # Device B (10% charging efficiency) is 10x more expensive per stored kWh, so it stays idle.
    np.testing.assert_allclose(b_schedule.abs().sum(), 0, atol=1e-3)


def test_device_without_soc_sensor_keeps_soc_params_when_stock_only_entry_present(
    db, building, setup_generic_asset_types
):
    """A device without a state-of-charge sensor must keep its own SoC parameters,
    also when a stock-only entry is present in the flex-model.

    Device C has no state-of-charge sensor, but carries its own soc-at-start and a
    1 kWh soc-target. On buggy code, the presence of the stock-only entry offsets the
    synthetic stock keys, so device C's SoC parameters are silently dropped and its
    target is never met.
    """
    battery_type = setup_generic_asset_types["battery"]
    site = _add_parent_site(db, building, "soc params test site")
    a_power, a_soc = _add_battery_device(db, site, battery_type, "soc params test A")
    c_power, _ = _add_battery_device(
        db, site, battery_type, "soc params test C", with_soc_sensor=False
    )
    db.session.commit()

    resolution = timedelta(hours=1)
    start = pd.Timestamp("2020-01-01T00:00:00", tz="Europe/Amsterdam")
    end = start + 4 * resolution

    flex_model = [
        {
            # Stock-only entry for device A's stock.
            "state-of-charge": {"sensor": a_soc.id},
            "soc-at-start": "0 kWh",
            "soc-min": "0 kWh",
            "soc-max": "100 kWh",
        },
        {
            "sensor": a_power.id,
            "state-of-charge": {"sensor": a_soc.id},
            "power-capacity": "1 kW",
        },
        {
            # Device C: no state-of-charge sensor, but its own SoC parameters.
            "sensor": c_power.id,
            "power-capacity": "2 kW",
            "soc-at-start": "0 kWh",
            "soc-min": "0 kWh",
            "soc-max": "100 kWh",
            "soc-targets": [{"datetime": end.isoformat(), "value": "1 kWh"}],
        },
    ]

    scheduler: Scheduler = StorageScheduler(
        asset_or_sensor=site,
        start=start,
        end=end,
        resolution=resolution,
        flex_model=flex_model,
        flex_context={
            "consumption-price": "100 EUR/MWh",
            "production-price": "0 EUR/MWh",
            "site-power-capacity": "100 kW",
        },
        return_multiple=True,
    )
    results = scheduler.compute()

    c_schedule = next(
        r["data"]
        for r in results
        if r.get("name") == "storage_schedule" and r.get("sensor") is c_power
    )
    # Device C charges 1 kWh in total to meet its own soc-target.
    np.testing.assert_allclose(c_schedule.sum(), 1, atol=1e-3)


def test_flex_context_commitments_target_devices_not_stock_only_entries(
    db, building, setup_generic_asset_types
):
    """Flex-context commitments must bind the scheduled devices, not stock-only entries.

    A regular (unscoped) commitment binds the *aggregate* flow of its commodity's
    devices as a single commitment (issue #2379). With a stock-only entry listed
    first, that single commitment should bind the scheduled devices (indices 0 and 1),
    and never the stock-only entry (which is not a flexible device), rather than one
    commitment per raw flex-model entry (indices 0, 1 and 2).
    """
    battery_type = setup_generic_asset_types["battery"]
    site = _add_parent_site(db, building, "commitment test site")
    a_power, a_soc = _add_battery_device(db, site, battery_type, "commitment test A")
    b_power, _ = _add_battery_device(
        db, site, battery_type, "commitment test B", with_soc_sensor=False
    )
    db.session.commit()

    resolution = timedelta(hours=1)
    start = pd.Timestamp("2020-01-01T00:00:00", tz="Europe/Amsterdam")
    end = start + 4 * resolution

    flex_model = [
        {
            "state-of-charge": {"sensor": a_soc.id},
            "soc-at-start": "0 kWh",
            "soc-min": "0 kWh",
            "soc-max": "100 kWh",
        },
        {
            "sensor": a_power.id,
            "state-of-charge": {"sensor": a_soc.id},
            "power-capacity": "1 kW",
        },
        {
            "sensor": b_power.id,
            "power-capacity": "2 kW",
        },
    ]

    scheduler: Scheduler = StorageScheduler(
        asset_or_sensor=site,
        start=start,
        end=end,
        resolution=resolution,
        flex_model=flex_model,
        flex_context={
            "consumption-price": "100 EUR/MWh",
            "production-price": "0 EUR/MWh",
            "site-power-capacity": "100 kW",
            "commitments": [
                {
                    "name": "test commitment",
                    "baseline": "0 kW",  # the commitment schema requires an explicit baseline
                    "up-price": "1 EUR/MWh",
                    "down-price": "-1 EUR/MWh",
                }
            ],
        },
        return_multiple=True,
    )
    *_, commitments = scheduler._prepare(skip_validation=True)

    test_commitments = [c for c in commitments if c.name == "test commitment"]
    num_devices = 2
    assert len(test_commitments) == 1, (
        f"Expected a single aggregate commitment binding all scheduled devices, "
        f"got {len(test_commitments)} (one per flex-model entry, including the "
        "stock-only entry)."
    )
    # The aggregate commitment binds all of its commodity's devices at once,
    # so each row of its device column is the tuple of scheduled device indices.
    commitment_devices = {int(d) for d in test_commitments[0].device.iloc[0]}
    assert commitment_devices == set(range(num_devices)), (
        f"Commitment targets device indices {sorted(commitment_devices)}, "
        f"expected {sorted(range(num_devices))} (the scheduled devices, not the "
        "stock-only entry)."
    )


def test_multi_device_flex_model_alignment(db, building, setup_generic_asset_types):
    """Regression test for two bugs in multi-device storage scheduling.

    The flex-model lists two devices under a common parent asset:

    - Device A: a normal storage device with a top-level ``sensor`` and no explicit
      ``power-capacity`` (so its capacity is looked up from its own asset's flex-model,
      a small 1 kW).
    - Device B: a storage device whose power sensor is referenced only via a nested
      ``consumption`` output reference (no top-level ``sensor``), with its own
      state-of-charge sensor and a much larger 9 kW ``power-capacity``.

    Device B is listed first so that, on unfixed code, filtering it out shifts the
    device/asset alignment for device A.

    Two bugs manifest without the fixes:

    1. Device B is silently dropped (misclassified as a stock-only entry because it has
       no top-level ``sensor``), so its consumption output sensor never receives a
       schedule.
    2. Because B is dropped, the remaining device A picks up B's (larger) power capacity
       through the misaligned device/asset zip, letting A charge above its own 1 kW
       capacity.
    """
    parent = _add_parent_site(db, building, "multi device test site")
    battery_type = setup_generic_asset_types["battery"]
    owner = parent.owner

    resolution = timedelta(hours=1)
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2020, 1, 1))
    end = start + 4 * resolution
    end_iso = end.isoformat()

    def make_device(name: str, power_capacity: str) -> tuple[Sensor, Sensor]:
        asset = GenericAsset(
            name=name,
            generic_asset_type=battery_type,
            owner=owner,
            parent_asset_id=parent.id,
            flex_model={"power-capacity": power_capacity},
        )
        db.session.add(asset)
        db.session.flush()
        power_sensor = Sensor(
            name=f"{name} power",
            generic_asset=asset,
            event_resolution=resolution,
            unit="kW",
        )
        soc_sensor = Sensor(
            name=f"{name} soc",
            generic_asset=asset,
            event_resolution=timedelta(0),
            unit="kWh",
        )
        db.session.add_all([power_sensor, soc_sensor])
        db.session.flush()
        return power_sensor, soc_sensor

    # Device A: small (1 kW) capacity, provided only via its asset's flex-model.
    a_power, a_soc = make_device("device A", "1 kW")
    # Device B: larger (9 kW) capacity, power sensor referenced only via "consumption".
    b_power, b_soc = make_device("device B", "9 kW")
    b_output = Sensor(
        name="device B consumption output",
        generic_asset=b_power.generic_asset,
        event_resolution=resolution,
        unit="kW",
    )
    db.session.add(b_output)
    db.session.commit()

    # Make the first slot the cheapest so that a device allowed to exceed 1 kW would
    # front-load its charging into slot 0 (revealing the wrong, larger capacity).
    index = initialize_index(start=start, end=end, resolution=resolution)
    consumption_prices = pd.Series([1, 100, 100, 100], index=index)

    # Device B is listed first, so dropping it (bug 2) shifts the alignment for device A.
    flex_model = [
        {
            "state-of-charge": {"sensor": b_soc.id},
            "consumption": {"sensor": b_output.id},
            "power-capacity": "9 kW",
            "soc-at-start": "0 kWh",
            "soc-min": "0 kWh",
            "soc-max": "100 kWh",
            "soc-minima": [{"datetime": end_iso, "value": "2 kWh"}],
        },
        {
            "sensor": a_power.id,
            "state-of-charge": {"sensor": a_soc.id},
            "soc-at-start": "0 kWh",
            "soc-min": "0 kWh",
            "soc-max": "100 kWh",
            "soc-minima": [{"datetime": end_iso, "value": "4 kWh"}],
        },
    ]

    scheduler: Scheduler = StorageScheduler(
        asset_or_sensor=parent,
        start=start,
        end=end,
        resolution=resolution,
        flex_model=flex_model,
        flex_context={
            "consumption-price": series_to_ts_specs(consumption_prices, unit="EUR/MWh"),
            "production-price": "0 EUR/MWh",
            "site-power-capacity": "100 kW",
            "soc-minima-breach-price": "6000 EUR/kWh",
        },
        return_multiple=True,
    )
    results = scheduler.compute()

    # Bug 1: device A must respect its own 1 kW capacity, not device B's 9 kW.
    a_schedule = next(
        r["data"]
        for r in results
        if r.get("name") == "storage_schedule" and r.get("sensor") is a_power
    )
    # Charge is in kW (sensor unit); allow a small numerical tolerance.
    assert (a_schedule <= 1 + 1e-3).all(), (
        "Device A charged above its own 1 kW power capacity, "
        "indicating it inherited device B's larger capacity through a misaligned zip."
    )
    # Sanity: device A still meets its 4 kWh soc-minimum (1 kW across all four hours).
    np.testing.assert_allclose(a_schedule.values, 1.0, atol=1e-3)

    # Bug 2: device B must be scheduled and its consumption output sensor must receive data.
    consumption_result = next(
        (
            r
            for r in results
            if r.get("name") == "consumption_schedule" and r.get("sensor") is b_output
        ),
        None,
    )
    assert (
        consumption_result is not None
    ), "Device B was dropped: its consumption output sensor received no schedule."
    # Device B charges 2 kWh in total (consumption is positive).
    b_consumption = consumption_result["data"]
    np.testing.assert_allclose(b_consumption.sum(), 2.0, atol=1e-3)


def test_multiple_devices_sequential_scheduler():
    start = pd.Timestamp("2023-01-01T00:00:00")
    end = pd.Timestamp("2023-01-02T00:00:00")
    resolution = timedelta(hours=1)

    soc_at_start = [0] * 2
    soc_max = [1] * 2
    soc_min = [0] * 2

    start_datetime = ["2023-01-01 01:00:00"] * 2
    target_datetime = [
        "2023-01-01 06:00:00",
        "2023-01-01 03:00:00",
    ]  # todo: problem with interpreting datetime of soc-target?
    target_value = [1] * 2

    market_prices = [
        0.8598,
        1.4613,  # cheap from 01:00 to 02:00
        2430.3887,
        3000.1779,
        18.6619,  # cheap from 04:00 to 0:500
        369.3274,
        169.8719,
        174.2279,
        174.2279,
        174.2279,
        175.4258,
        1.5697,
        174.2763,
        174.2279,
        175.2564,
        202.6992,
        218.4413,
        229.9242,
        295.1069,
        240.7174,
        249.2479,
        238.2732,
        229.8395,
        216.5779,
    ]
    soc_target_penalty = 10000

    def initialize_device_constraints(
        num_devices: int,
        soc_at_start: list[float],
        soc_max: list[float],
        soc_min: list[float],
        target_datetime: list[str],
        target_value: list[float],
        start_datetime: list[str],
    ):
        device_constraints = []
        for d in range(num_devices):
            constraints = initialize_df(
                StorageScheduler.COLUMNS, start, end, resolution
            )

            start_time = pd.Timestamp(start_datetime[d]) - timedelta(hours=1)

            constraints["max"] = soc_max[d] - soc_at_start[d]
            constraints["min"] = soc_min[d] - soc_at_start[d]
            constraints["derivative max"] = 1
            constraints["derivative min"] = 0
            # constraints.loc[target_datetime[d], "min"] = (
            #     target_value[d] - soc_at_start[d]
            # )
            constraints.loc[
                :start_time, ["max", "min", "derivative max", "derivative min"]
            ] = 0
            device_constraints.append(constraints)
        return device_constraints

    def initialize_ems_constraints():
        ems_constraints = initialize_df(
            StorageScheduler.COLUMNS, start, end, resolution
        )
        ems_constraints["derivative max"] = 1
        ems_constraints["derivative min"] = 0
        return ems_constraints

    def run_sequential_scheduler():
        num_devices = len(soc_at_start)

        device_constraints = initialize_device_constraints(
            num_devices=num_devices,
            soc_at_start=soc_at_start,
            soc_max=soc_max,
            soc_min=soc_min,
            target_datetime=target_datetime,
            target_value=target_value,
            start_datetime=start_datetime,
        )

        # Model energy contract for the site
        energy_commitment = initialize_energy_commitment(
            start=start,
            end=end,
            resolution=resolution,
            market_prices=market_prices,
        )
        # Couple the energy commitment to device 0 (each device is scheduled separately).
        energy_commitment["device"] = 0

        ems_constraints = initialize_ems_constraints()

        all_schedules = []
        total_costs = []
        combined_schedule = [0] * len(market_prices)
        unmet_targets = []

        for d in range(num_devices):
            initial_stock = soc_at_start[d]

            # Model penalties for demand unmet per device
            device_commitment = initialize_device_commitment(
                start=start,
                end=end,
                resolution=resolution,
                device=0,
                target_datetime=target_datetime[d],
                target_value=target_value[d],
                soc_at_start=soc_at_start[d],
                soc_target_penalty=soc_target_penalty,
            )

            # Compute the schedule for device d
            _, _, results, model = device_scheduler(
                device_constraints=[device_constraints[d]],
                ems_constraints=ems_constraints,
                commitments=[energy_commitment, device_commitment],
                initial_stock=initial_stock,
            )
            assert results.solver.termination_condition == "optimal"

            schedule = initialize_series(
                data=[model.ems_power[0, j].value for j in model.j],
                start=start,
                end=end,
                resolution=resolution,
            )
            all_schedules.append(schedule)

            for j in range(len(schedule)):
                combined_schedule[j] += schedule.iloc[j]

            # Determine new headroom
            ems_constraints["derivative max"] -= schedule
            ems_constraints["derivative min"] -= schedule

            total_cost = sum(
                schedule.iloc[j] * market_prices[j] for j in range(len(market_prices))
            )
            total_costs.append(total_cost)

            final_soc = initial_stock + sum(schedule)
            if final_soc < target_value[d]:
                unmet_targets.append((d, final_soc))

        return (
            all_schedules,
            total_costs,
            sum(total_costs),
            combined_schedule,
            unmet_targets,
        )

    schedules, costs, total_cost_all_devices, combined_schedule, unmet_targets = (
        run_sequential_scheduler()
    )

    expected_schedules = [
        [0, 1] + [0] * 22,  # the first EV leaves later, but takes the cheapest slot
        [0, 0, 1]
        + [0]
        * 21,  # the second EV leaves earlier, and gets the only (expensive) slot left
    ]
    expected_costs = [(0, 1.46), (1, 2430.39)]

    assert all(
        np.isclose(schedules[d], expected_schedules[d]).all()
        for d in range(len(schedules))
    ), "Schedules do not match expected values."

    assert all(
        pytest.approx(costs[d], 0.01) == expected_costs[d][1] for d in range(len(costs))
    ), "Costs do not match expected values."

    assert total_cost_all_devices == sum(
        expected_cost[1] for expected_cost in expected_costs
    ), "Total cost mismatch."


def test_resolve_soc_at_start_from_sensor_prefers_newest_equally_distant_belief(
    db, add_battery_assets
):
    _, battery = get_sensors_from_db(db, add_battery_assets)
    state_of_charge_sensor = next(
        sensor
        for sensor in battery.generic_asset.sensors
        if sensor.name == "state of charge"
    )
    source = DataSource("state-of-charge-test-source")
    db.session.add(source)

    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 2))

    db.session.add_all(
        [
            TimedBelief(
                sensor=state_of_charge_sensor,
                event_start=as_server_time(start - timedelta(minutes=15)),
                event_value=1000,
                belief_horizon=timedelta(0),
                source=source,
            ),
            TimedBelief(
                sensor=state_of_charge_sensor,
                event_start=as_server_time(start + timedelta(minutes=15)),
                event_value=2000,
                belief_horizon=timedelta(0),
                source=source,
            ),
        ]
    )
    db.session.commit()

    scheduler = StorageScheduler(
        battery,
        start,
        start + timedelta(hours=1),
        timedelta(minutes=15),
        flex_model={},
    )

    assert (
        scheduler._resolve_soc_at_start_from_sensor(
            state_of_charge_sensor,
            {"soc-max": "5 MWh"},
            battery,
        )
        == 2
    )


def test_resolve_soc_at_start_from_time_series_prefers_newest_boundary_value(
    db, add_battery_assets
):
    _, battery = get_sensors_from_db(db, add_battery_assets)
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 2))
    scheduler = StorageScheduler(
        battery,
        start,
        start + timedelta(hours=1),
        timedelta(minutes=15),
        flex_model={},
    )

    assert (
        scheduler._resolve_soc_at_start_from_time_series(
            [
                {
                    "start": (start - timedelta(minutes=15)).isoformat(),
                    "end": start.isoformat(),
                    "value": "1 MWh",
                },
                {
                    "start": start.isoformat(),
                    "end": (start + timedelta(minutes=15)).isoformat(),
                    "value": "2 MWh",
                },
            ],
            battery,
        )
        == 2
    )


def test_multi_device_battery_couples_stock_from_soc_sensor(
    db, building, setup_generic_asset_types
):
    """Field-shape regression: a battery in a multi-device flex-model,
    whose only SoC input is a state-of-charge *sensor* (no explicit ``soc-at-start``),
    must be scheduled with stock constraints - it cannot discharge more energy than its store holds.

    This mirrors the production shape of a battery under an apartment:
    the child asset's DB flex-model references the battery's power sensor via a nested output reference and its SoC via a state-of-charge sensor,
    and provides soc-min/soc-max but not soc-at-start.
    The starting SoC is a small 0.05 kWh,
    so a correctly coupled scheduler can only discharge ~0.05 kWh over the whole window,
    not power-capacity every step.
    """
    battery_type = setup_generic_asset_types["battery"]
    site = _add_parent_site(db, building, "stock coupling test site")
    power_sensor, soc_sensor = _add_battery_device(
        db, site, battery_type, "stock coupling battery"
    )
    # A second device keeps the flex-model a multi-device list (as in the field, where
    # several batteries live in the scheduled subtree), instead of collapsing to a
    # single-sensor dict.
    power_sensor_2, soc_sensor_2 = _add_battery_device(
        db, site, battery_type, "stock coupling battery 2"
    )
    db.session.commit()

    resolution = timedelta(hours=1)
    start = pd.Timestamp("2020-01-01T00:00:00", tz="Europe/Amsterdam")
    end = start + 4 * resolution

    # The store starts nearly empty (0.05 kWh), recorded on the state-of-charge sensor.
    source = DataSource("soc-coupling-test-source")
    db.session.add(source)
    db.session.add_all(
        [
            TimedBelief(
                sensor=soc_sensor,
                event_start=as_server_time(start.to_pydatetime()),
                event_value=0.05,  # kWh
                belief_horizon=timedelta(0),
                source=source,
            ),
            TimedBelief(
                sensor=soc_sensor_2,
                event_start=as_server_time(start.to_pydatetime()),
                event_value=0.05,  # kWh
                belief_horizon=timedelta(0),
                source=source,
            ),
        ]
    )
    db.session.commit()

    flex_model = [
        {
            # Power sensor referenced via a nested output reference (no top-level sensor).
            "consumption": {"sensor": power_sensor.id},
            "state-of-charge": {"sensor": soc_sensor.id},
            "soc-min": "0 kWh",
            "soc-max": "10 kWh",
            "power-capacity": "2.5 kW",
            # Forbid charging, so the only dischargeable energy is the initial store.
            "consumption-capacity": "0 kW",
        },
        {
            "consumption": {"sensor": power_sensor_2.id},
            "state-of-charge": {"sensor": soc_sensor_2.id},
            "soc-min": "0 kWh",
            "soc-max": "10 kWh",
            "power-capacity": "2.5 kW",
            "consumption-capacity": "0 kW",
        },
    ]

    scheduler: Scheduler = StorageScheduler(
        asset_or_sensor=site,
        start=start,
        end=end,
        resolution=resolution,
        flex_model=flex_model,
        flex_context={
            # Reward discharging (production) so the scheduler wants to empty the store.
            "consumption-price": "1000 EUR/MWh",
            "production-price": "1000 EUR/MWh",
            "site-power-capacity": "100 kW",
        },
        return_multiple=True,
    )
    results = scheduler.compute()

    # The device references its power sensor only via a nested consumption output
    # reference, so its schedule is emitted (once) as a consumption_schedule.
    schedule = next(
        r["data"]
        for r in results
        if r.get("name") == "consumption_schedule" and r.get("sensor") is power_sensor
    )
    # Net discharged energy (kW * 1h = kWh) cannot exceed the ~0.05 kWh in the store.
    discharged_kwh = -schedule.clip(upper=0).sum()
    assert discharged_kwh <= 0.05 + 1e-3, (
        f"Battery discharged {discharged_kwh:.3f} kWh from a 0.05 kWh store: "
        "the stock constraint is not coupled to the device."
    )


def test_multi_device_battery_couples_stock_from_percent_soc_sensor(
    db, building, setup_generic_asset_types
):
    """Same as test_multi_device_battery_couples_stock_from_soc_sensor,
    but the state-of-charge sensor records percentages,
    so resolving the starting stock needs the entry's own soc-max for the unit conversion (0.5% of 10 kWh = 0.05 kWh).
    """
    battery_type = setup_generic_asset_types["battery"]
    site = _add_parent_site(db, building, "percent stock coupling test site")
    power_sensor, _ = _add_battery_device(
        db, site, battery_type, "percent stock coupling battery", with_soc_sensor=False
    )
    power_sensor_2, _ = _add_battery_device(
        db,
        site,
        battery_type,
        "percent stock coupling battery 2",
        with_soc_sensor=False,
    )
    soc_sensor = Sensor(
        name="percent stock coupling soc",
        generic_asset=power_sensor.generic_asset,
        event_resolution=timedelta(0),
        unit="%",
    )
    db.session.add(soc_sensor)
    db.session.flush()

    resolution = timedelta(hours=1)
    start = pd.Timestamp("2020-01-01T00:00:00", tz="Europe/Amsterdam")
    end = start + 4 * resolution

    source = DataSource("percent-soc-coupling-test-source")
    db.session.add(source)
    db.session.add(
        TimedBelief(
            sensor=soc_sensor,
            event_start=as_server_time(start.to_pydatetime()),
            event_value=0.5,  # % of soc-max (10 kWh) = 0.05 kWh
            belief_horizon=timedelta(0),
            source=source,
        )
    )
    db.session.commit()

    flex_model = [
        {
            "sensor": power_sensor.id,
            "state-of-charge": {"sensor": soc_sensor.id},
            "soc-min": "0 kWh",
            "soc-max": "10 kWh",
            "power-capacity": "2.5 kW",
            "consumption-capacity": "0 kW",  # forbid charging
        },
        {
            # A second device keeps the flex-model in multi-device mode.
            "sensor": power_sensor_2.id,
            "soc-at-start": "0 kWh",
            "soc-min": "0 kWh",
            "soc-max": "10 kWh",
            "power-capacity": "2.5 kW",
            "consumption-capacity": "0 kW",
        },
    ]

    scheduler: Scheduler = StorageScheduler(
        asset_or_sensor=site,
        start=start,
        end=end,
        resolution=resolution,
        flex_model=flex_model,
        flex_context={
            "consumption-price": "1000 EUR/MWh",
            "production-price": "1000 EUR/MWh",
            "site-power-capacity": "100 kW",
        },
        return_multiple=True,
    )
    results = scheduler.compute()

    schedule = next(
        r["data"]
        for r in results
        if r.get("name") == "storage_schedule" and r.get("sensor") is power_sensor
    )
    discharged_kwh = -schedule.clip(upper=0).sum()
    assert discharged_kwh <= 0.05 + 1e-3, (
        f"Battery discharged {discharged_kwh:.3f} kWh from a 0.05 kWh store: "
        "the percent-based state of charge was not converted using the entry's soc-max."
    )


def test_multi_device_battery_fails_on_unresolvable_soc_sensor(
    db, building, setup_generic_asset_types
):
    """A state of charge that is given but cannot be resolved fails the schedule,
    in line with single-sensor mode:
    a device must not silently be scheduled without stock constraints."""
    battery_type = setup_generic_asset_types["battery"]
    site = _add_parent_site(db, building, "unresolvable soc test site")
    power_sensor, soc_sensor = _add_battery_device(
        db, site, battery_type, "unresolvable soc battery"
    )
    power_sensor_2, _ = _add_battery_device(
        db, site, battery_type, "unresolvable soc battery 2", with_soc_sensor=False
    )
    db.session.commit()

    resolution = timedelta(hours=1)
    start = pd.Timestamp("2020-01-01T00:00:00", tz="Europe/Amsterdam")
    end = start + 4 * resolution

    flex_model = [
        {
            # The state-of-charge sensor holds no recent value.
            "sensor": power_sensor.id,
            "state-of-charge": {"sensor": soc_sensor.id},
            "soc-min": "0 kWh",
            "soc-max": "10 kWh",
            "power-capacity": "2.5 kW",
        },
        {
            # A second device keeps the flex-model in multi-device mode.
            "sensor": power_sensor_2.id,
            "soc-at-start": "0 kWh",
            "soc-min": "0 kWh",
            "soc-max": "10 kWh",
            "power-capacity": "2.5 kW",
        },
    ]

    scheduler: Scheduler = StorageScheduler(
        asset_or_sensor=site,
        start=start,
        end=end,
        resolution=resolution,
        flex_model=flex_model,
        flex_context={
            "consumption-price": "1000 EUR/MWh",
            "production-price": "1000 EUR/MWh",
            "site-power-capacity": "100 kW",
        },
        return_multiple=True,
    )
    with pytest.raises(ValueError, match="No recent state-of-charge value"):
        scheduler.compute()


@pytest.mark.parametrize(
    "consumption_capacity, production_capacity, power_capacity, idle",
    [
        # Pinned at zero throughout: nothing can flow, so the starting stock does not matter.
        ("0 kW", "0 kW", None, True),
        # Pinned at zero by its power capacity alone.
        (None, None, "0 kW", True),
        # Able to move power by its power capacity alone: still fails.
        (None, None, "2.5 kW", False),
        (
            [
                {
                    "start": "2020-01-01T00:00+01:00",
                    "end": "2020-01-01T04:00+01:00",
                    "value": "0 kW",
                }
            ],
            "0 kW",
            None,
            True,
        ),
        # Able to charge: the starting stock matters, so a missing reading still fails.
        ("2.5 kW", "0 kW", None, False),
        # Idle at first, able to charge later (an expected arrival): still fails.
        (
            [
                {
                    "start": "2020-01-01T00:00+01:00",
                    "end": "2020-01-01T02:00+01:00",
                    "value": "0 kW",
                },
                {
                    "start": "2020-01-01T02:00+01:00",
                    "end": "2020-01-01T04:00+01:00",
                    "value": "2.5 kW",
                },
            ],
            "0 kW",
            None,
            False,
        ),
    ],
)
def test_multi_device_idle_device_needs_no_recent_soc(
    request,
    db,
    building,
    setup_generic_asset_types,
    consumption_capacity,
    production_capacity,
    power_capacity,
    idle,
):
    """A device whose power is pinned at zero throughout the schedule, such as a charger without a car,
    is scheduled without a recent state-of-charge reading:
    its stock cannot change, so no stock constraints are needed.
    A device that can move power at any time in the schedule still needs one."""
    battery_type = setup_generic_asset_types["battery"]
    # The db fixture keeps its data across the parametrized cases, so each case names its assets apart.
    case = request.node.callspec.id
    site = _add_parent_site(db, building, f"idle device soc test site {case}")
    power_sensor, soc_sensor = _add_battery_device(
        db, site, battery_type, f"idle device without soc reading {case}"
    )
    power_sensor_2, _ = _add_battery_device(
        db,
        site,
        battery_type,
        f"idle device test battery 2 {case}",
        with_soc_sensor=False,
    )
    db.session.commit()

    resolution = timedelta(hours=1)
    start = pd.Timestamp("2020-01-01T00:00:00", tz="Europe/Amsterdam")
    end = start + 4 * resolution

    flex_model = [
        {
            # The state-of-charge sensor holds no recent value.
            "sensor": power_sensor.id,
            "state-of-charge": {"sensor": soc_sensor.id},
            "soc-min": "0 kWh",
            "soc-max": "60 kWh",
            **{
                field: capacity
                for field, capacity in (
                    ("consumption-capacity", consumption_capacity),
                    ("production-capacity", production_capacity),
                    ("power-capacity", power_capacity),
                )
                if capacity is not None
            },
        },
        {
            # A second device keeps the flex-model in multi-device mode.
            "sensor": power_sensor_2.id,
            "soc-at-start": "0 kWh",
            "soc-min": "0 kWh",
            "soc-max": "10 kWh",
            "power-capacity": "2.5 kW",
        },
    ]

    scheduler: Scheduler = StorageScheduler(
        asset_or_sensor=site,
        start=start,
        end=end,
        resolution=resolution,
        flex_model=flex_model,
        flex_context={
            "consumption-price": "1000 EUR/MWh",
            "production-price": "1000 EUR/MWh",
            "site-power-capacity": "100 kW",
        },
        return_multiple=True,
    )
    if not idle:
        with pytest.raises(ValueError, match="No recent state-of-charge value"):
            scheduler.compute()
        return
    schedules = scheduler.compute()
    idle_schedule = next(
        s["data"]
        for s in schedules
        if s.get("name") == "storage_schedule" and s["sensor"] == power_sensor
    )
    assert (idle_schedule.abs() < 1e-9).all()


def test_asset_scheduler_charges_from_default_zero_soc(
    db, building, setup_generic_asset_types
):
    """An asset-scheduled battery can meet a soft minimum without ``soc-at-start``.

    Asset scheduling uses the list-based flex-model path even when only one power
    sensor is scheduled. With no explicit or measured starting SoC, the battery
    defaults to empty and charges 2 kWh to reach its soft minimum. This exercises
    the commitment calculation that previously multiplied ``None`` by a float.
    """
    battery_type = setup_generic_asset_types["battery"]
    site = _add_parent_site(db, building, "default starting soc charging test site")
    power_sensor, _ = _add_battery_device(
        db,
        site,
        battery_type,
        "default starting soc charging battery",
        with_soc_sensor=False,
    )
    db.session.commit()

    resolution = timedelta(hours=1)
    start = pd.Timestamp("2020-01-01T00:00:00", tz="Europe/Amsterdam")
    end = start + 4 * resolution

    scheduler: Scheduler = StorageScheduler(
        asset_or_sensor=site,
        start=start,
        end=end,
        resolution=resolution,
        flex_model=[
            {
                "sensor": power_sensor.id,
                "soc-minima": [{"datetime": end.isoformat(), "value": "2 kWh"}],
                "power-capacity": "1 kW",
                "consumption-capacity": "1 kW",
                "production-capacity": "0 kW",
            },
        ],
        flex_context={
            "consumption-price": "100 EUR/MWh",
            "production-price": "0 EUR/MWh",
            "site-power-capacity": "100 kW",
            "soc-minima-breach-price": "1 EUR/kWh",
        },
        return_multiple=True,
    )

    results = scheduler.compute()
    schedule = next(
        result["data"]
        for result in results
        if result.get("name") == "storage_schedule"
        and result.get("sensor") is power_sensor
    )
    assert schedule.sum() == pytest.approx(2)


def test_asset_scheduler_cannot_discharge_from_default_zero_soc(
    db, building, setup_generic_asset_types
):
    """Hard SoC bounds remain active when an asset-scheduled battery defaults empty.

    Discharging is financially attractive and charging is disabled. The resulting
    idle schedule demonstrates that the default zero starting SoC is connected to
    the hard lower bound; without stock constraints, the optimizer would discharge
    energy that the battery does not hold.
    """
    battery_type = setup_generic_asset_types["battery"]
    site = _add_parent_site(db, building, "default starting soc safety test site")
    power_sensor, _ = _add_battery_device(
        db,
        site,
        battery_type,
        "default starting soc safety battery",
        with_soc_sensor=False,
    )
    db.session.commit()

    resolution = timedelta(hours=1)
    start = pd.Timestamp("2020-01-01T00:00:00", tz="Europe/Amsterdam")
    end = start + 4 * resolution

    scheduler: Scheduler = StorageScheduler(
        asset_or_sensor=site,
        start=start,
        end=end,
        resolution=resolution,
        flex_model=[
            {
                "sensor": power_sensor.id,
                "soc-min": "0 kWh",
                "soc-max": "1 kWh",
                "power-capacity": "1 kW",
                "consumption-capacity": "0 kW",
                "production-capacity": "1 kW",
            }
        ],
        flex_context={
            "consumption-price": "1000 EUR/MWh",
            "production-price": "1000 EUR/MWh",
            "site-power-capacity": "100 kW",
        },
        return_multiple=True,
    )

    results = scheduler.compute()
    schedule = next(
        result["data"]
        for result in results
        if result.get("name") == "storage_schedule"
        and result.get("sensor") is power_sensor
    )
    assert np.allclose(schedule, 0)


def test_battery_solver_respects_operation_mode_bands(db, add_battery_assets):
    """StorageScheduler.compute() must actually wire "operation-modes" from the
    flex-model through to the LP's device power bands.

    The device is confined to a discrete power band {0 MW} U [0.4 MW, 0.5 MW], and
    priced/targeted such that, without the bands, the cost-optimal schedule would use
    an intermediate power value (0.2 MW) outside of that band (as demonstrated at the
    LP level in test_operation_modes.py::test_device_scheduler_without_bands_uses_fractional_power
    and test_device_scheduler_with_min_power_band). If StorageScheduler stopped reading
    "operation-modes" from the flex-model and passing device_power_bands into
    device_scheduler(), this test would start seeing schedule values like 0.2 MW,
    which lie outside the allowed band.
    """
    _epex_da, battery = get_sensors_from_db(db, add_battery_assets)

    resolution = timedelta(hours=1)
    start = pd.Timestamp("2020-03-02T00:00:00", tz="Europe/Amsterdam")
    end = start + 4 * resolution

    # Cheap in steps 1 and 3, expensive in steps 0 and 2 (mirrors the LP-level fixture).
    consumption_prices = pd.Series(
        [10, 1, 10, 1],
        index=pd.date_range(start, end, freq=resolution, inclusive="left"),
    )

    flex_model = {
        "soc-at-start": "0 MWh",
        "soc-min": "0 MWh",
        "soc-max": "5 MWh",
        "soc-targets": [{"datetime": end.isoformat(), "value": "1.2 MWh"}],
        "power-capacity": "0.5 MW",
        "production-capacity": "0 MW",
        "consumption-capacity": "0.5 MW",
        "operation-modes": [
            {"consumption-range": ["0 MW", "0 MW"]},
            {"consumption-range": ["0.4 MW", "0.5 MW"]},
        ],
    }

    scheduler: Scheduler = StorageScheduler(
        battery,
        start,
        end,
        resolution,
        flex_model=flex_model,
        flex_context={
            "consumption-price": series_to_ts_specs(consumption_prices, unit="EUR/MWh"),
            "production-price": "0 EUR/MWh",
            "site-power-capacity": "2 MW",
        },
    )
    schedule = scheduler.compute()

    atol = 1e-3
    for v in schedule.values:
        if np.isnan(v):
            continue
        assert np.isclose(v, 0, atol=atol) or (
            0.4 - atol <= v <= 0.5 + atol
        ), f"Scheduled power {v} MW violates the operation-mode band {{0}} U [0.4, 0.5] MW"

    # Sanity: the target is still met, and at least one step actually lands in the
    # non-zero band (i.e. the constraint was exercised, not just trivially satisfied).
    assert np.isclose(
        schedule.sum() * (resolution / timedelta(hours=1)), 1.2, atol=atol
    )
    assert any(
        0.4 - atol <= v <= 0.5 + atol for v in schedule.values if not np.isnan(v)
    )


def test_battery_solver_passes_device_power_bands_to_device_scheduler(
    db, add_battery_assets
):
    """Regression guard for severed operation-modes wiring.

    Spies on ``device_scheduler`` (as imported into
    ``flexmeasures.data.models.planning.storage``) to assert that, when the flex-model
    declares "operation-modes" for a device, StorageScheduler.compute() actually
    forwards a non-empty ``device_power_bands`` entry for that device. This is a
    direct trap for the specific regression where StorageScheduler stops reading
    "operation-modes" from the flex-model and/or stops passing device_power_bands
    into device_scheduler(), even if such a change happened to not alter the schedule
    values in a particular test's price/target scenario.
    """
    _epex_da, battery = get_sensors_from_db(db, add_battery_assets)

    resolution = timedelta(hours=1)
    start = pd.Timestamp("2020-03-03T00:00:00", tz="Europe/Amsterdam")
    end = start + 4 * resolution

    flex_model = {
        "soc-at-start": "0 MWh",
        "soc-min": "0 MWh",
        "soc-max": "5 MWh",
        "power-capacity": "0.5 MW",
        "operation-modes": [
            {"consumption-range": ["0 MW", "0 MW"]},
            {"consumption-range": ["0.5 MW", "0.5 MW"]},
        ],
    }

    scheduler: Scheduler = StorageScheduler(
        battery,
        start,
        end,
        resolution,
        flex_model=flex_model,
        flex_context={
            "consumption-price": "10 EUR/MWh",
            "production-price": "0 EUR/MWh",
            "site-power-capacity": "2 MW",
        },
    )

    with mock.patch(
        "flexmeasures.data.models.planning.storage.device_scheduler",
        wraps=device_scheduler,
    ) as mocked_device_scheduler:
        scheduler.compute()

    assert mocked_device_scheduler.called
    _, call_kwargs = mocked_device_scheduler.call_args
    device_power_bands = call_kwargs.get("device_power_bands")
    assert device_power_bands is not None
    assert any(band for band in device_power_bands), (
        "device_scheduler() was called without any device_power_bands, even though "
        "the flex-model declared operation-modes. This indicates the operation-modes "
        "wiring inside StorageScheduler has been severed."
    )


def test_battery_solver_inflexible_key_equivalence(
    setup_planning_test_data,
    add_battery_assets,
    add_inflexible_device_forecasts,
    db,
):
    """The deprecated inflexible-device-sensors field and the sign-explicit
    inflexible-production field yield identical schedules.

    The fixture's inflexible devices store production-positive data (PV positive,
    residual demand negative) without a consumption_is_positive attribute, so the
    deprecated field's attribute-driven read matches the inflexible-production
    convention exactly.
    """
    epex_da, battery = get_sensors_from_db(db, add_battery_assets)
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 1))
    end = tz.localize(datetime(2015, 1, 2))
    resolution = timedelta(minutes=15)
    soc_at_start = 2.5  # MWh

    inflexible_sensor_ids = [s.id for s in add_inflexible_device_forecasts.keys()]
    flex_contexts = [
        {
            "inflexible-device-sensors": inflexible_sensor_ids,
            "site-power-capacity": "2 MW",
        },
        {
            "inflexible-production": [
                {"sensor": sensor_id} for sensor_id in inflexible_sensor_ids
            ],
            "site-power-capacity": "2 MW",
        },
    ]
    schedules = []
    for flex_context in flex_contexts:
        scheduler: Scheduler = StorageScheduler(
            battery,
            start,
            end,
            resolution,
            flex_model={"soc-at-start": f"{soc_at_start} MWh"},
            flex_context=flex_context,
        )
        schedules.append(scheduler.compute())

    pd.testing.assert_series_equal(schedules[0], schedules[1])


def test_battery_solver_inflexible_sign_flip(
    setup_planning_test_data,
    add_battery_assets,
    add_inflexible_device_forecasts,
    db,
):
    """Listing the same sensor under inflexible-consumption vs inflexible-production
    flips the sign of its power values in the scheduling problem.

    We check the derivative-equals device constraint built for the PV sensor
    under either key.
    """
    from flexmeasures.data.models.planning.utils import get_power_values

    _, battery = get_sensors_from_db(db, add_battery_assets)
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 1))
    end = tz.localize(datetime(2015, 1, 2))
    resolution = timedelta(minutes=15)
    pv_sensor = next(iter(add_inflexible_device_forecasts.keys()))

    power_as_production = get_power_values(
        query_window=(start, end),
        resolution=resolution,
        beliefs_before=None,
        sensor=pv_sensor,
        consumption_is_positive=False,
    )
    power_as_consumption = get_power_values(
        query_window=(start, end),
        resolution=resolution,
        beliefs_before=None,
        sensor=pv_sensor,
        consumption_is_positive=True,
    )
    assert np.allclose(power_as_production, -power_as_consumption)
    assert (power_as_production != 0).any()
