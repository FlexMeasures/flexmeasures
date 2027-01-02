import logging
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

import pytz
import pytest

import numpy as np
from marshmallow import ValidationError
import pandas as pd
from timely_beliefs import NominalDuration

from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType
from flexmeasures.data.models.planning import Scheduler
from flexmeasures.data.models.planning.exceptions import InfeasibleProblemException
from flexmeasures.data.models.planning.linear_optimization import device_scheduler
from flexmeasures.data.models.planning.soc_projection import (
    project_off_tick_soc_at_start,
    project_off_tick_soc_constraints,
)
from flexmeasures.data.models.planning.storage import (
    StorageScheduler,
    duration_of_events_around,
    validate_power_constraints,
)
from flexmeasures.data.schemas.scheduling.storage import StorageFlexModelSchema
from flexmeasures.data.models.planning.utils import initialize_df, initialize_index
from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.time_series import Sensor, TimedBelief
from flexmeasures.data.models.planning.tests.utils import (
    check_constraints,
    get_sensors_from_db,
    series_to_ts_specs,
)
from flexmeasures.data.services.utils import get_or_create_model
from flexmeasures.data.services.scheduling_result import SchedulingJobResult


def test_battery_solver_multi_commitment(add_battery_assets, db):
    _, battery = get_sensors_from_db(
        db, add_battery_assets, battery_name="Test battery"
    )
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 1))
    end = tz.localize(datetime(2015, 1, 2))
    resolution = timedelta(minutes=15)
    soc_at_start = 0.4
    index = initialize_index(start=start, end=end, resolution=resolution)
    production_prices = pd.Series(90, index=index)
    consumption_prices = pd.Series(100, index=index)

    # Add consumption and production output sensors to the battery asset
    consumption_output_sensor = Sensor(
        name="consumption output",
        generic_asset=battery.generic_asset,
        unit="kW",
        event_resolution=resolution,
    )
    production_output_sensor = Sensor(
        name="production output",
        generic_asset=battery.generic_asset,
        unit="kW",
        event_resolution=resolution,
    )
    db.session.add(consumption_output_sensor)
    db.session.add(production_output_sensor)
    db.session.flush()

    scheduler: Scheduler = StorageScheduler(
        battery,
        start,
        end,
        resolution,
        flex_model={
            "soc-at-start": f"{soc_at_start} MWh",
            "soc-min": "0 MWh",
            "consumption": {"sensor": consumption_output_sensor.id},
            "production": {"sensor": production_output_sensor.id},
            "soc-max": "1 MWh",
            "power-capacity": "1 MVA",
            "soc-minima": [
                {
                    "datetime": "2015-01-02T00:00:00+01:00",
                    "value": "1 MWh",
                }
            ],
            "prefer-charging-sooner": False,
        },
        flex_context={
            "consumption-price": series_to_ts_specs(consumption_prices, unit="EUR/MWh"),
            "production-price": series_to_ts_specs(production_prices, unit="EUR/MWh"),
            "site-power-capacity": "2 MW",  # should be big enough to avoid any infeasibilities
            "site-consumption-capacity": "1 kW",  # we'll need to breach this to reach the target
            "site-consumption-breach-price": "1000 EUR/kW",
            "site-production-breach-price": "1000 EUR/kW",
            "site-peak-consumption": "20 kW",
            "site-peak-production": "20 kW",
            "site-peak-consumption-price": "260 EUR/MW",
            # Cheap commitments that are not expected to affect the resulting schedule
            "commitments": [
                {
                    "name": "a sample commitment penalizing peaks",
                    "baseline": [
                        {
                            "value": "0 kW",
                            "start": start.isoformat(),
                            "end": end.isoformat(),
                        }
                    ],
                    "up-price": "1 EUR/MW",
                    "down-price": [
                        {
                            "value": "-1 EUR/MW",
                            "start": start.isoformat(),
                            "end": end.isoformat(),
                        }
                    ],
                },
                {
                    "name": "a sample commitment penalizing demand/supply",
                    "baseline": "0 kW",  # the commitment schema requires an explicit baseline
                    "up-price": "1 EUR/MWh",
                    "down-price": "-1 EUR/MWh",
                },
                {
                    # Deliberately shadows a scheduler-internal commitment name,
                    # to check its costs get reported under a "(custom)" suffix.
                    # Zero prices, so it does not affect the schedule or other costs.
                    "name": "electricity net energy",
                    "baseline": "0 kW",
                    "up-price": "0 EUR/MWh",
                },
            ],
            # The following is a constant price, but this checks currency conversion in case a later price field is
            # set to a time series specs (i.e. a list of dicts, where each dict represents a time slot)
            "site-peak-production-price": series_to_ts_specs(
                pd.Series(260, production_prices.index), unit="EUR/MW"
            ),
            "soc-minima-breach-price": "6000 EUR/kWh",  # high breach price (to mimic a hard constraint)
        },
        return_multiple=True,
    )
    results = scheduler.compute()

    schedule = results[0]["data"]
    costs = results[1]["data"]
    costs_unit = results[1]["unit"]
    assert costs_unit == "EUR"

    # Check if constraints were met
    check_constraints(battery, schedule, soc_at_start)

    # Check for constant charging profile (minimizing the consumption breach)
    np.testing.assert_allclose(schedule, (1 - 0.4) / 24)

    # Check costs are correct
    # 60 EUR for 600 kWh consumption priced at 100 EUR/MWh
    np.testing.assert_almost_equal(costs["electricity net energy"], 100 * (1 - 0.4))
    # 24000 EUR for any 24 kW consumption breach priced at 1000 EUR/kW
    np.testing.assert_almost_equal(
        costs["electricity any consumption breach"], 1000 * (25 - 1)
    )
    # 24000 EUR for each 24 kW consumption breach per hour priced at 1000 EUR/kWh
    np.testing.assert_almost_equal(
        costs["electricity all consumption breaches"], 1000 * (25 - 1) * 96 / 4
    )
    # No production breaches
    np.testing.assert_almost_equal(costs["electricity any production breach"], 0)
    np.testing.assert_almost_equal(costs["electricity all production breaches"], 0 * 96)
    # 1.3 EUR for the 5 kW extra consumption peak priced at 260 EUR/MW
    np.testing.assert_almost_equal(
        costs["electricity consumption peak"], 260 / 1000 * (25 - 20)
    )
    # No production peak
    np.testing.assert_almost_equal(costs["electricity production peak"], 0)

    # Sample commitments (reported under their user-given names)
    np.testing.assert_almost_equal(
        costs["a sample commitment penalizing peaks"], 4 * (1 - 0.4)
    )
    np.testing.assert_almost_equal(
        costs["a sample commitment penalizing demand/supply"], 1 * (1 - 0.4)
    )
    # The name-colliding custom commitment is reported under a "(custom)" suffix,
    # leaving the internal "electricity net energy" cost entry untouched (see above).
    np.testing.assert_almost_equal(costs["electricity net energy (custom)"], 0)

    # Check consumption/production output sensor schedules.
    # The battery charges at a constant rate (all positive values), so the consumption schedule
    # should match the power schedule in kW, and the production schedule should be all zeros.
    consumption_result = next(
        r for r in results if r.get("name") == "consumption_schedule"
    )
    production_result = next(
        r for r in results if r.get("name") == "production_schedule"
    )
    assert consumption_result["sensor"] is consumption_output_sensor
    assert consumption_result["unit"] == "kW"
    assert production_result["sensor"] is production_output_sensor
    assert production_result["unit"] == "kW"
    # Both sensors have the same resolution as the power sensor, so no resampling occurs.
    expected_kw = (1 - 0.4) / 24 * 1000  # MW -> kW
    np.testing.assert_allclose(consumption_result["data"], expected_kw)
    np.testing.assert_allclose(production_result["data"], 0)


def test_battery_relaxation(add_battery_assets, db):
    """Check that resolving SoC breaches is more important than resolving device power breaches.

    The battery is still charging with 25 kW between noon and 4 PM, when the consumption capacity is supposed to be 0.
    It is still charging because resolving the still unmatched SoC minima takes precedence
    through the default SoC breach prices.
    """
    _, battery = get_sensors_from_db(
        db, add_battery_assets, battery_name="Test battery"
    )
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 1))
    end = tz.localize(datetime(2015, 1, 2))
    resolution = timedelta(minutes=15)
    soc_at_start = 0.4
    index = initialize_index(start=start, end=end, resolution=resolution)
    consumption_prices = pd.Series(100, index=index)
    # Introduce arbitrage opportunity
    consumption_prices["2015-01-01T16:00:00+01:00":"2015-01-01T17:00:00+01:00"] = (
        0  # cheap energy
    )
    consumption_prices["2015-01-01T17:00:00+01:00":"2015-01-01T18:00:00+01:00"] = (
        1000  # expensive energy
    )
    production_prices = consumption_prices - 10
    device_power_breach_price = 100

    # Set up consumption/production capacity as a time series
    # i.e. it takes 16 hours to go from 0.4 to 0.8 MWh
    consumption_capacity_in_mw = 0.025
    consumption_capacity = pd.Series(consumption_capacity_in_mw, index=index)
    consumption_capacity["2015-01-01T12:00:00+01:00":"2015-01-01T18:00:00+01:00"] = (
        0  # no charging
    )
    production_capacity = consumption_capacity

    scheduler: Scheduler = StorageScheduler(
        battery,
        start,
        end,
        resolution,
        flex_model={
            "soc-at-start": f"{soc_at_start} MWh",
            "soc-min": "0 MWh",
            "soc-max": "1 MWh",
            "power-capacity": f"{consumption_capacity_in_mw} MVA",
            "consumption-capacity": series_to_ts_specs(consumption_capacity, unit="MW"),
            "production-capacity": series_to_ts_specs(production_capacity, unit="MW"),
            "soc-minima": [
                {
                    "start": "2015-01-01T12:00:00+01:00",
                    "duration": "PT6H",
                    "value": "0.8 MWh",
                }
            ],
            "prefer-charging-sooner": False,
        },
        flex_context={
            "consumption-price": series_to_ts_specs(consumption_prices, unit="EUR/MWh"),
            "production-price": series_to_ts_specs(production_prices, unit="EUR/MWh"),
            "site-power-capacity": "2 MW",  # should be big enough to avoid any infeasibilities
            # "site-consumption-capacity": "1 kW",  # we'll need to breach this to reach the target
            "site-consumption-breach-price": "1000 EUR/kW",
            "site-production-breach-price": "1000 EUR/kW",
            "site-peak-consumption": "20 kW",
            "site-peak-production": "20 kW",
            "site-peak-consumption-price": [
                {
                    "start": start.isoformat(),
                    "duration": "PT2H",
                    "value": "260 EUR/MW",
                },
                {
                    "start": (start + timedelta(hours=2)).isoformat(),
                    "duration": "PT22H",
                    "value": "235 EUR/MW",
                },
            ],
            # The following is a constant price, but this checks currency conversion in case a later price field is
            # set to a time series specs (i.e. a list of dicts, where each dict represents a time slot)
            "site-peak-production-price": series_to_ts_specs(
                pd.Series(260, production_prices.index), unit="EUR/MW"
            ),
            "consumption-breach-price": f"{device_power_breach_price} EUR/kW",  # lower breach price (thus prioritizing minimizing soc breaches)
            "production-breach-price": f"{device_power_breach_price} EUR/kW",  # lower breach price (thus prioritizing minimizing soc breaches)
        },
        return_multiple=True,
    )
    results = scheduler.compute()

    schedule = results[0]["data"]
    costs = results[1]["data"]
    costs_unit = results[1]["unit"]
    assert costs_unit == "EUR"

    # Check if constraints were met
    check_constraints(battery, schedule, soc_at_start)

    # Check for constant charging profile until 4 PM (thus breaching the consumption capacity after noon)
    np.testing.assert_allclose(
        schedule[:"2015-01-01T15:45:00+01:00"], consumption_capacity_in_mw
    )

    # Check for standing idle from 4 PM to 6 PM
    np.testing.assert_allclose(
        schedule["2015-01-01T16:00:00+01:00":"2015-01-01T17:45:00+01:00"], 0
    )

    # Check costs are correct
    np.testing.assert_almost_equal(
        costs["any consumption breach device 0"],
        device_power_breach_price * consumption_capacity_in_mw * 1000,
    )  # 100 EUR/kW * 0.025 MW * 1000 kW/MW

    np.testing.assert_almost_equal(
        costs["all consumption breaches device 0"],
        device_power_breach_price * consumption_capacity_in_mw * 1000 * 4,
    )  # 100 EUR/(kW*h) * 0.025 MW * 1000 kW/MW * 4 hours


def test_unresolved_targets_soc_minima(add_battery_assets, db):
    """Test that unresolved soc-minima targets are reported in the scheduling result.

    A battery starts at 0.4 MWh with a very limited charging capacity (0.01 MW).
    With 100% efficiency and 24 hours, it can gain at most 0.01 * 24 = 0.24 MWh,
    reaching a max SoC of ~0.64 MWh.  No roundtrip or storage efficiency is set,
    so the default (100%) applies.
    A soc-minima of 0.9 MWh is set as a soft constraint (via a breach price).
    The scheduler will charge at full capacity but still fail to reach the target,
    so the scheduling result should report an unresolved soc-minima.
    """
    _, battery = get_sensors_from_db(
        db, add_battery_assets, battery_name="Test battery"
    )
    soc_sensor = Sensor(
        name="state-of-charge-minima-test",
        generic_asset=battery.generic_asset,
        unit="MWh",
        event_resolution=timedelta(0),
    )
    db.session.add(soc_sensor)
    db.session.flush()

    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 1))
    end = tz.localize(datetime(2015, 1, 2))
    resolution = timedelta(minutes=15)
    soc_at_start = 0.4
    index = initialize_index(start=start, end=end, resolution=resolution)
    consumption_prices = pd.Series(100, index=index)

    scheduler: Scheduler = StorageScheduler(
        battery,
        start,
        end,
        resolution,
        flex_model={
            "soc-at-start": f"{soc_at_start} MWh",
            "soc-min": "0 MWh",
            "soc-max": "1 MWh",
            "power-capacity": "0.01 MVA",  # very limited: max gain 0.24 MWh over 24 h
            "soc-minima": [
                {
                    "datetime": "2015-01-02T00:00:00+01:00",
                    "value": "0.9 MWh",  # unreachable
                }
            ],
            "state-of-charge": {"sensor": soc_sensor.id},
            "prefer-charging-sooner": False,
        },
        flex_context={
            "consumption-price": series_to_ts_specs(consumption_prices, unit="EUR/MWh"),
            "production-price": series_to_ts_specs(consumption_prices, unit="EUR/MWh"),
            "site-power-capacity": "2 MW",
            "soc-minima-breach-price": "1 EUR/kWh",  # soft constraint
        },
        return_multiple=True,
    )
    results = scheduler.compute()

    # The scheduling_result entry should be present
    scheduling_result_entry = next(
        (r for r in results if r.get("name") == "scheduling_result"), None
    )
    assert scheduling_result_entry is not None

    scheduling_result = scheduling_result_entry["data"]
    assert isinstance(scheduling_result, SchedulingJobResult)

    asset_id = battery.generic_asset.id
    unresolved = scheduling_result.unresolved
    entry = next((e for e in unresolved if e["asset"] == asset_id), None)
    assert (
        entry is not None
    ), "Expected an unresolved soc-minima since the target is unreachable"
    assert "soc-minima" in entry
    # Only a single soc-minima datetime was defined in the flex model, so the
    # violation list holds exactly one entry.
    assert len(entry["soc-minima"]) == 1
    # The scheduled SoC should be below the 0.9 MWh target (violation == 260.0 kWh shortage)
    assert entry["soc-minima"][0]["violation"] == "260.0 kWh"
    # The constraint is at 2015-01-02T00:00:00+01:00 = 2015-01-01T23:00:00+00:00 (UTC)
    assert entry["soc-minima"][0]["datetime"] == "2015-01-01T23:00:00+00:00"

    # No soc-maxima was set, so it should not appear
    assert "soc-maxima" not in entry

    # No soc-maxima constraint defined, so resolved should be empty
    assert scheduling_result.resolved == []


def test_unresolved_targets_soc_targets(add_battery_assets, db):
    """Test that an unreachable soc-target is breached and reported, not made infeasible.

    Same battery as ``test_unresolved_targets_soc_minima``: starting at 0.4 MWh with a
    0.01 MW charging capacity, it can gain at most 0.24 MWh over 24 hours. A soc-target
    of 0.9 MWh is therefore unreachable. Under the default constraint relaxation, the
    scheduler should still produce a schedule and report the shortfall.
    """
    _, battery = get_sensors_from_db(
        db, add_battery_assets, battery_name="Test battery"
    )
    # Constraint reporting reads the scheduled state of charge, which needs a SoC sensor.
    soc_sensor = Sensor(
        name="state-of-charge-targets-test",
        generic_asset=battery.generic_asset,
        unit="MWh",
        event_resolution=timedelta(0),
    )
    db.session.add(soc_sensor)
    db.session.flush()

    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 1))
    end = tz.localize(datetime(2015, 1, 2))
    resolution = timedelta(minutes=15)
    soc_at_start = 0.4
    index = initialize_index(start=start, end=end, resolution=resolution)
    consumption_prices = pd.Series(100, index=index)

    scheduler: Scheduler = StorageScheduler(
        battery,
        start,
        end,
        resolution,
        flex_model={
            "soc-at-start": f"{soc_at_start} MWh",
            "soc-min": "0 MWh",
            "soc-max": "1 MWh",
            "power-capacity": "0.01 MVA",  # very limited: max gain 0.24 MWh over 24 h
            "soc-targets": [
                {
                    "datetime": "2015-01-02T00:00:00+01:00",
                    "value": "0.9 MWh",  # unreachable
                }
            ],
            "state-of-charge": {"sensor": soc_sensor.id},
            "prefer-charging-sooner": False,
        },
        flex_context={
            "consumption-price": series_to_ts_specs(consumption_prices, unit="EUR/MWh"),
            "production-price": series_to_ts_specs(consumption_prices, unit="EUR/MWh"),
            "site-power-capacity": "2 MW",
        },
        return_multiple=True,
    )
    results = scheduler.compute()

    scheduling_result_entry = next(
        (r for r in results if r.get("name") == "scheduling_result"), None
    )
    assert scheduling_result_entry is not None
    scheduling_result = scheduling_result_entry["data"]

    asset_id = battery.generic_asset.id
    entry = next(
        (e for e in scheduling_result.unresolved if e["asset"] == asset_id), None
    )
    assert (
        entry is not None
    ), "an unreachable soc-target should be reported as unresolved"
    assert "soc-targets" in entry
    assert len(entry["soc-targets"]) == 1
    # Charging at 0.01 MW for 24 h reaches 0.64 MWh, so the target is missed by 260 kWh.
    assert entry["soc-targets"][0]["violation"] == "260.0 kWh"
    # The constraint is at 2015-01-02T00:00:00+01:00 = 2015-01-01T23:00:00+00:00 (UTC)
    assert entry["soc-targets"][0]["datetime"] == "2015-01-01T23:00:00+00:00"

    # A target is two-sided, so it never yields a margin to report.
    assert all("soc-targets" not in e for e in scheduling_result.resolved)


def test_unresolved_targets_none_when_met(add_battery_assets, db):
    """Test that no unresolved targets are reported when constraints are fully met.

    A battery starts at 0.4 MWh and has a soc-minima of 0.5 MWh at end of schedule.
    With enough capacity, the scheduler can easily charge to 0.5 MWh, so the
    scheduling result should have no unresolved soc-minima.
    """
    _, battery = get_sensors_from_db(
        db, add_battery_assets, battery_name="Test battery"
    )
    soc_sensor = Sensor(
        name="state-of-charge-none-when-met-test",
        generic_asset=battery.generic_asset,
        unit="MWh",
        event_resolution=timedelta(0),
    )
    db.session.add(soc_sensor)
    db.session.flush()

    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 1))
    end = tz.localize(datetime(2015, 1, 2))
    resolution = timedelta(minutes=15)
    soc_at_start = 0.4
    index = initialize_index(start=start, end=end, resolution=resolution)
    consumption_prices = pd.Series(100, index=index)

    scheduler: Scheduler = StorageScheduler(
        battery,
        start,
        end,
        resolution,
        flex_model={
            "soc-at-start": f"{soc_at_start} MWh",
            "soc-min": "0 MWh",
            "soc-max": "1 MWh",
            "power-capacity": "2 MVA",  # plenty of capacity to reach 0.5 MWh
            "soc-minima": [
                {
                    "datetime": "2015-01-02T00:00:00+01:00",
                    "value": "0.5 MWh",  # easily reachable
                }
            ],
            "state-of-charge": {"sensor": soc_sensor.id},
            "prefer-charging-sooner": False,
        },
        flex_context={
            "consumption-price": series_to_ts_specs(consumption_prices, unit="EUR/MWh"),
            "production-price": series_to_ts_specs(consumption_prices, unit="EUR/MWh"),
            "site-power-capacity": "2 MW",
            "soc-minima-breach-price": "1 EUR/kWh",  # soft constraint
        },
        return_multiple=True,
    )
    results = scheduler.compute()

    scheduling_result_entry = next(
        (r for r in results if r.get("name") == "scheduling_result"), None
    )
    assert scheduling_result_entry is not None
    scheduling_result = scheduling_result_entry["data"]
    asset_id = battery.generic_asset.id
    unresolved = scheduling_result.unresolved
    # The minima target is met, so no unresolved targets expected
    assert unresolved == []

    # The soc-minima was met, so resolved should report it
    entry = next(
        (e for e in scheduling_result.resolved if e["asset"] == asset_id), None
    )
    assert entry is not None
    assert "soc-minima" in entry
    # Only a single soc-minima datetime was defined in the flex model, so the
    # margin list holds exactly one entry.
    assert len(entry["soc-minima"]) == 1
    margin_str = entry["soc-minima"][0]["margin"]
    # Margin should be a non-negative kWh string
    assert margin_str.endswith(" kWh")
    assert float(margin_str.replace(" kWh", "")) >= 0


def test_unresolved_targets_soc_maxima(add_battery_assets, db):
    """Test that unresolved soc-maxima targets are reported in the scheduling result.

    A battery starts at 0.9 MWh with a very limited discharge capacity (0.01 MW).
    With 100% efficiency and 24 hours, it can discharge at most 0.01 * 24 = 0.24 MWh,
    reaching a min SoC of ~0.66 MWh.  No roundtrip or storage efficiency is set,
    so the default (100%) applies.
    A soc-maxima of 0.5 MWh is set as a soft constraint (via a breach price).
    The scheduler will discharge at full capacity but still remain above the target,
    so the scheduling result should report an unresolved soc-maxima.
    """
    _, battery = get_sensors_from_db(
        db, add_battery_assets, battery_name="Test battery"
    )
    soc_sensor = Sensor(
        name="state-of-charge-maxima-test",
        generic_asset=battery.generic_asset,
        unit="MWh",
        event_resolution=timedelta(0),
    )
    db.session.add(soc_sensor)
    db.session.flush()

    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 1))
    end = tz.localize(datetime(2015, 1, 2))
    resolution = timedelta(minutes=15)
    soc_at_start = 0.9
    index = initialize_index(start=start, end=end, resolution=resolution)
    consumption_prices = pd.Series(100, index=index)

    scheduler: Scheduler = StorageScheduler(
        battery,
        start,
        end,
        resolution,
        flex_model={
            "soc-at-start": f"{soc_at_start} MWh",
            "soc-min": "0 MWh",
            "soc-max": "1 MWh",
            "power-capacity": "0.01 MVA",  # very limited: max discharge 0.24 MWh over 24 h
            "soc-maxima": [
                {
                    "datetime": "2015-01-02T00:00:00+01:00",
                    "value": "0.5 MWh",  # unreachably low
                }
            ],
            "state-of-charge": {"sensor": soc_sensor.id},
            "prefer-charging-sooner": False,
        },
        flex_context={
            "consumption-price": series_to_ts_specs(consumption_prices, unit="EUR/MWh"),
            "production-price": series_to_ts_specs(consumption_prices, unit="EUR/MWh"),
            "site-power-capacity": "2 MW",
            "soc-maxima-breach-price": "1 EUR/kWh",  # soft constraint
        },
        return_multiple=True,
    )
    results = scheduler.compute()

    scheduling_result_entry = next(
        (r for r in results if r.get("name") == "scheduling_result"), None
    )
    assert scheduling_result_entry is not None

    asset_id = battery.generic_asset.id
    unresolved = scheduling_result_entry["data"].unresolved
    entry = next((e for e in unresolved if e["asset"] == asset_id), None)
    assert (
        entry is not None
    ), "Expected an unresolved soc-maxima since the target is unreachable"
    assert "soc-maxima" in entry
    # Only a single soc-maxima datetime was defined in the flex model, so the
    # violation list holds exactly one entry.
    assert len(entry["soc-maxima"]) == 1
    # The scheduled SoC should be above the 0.5 MWh target (violation == 160.0 kWh excess)
    assert entry["soc-maxima"][0]["violation"] == "160.0 kWh"
    # The constraint is at 2015-01-02T00:00:00+01:00 = 2015-01-01T23:00:00+00:00 (UTC)
    assert entry["soc-maxima"][0]["datetime"] == "2015-01-01T23:00:00+00:00"

    # No soc-minima was set, so it should not appear
    assert "soc-minima" not in entry

    # No soc-minima constraint defined, so resolved should be empty
    assert scheduling_result_entry["data"].resolved == []


def test_unresolved_targets_no_soc_sensor(add_battery_assets, db):
    """Regression: unresolved/resolved reporting works without a state_of_charge sensor.

    A battery has ``soc-minima`` constraints but no ``state-of-charge`` sensor
    configured in the flex model.  The production code must still produce
    unresolved/resolved entries keyed by the asset ID (not the SoC sensor ID).
    """
    _, battery = get_sensors_from_db(
        db, add_battery_assets, battery_name="Test battery"
    )

    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 1))
    end = tz.localize(datetime(2015, 1, 2))
    resolution = timedelta(minutes=15)
    soc_at_start = 0.4
    index = initialize_index(start=start, end=end, resolution=resolution)
    consumption_prices = pd.Series(100, index=index)

    # No "state-of-charge" key in flex_model — intentionally omitted.
    scheduler: Scheduler = StorageScheduler(
        battery,
        start,
        end,
        resolution,
        flex_model={
            "soc-at-start": f"{soc_at_start} MWh",
            "soc-min": "0 MWh",
            "soc-max": "1 MWh",
            "power-capacity": "0.01 MVA",  # very limited: max gain 0.24 MWh over 24 h
            "soc-minima": [
                {
                    "datetime": "2015-01-02T00:00:00+01:00",
                    "value": "0.9 MWh",  # unreachable given the limited capacity
                }
            ],
            "prefer-charging-sooner": False,
        },
        flex_context={
            "consumption-price": series_to_ts_specs(consumption_prices, unit="EUR/MWh"),
            "production-price": series_to_ts_specs(consumption_prices, unit="EUR/MWh"),
            "site-power-capacity": "2 MW",
            "soc-minima-breach-price": "1 EUR/kWh",  # soft constraint
        },
        return_multiple=True,
    )
    results = scheduler.compute()

    scheduling_result_entry = next(
        (r for r in results if r.get("name") == "scheduling_result"), None
    )
    assert scheduling_result_entry is not None, "scheduling_result entry missing"

    scheduling_result = scheduling_result_entry["data"]
    assert isinstance(scheduling_result, SchedulingJobResult)

    # Result must be keyed by the asset ID, not by a SoC sensor ID.
    asset_id = battery.generic_asset.id

    unresolved = scheduling_result.unresolved
    entry = next((e for e in unresolved if e["asset"] == asset_id), None)
    assert entry is not None, (
        f"Expected an unresolved entry for asset ID {asset_id!r}; "
        f"got: {unresolved!r}"
    )
    assert "soc-minima" in entry
    # Only a single soc-minima datetime was defined in the flex model, so the
    # violation list holds exactly one entry.
    assert len(entry["soc-minima"]) == 1
    assert entry["soc-minima"][0]["violation"] == "260.0 kWh"
    assert entry["soc-minima"][0]["datetime"] == "2015-01-01T23:00:00+00:00"

    # No soc-maxima constraint was set.
    assert "soc-maxima" not in entry

    # No soc-maxima constraint defined, so resolved should be empty.
    assert scheduling_result.resolved == []


def test_unresolved_targets_most_relevant_only_flag_soc_minima_violations(
    add_battery_assets, db
):
    """Test the ``most_relevant_only`` flag of ``_compute_unresolved_targets`` for unresolved soc-minima.

    A battery starts at 0.4 MWh with a very limited charging capacity (0.01 MW),
    so it can gain at most 0.01 * 24 = 0.24 MWh over the 24-hour schedule,
    reaching a max SoC of ~0.64 MWh. Three soc-minima checkpoints of 0.9 MWh
    are set at different times, all of which are unreachable given this
    physical limit, regardless of how the scheduler distributes charging.

    With the default ``most_relevant_only=False``, ``_compute_unresolved_targets``
    reports every violated slot (all three checkpoints, chronologically ordered).
    With ``most_relevant_only=True``, it reports only the first (earliest) violation.
    """
    _, battery = get_sensors_from_db(
        db, add_battery_assets, battery_name="Test battery"
    )
    soc_sensor = Sensor(
        name="state-of-charge-all-flag-minima-test",
        generic_asset=battery.generic_asset,
        unit="MWh",
        event_resolution=timedelta(0),
    )
    db.session.add(soc_sensor)
    db.session.flush()

    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 1))
    end = tz.localize(datetime(2015, 1, 2))
    resolution = timedelta(minutes=15)
    soc_at_start = 0.4
    index = initialize_index(start=start, end=end, resolution=resolution)
    consumption_prices = pd.Series(100, index=index)

    # All three checkpoints require 0.9 MWh, which is unreachable at any point
    # in the schedule given the 0.01 MW charging limit (max reachable ~0.64 MWh).
    violation_datetimes = [
        "2015-01-01T06:00:00+01:00",
        "2015-01-01T12:00:00+01:00",
        "2015-01-02T00:00:00+01:00",
    ]

    scheduler: Scheduler = StorageScheduler(
        battery,
        start,
        end,
        resolution,
        flex_model={
            "soc-at-start": f"{soc_at_start} MWh",
            "soc-min": "0 MWh",
            "soc-max": "1 MWh",
            "power-capacity": "0.01 MVA",
            "soc-minima": [
                {"datetime": dt, "value": "0.9 MWh"} for dt in violation_datetimes
            ],
            "state-of-charge": {"sensor": soc_sensor.id},
            "prefer-charging-sooner": False,
        },
        flex_context={
            "consumption-price": series_to_ts_specs(consumption_prices, unit="EUR/MWh"),
            "production-price": series_to_ts_specs(consumption_prices, unit="EUR/MWh"),
            "site-power-capacity": "2 MW",
            "soc-minima-breach-price": "1 EUR/kWh",  # soft constraint
        },
        return_multiple=True,
    )

    # Intercept the private helper to also capture what it would return with
    # most_relevant_only=True, without affecting the (default
    # most_relevant_only=False) result used by compute().
    captured: dict = {}
    original = StorageScheduler._compute_unresolved_targets

    def spy(
        self,
        flex_model,
        soc_schedule_mwh,
        start,
        end,
        resolution,
        most_relevant_only=False,
    ):
        captured["most_relevant_only"] = original(
            self,
            flex_model,
            soc_schedule_mwh,
            start,
            end,
            resolution,
            most_relevant_only=True,
        )
        return original(
            self,
            flex_model,
            soc_schedule_mwh,
            start,
            end,
            resolution,
            most_relevant_only=most_relevant_only,
        )

    with mock.patch.object(StorageScheduler, "_compute_unresolved_targets", spy):
        results = scheduler.compute()

    scheduling_result_entry = next(
        (r for r in results if r.get("name") == "scheduling_result"), None
    )
    assert scheduling_result_entry is not None
    scheduling_result = scheduling_result_entry["data"]
    asset_id = battery.generic_asset.id

    # --- most_relevant_only=False (the default used by compute()) ---
    entry = next(
        (e for e in scheduling_result.unresolved if e["asset"] == asset_id), None
    )
    assert entry is not None
    assert "soc-minima" in entry
    violations = entry["soc-minima"]
    assert len(violations) == len(violation_datetimes), (
        f"Expected all {len(violation_datetimes)} violated slots to be reported, "
        f"got: {violations!r}"
    )
    expected_utc_datetimes = [
        pd.Timestamp(dt).tz_convert("UTC").isoformat() for dt in violation_datetimes
    ]
    # Entries must be chronologically ordered and match the checkpoint datetimes.
    assert [v["datetime"] for v in violations] == expected_utc_datetimes
    for v in violations:
        assert v["violation"].endswith(" kWh")
        assert float(v["violation"].replace(" kWh", "")) > 0

    # --- most_relevant_only=True ---
    unresolved_most_relevant_only, _resolved_most_relevant_only = captured[
        "most_relevant_only"
    ]
    entry_most_relevant_only = next(
        (e for e in unresolved_most_relevant_only if e["asset"] == asset_id), None
    )
    assert entry_most_relevant_only is not None
    # Only the first (earliest) violation should be reported.
    assert len(entry_most_relevant_only["soc-minima"]) == 1
    assert entry_most_relevant_only["soc-minima"][0] == violations[0]


def test_unresolved_targets_most_relevant_only_flag_soc_minima_resolved_margins(
    add_battery_assets, db
):
    """Test the ``most_relevant_only`` flag of ``_compute_unresolved_targets`` for resolved (met) soc-minima.

    A battery starts at 0.4 MWh with plenty of charging capacity, a positive
    consumption price, and a negative production price (so that neither charging
    nor discharging is ever done without reason). Two soc-minima checkpoints are
    set: an earlier, tighter one (0.5 MWh) and a later, much slacker one (0.1 MWh).
    Both are met, but with different margins: the battery charges up to 0.5 MWh as
    soon as possible (``prefer-charging-sooner`` defaults to True) to satisfy the
    tighter, earlier checkpoint, and then has no incentive to move further, so it
    stays there — leaving zero margin at the tighter checkpoint and a much larger
    margin at the slacker, later checkpoint.

    With the default ``most_relevant_only=False``, both met slots are reported
    (chronologically ordered). With ``most_relevant_only=True``, only the slot
    with the tightest (smallest) margin is reported.
    """
    _, battery = get_sensors_from_db(
        db, add_battery_assets, battery_name="Test battery"
    )
    soc_sensor = Sensor(
        name="state-of-charge-all-flag-margins-test",
        generic_asset=battery.generic_asset,
        unit="MWh",
        event_resolution=timedelta(0),
    )
    db.session.add(soc_sensor)
    db.session.flush()

    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 1))
    end = tz.localize(datetime(2015, 1, 2))
    resolution = timedelta(minutes=15)
    soc_at_start = 0.4
    index = initialize_index(start=start, end=end, resolution=resolution)
    consumption_prices = pd.Series(100, index=index)
    # A (small) negative production price means discharging (selling energy)
    # incurs a cost rather than earning revenue, so the battery has no incentive
    # to move away from a checkpoint once it has been satisfied.
    production_prices = pd.Series(-1, index=index)

    tight_datetime = "2015-01-01T06:00:00+01:00"
    slack_datetime = "2015-01-02T00:00:00+01:00"

    scheduler: Scheduler = StorageScheduler(
        battery,
        start,
        end,
        resolution,
        flex_model={
            "soc-at-start": f"{soc_at_start} MWh",
            "soc-min": "0 MWh",
            "soc-max": "1 MWh",
            "power-capacity": "2 MVA",
            "soc-minima": [
                {"datetime": tight_datetime, "value": "0.5 MWh"},
                {"datetime": slack_datetime, "value": "0.1 MWh"},
            ],
            "state-of-charge": {"sensor": soc_sensor.id},
        },
        flex_context={
            "consumption-price": series_to_ts_specs(consumption_prices, unit="EUR/MWh"),
            "production-price": series_to_ts_specs(production_prices, unit="EUR/MWh"),
            "site-power-capacity": "2 MW",
            "soc-minima-breach-price": "1 EUR/kWh",  # soft constraint
        },
        return_multiple=True,
    )

    # Intercept the private helper to also capture what it would return with
    # most_relevant_only=True, without affecting the (default
    # most_relevant_only=False) result used by compute().
    captured: dict = {}
    original = StorageScheduler._compute_unresolved_targets

    def spy(
        self,
        flex_model,
        soc_schedule_mwh,
        start,
        end,
        resolution,
        most_relevant_only=False,
    ):
        captured["most_relevant_only"] = original(
            self,
            flex_model,
            soc_schedule_mwh,
            start,
            end,
            resolution,
            most_relevant_only=True,
        )
        return original(
            self,
            flex_model,
            soc_schedule_mwh,
            start,
            end,
            resolution,
            most_relevant_only=most_relevant_only,
        )

    with mock.patch.object(StorageScheduler, "_compute_unresolved_targets", spy):
        results = scheduler.compute()

    scheduling_result_entry = next(
        (r for r in results if r.get("name") == "scheduling_result"), None
    )
    assert scheduling_result_entry is not None
    scheduling_result = scheduling_result_entry["data"]
    asset_id = battery.generic_asset.id

    # No violations expected: both checkpoints are met.
    assert scheduling_result.unresolved == []

    # --- most_relevant_only=False (the default used by compute()) ---
    entry = next(
        (e for e in scheduling_result.resolved if e["asset"] == asset_id), None
    )
    assert entry is not None
    assert "soc-minima" in entry
    margins = entry["soc-minima"]
    assert (
        len(margins) == 2
    ), f"Expected both met slots to be reported, got: {margins!r}"
    expected_utc_datetimes = [
        pd.Timestamp(dt).tz_convert("UTC").isoformat()
        for dt in (tight_datetime, slack_datetime)
    ]
    assert [m["datetime"] for m in margins] == expected_utc_datetimes
    margin_values = [float(m["margin"].replace(" kWh", "")) for m in margins]
    assert all(v >= 0 for v in margin_values)
    # The tighter (earlier, higher-value) checkpoint should have the smaller margin.
    tight_margin, slack_margin = margin_values
    assert tight_margin < slack_margin

    # --- most_relevant_only=True ---
    _unresolved_most_relevant_only, resolved_most_relevant_only = captured[
        "most_relevant_only"
    ]
    entry_most_relevant_only = next(
        (e for e in resolved_most_relevant_only if e["asset"] == asset_id), None
    )
    assert entry_most_relevant_only is not None
    # Only the tightest (smallest) margin slot should be reported.
    assert len(entry_most_relevant_only["soc-minima"]) == 1
    expected_tightest = min(
        margins, key=lambda m: float(m["margin"].replace(" kWh", ""))
    )
    assert entry_most_relevant_only["soc-minima"][0] == expected_tightest


def test_off_tick_soc_target_is_projected_to_scheduling_ticks(add_battery_assets, db):
    """Off-tick targets become a next-tick target and a reachable previous-tick bound."""
    _, battery = get_sensors_from_db(
        db, add_battery_assets, battery_name="Test battery"
    )
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 1, 16, 45))
    end = tz.localize(datetime(2015, 1, 1, 17, 15))
    resolution = timedelta(minutes=15)

    scheduler = StorageScheduler(
        battery,
        start,
        end,
        resolution,
        flex_model={
            "soc-at-start": "0 MWh",
            "soc-min": "0 MWh",
            "soc-max": "1 MWh",
            "power-capacity": "0.04 MW",
            "consumption-capacity": "0.04 MW",
            "production-capacity": "0 MW",
            "roundtrip-efficiency": 1,
            "storage-efficiency": 1,
            "soc-targets": [
                {
                    "datetime": "2015-01-01T17:12:00+01:00",
                    "value": "1 MWh",
                }
            ],
        },
        flex_context={
            "consumption-price": "0 EUR/MWh",
            "production-price": "0 EUR/MWh",
            "site-power-capacity": "1 MW",
            # keep SoC constraints hard, so we can assert the projected bounds directly
            "relax-constraints": False,
            "relax-soc-constraints": False,
        },
    )

    _, _, _, _, _, device_constraints, _, _ = scheduler._prepare(skip_validation=True)
    storage_constraints = device_constraints[0].tz_convert(tz)

    assert pd.isna(
        storage_constraints.loc[start, "equals"]
    ), "off-tick targets should not become exact constraints on the previous tick"
    assert storage_constraints.loc[start, "min"] == pytest.approx(
        0.992 * 4
    ), "previous tick should allow charging the missing 0.008 MWh before the target time"
    assert storage_constraints.loc[start + resolution, "equals"] == pytest.approx(
        4
    ), "next tick should carry the projected exact target"


def test_off_tick_soc_target_is_projected_for_instantaneous_sensor(
    add_battery_assets, db
):
    """Off-tick projection also applies when the scheduled sensor is instantaneous."""
    _, battery = get_sensors_from_db(
        db, add_battery_assets, battery_name="Test battery"
    )
    instantaneous_power_sensor = Sensor(
        name="instantaneous-power",
        generic_asset=battery.generic_asset,
        event_resolution=timedelta(0),
        unit="MW",
    )
    db.session.add(instantaneous_power_sensor)
    db.session.flush()
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 1, 16, 45))
    end = tz.localize(datetime(2015, 1, 1, 17, 15))
    resolution = timedelta(minutes=15)

    scheduler = StorageScheduler(
        instantaneous_power_sensor,
        start,
        end,
        resolution,
        flex_model={
            "soc-at-start": "0 MWh",
            "soc-min": "0 MWh",
            "soc-max": "1 MWh",
            "power-capacity": "0.04 MW",
            "consumption-capacity": "0.04 MW",
            "production-capacity": "0 MW",
            "roundtrip-efficiency": 1,
            "storage-efficiency": 1,
            "soc-targets": [
                {
                    "datetime": "2015-01-01T17:12:00+01:00",
                    "value": "1 MWh",
                }
            ],
        },
        flex_context={
            "consumption-price": "0 EUR/MWh",
            "production-price": "0 EUR/MWh",
            "site-power-capacity": "1 MW",
            # keep SoC constraints hard, so we can assert the projected bounds directly
            "relax-constraints": False,
            "relax-soc-constraints": False,
        },
    )

    _, _, _, _, _, device_constraints, _, _ = scheduler._prepare(skip_validation=True)
    storage_constraints = device_constraints[0].tz_convert(tz)

    assert storage_constraints.loc[start, "min"] == pytest.approx(
        0.992 * 4
    ), "instantaneous sensors should still project the previous-tick minimum"
    assert storage_constraints.loc[start + resolution, "equals"] == pytest.approx(
        4
    ), "instantaneous sensors should still project the exact target to the next tick"


@pytest.mark.parametrize(
    "soc_minima, soc_maxima, expected_previous_value, expected_next_value",
    [
        (
            [
                {
                    "datetime": "2015-01-01T17:12:00+01:00",
                    "start": "2015-01-01T17:12:00+01:00",
                    "end": "2015-01-01T17:12:00+01:00",
                    "value": 1,
                }
            ],
            None,
            0.992,
            1,
        ),
        (
            None,
            [
                {
                    "datetime": "2015-01-01T17:12:00+01:00",
                    "start": "2015-01-01T17:12:00+01:00",
                    "end": "2015-01-01T17:12:00+01:00",
                    "value": 0.5,
                }
            ],
            0.5,
            0.502,
        ),
    ],
)
def test_off_tick_soc_bounds_are_projected_to_scheduling_ticks(
    soc_minima,
    soc_maxima,
    expected_previous_value,
    expected_next_value,
):
    """Off-tick minima and maxima are projected as reachable bounds on surrounding ticks."""
    tz = pytz.timezone("Europe/Amsterdam")
    resolution = timedelta(minutes=15)
    previous_tick = pd.Timestamp(tz.localize(datetime(2015, 1, 1, 17)))
    next_tick = previous_tick + resolution
    capacity = pd.Series(
        0.04, index=pd.date_range(previous_tick, next_tick, freq=resolution)
    )

    _, projected_maxima, projected_minima = project_off_tick_soc_constraints(
        soc_targets=None,
        soc_maxima=soc_maxima,
        soc_minima=soc_minima,
        consumption_capacity=capacity,
        production_capacity=pd.Series(0, index=capacity.index),
        resolution=resolution,
        soc_min=0,
        soc_max=1,
    )

    projected_events = projected_minima or projected_maxima

    assert _soc_event_value_at(projected_events, previous_tick) == pytest.approx(
        expected_previous_value
    ), "previous tick should use the capacity-adjusted projected SoC bound"
    assert _soc_event_value_at(projected_events, next_tick) == pytest.approx(
        expected_next_value
    ), "next tick should use the projected SoC bound implied by reachability"


def test_off_tick_soc_projection_accepts_missing_global_bounds():
    """Missing global SoC bounds leave projected off-tick bounds unclamped."""
    tz = pytz.timezone("Europe/Amsterdam")
    resolution = timedelta(minutes=15)
    previous_tick = pd.Timestamp(tz.localize(datetime(2015, 1, 1, 17)))
    next_tick = previous_tick + resolution
    capacity = pd.Series(
        0.04, index=pd.date_range(previous_tick, next_tick, freq=resolution)
    )

    _, projected_maxima, projected_minima = project_off_tick_soc_constraints(
        soc_targets=[
            {
                "datetime": "2015-01-01T17:12:00+01:00",
                "start": "2015-01-01T17:12:00+01:00",
                "end": "2015-01-01T17:12:00+01:00",
                "value": 0.5,
            }
        ],
        soc_maxima=None,
        soc_minima=None,
        consumption_capacity=capacity,
        production_capacity=capacity,
        resolution=resolution,
        soc_min=None,
        soc_max=None,
    )

    assert _soc_event_value_at(projected_minima, previous_tick) == pytest.approx(
        0.492
    ), "missing global soc-min should not clamp the projected previous-tick minimum"
    assert _soc_event_value_at(projected_maxima, previous_tick) == pytest.approx(
        0.508
    ), "missing global soc-max should not clamp the projected previous-tick maximum"


def _soc_event_value_at(events, dt):
    matches = [
        event
        for event in events
        if pd.Timestamp(event["start"]) == dt and pd.Timestamp(event["end"]) == dt
    ]
    assert len(matches) == 1, "projection should create exactly one event per tick"
    return matches[0]["value"]


def test_off_tick_soc_bounds_are_merged_on_the_same_scheduling_tick():
    """Projected bounds sharing a tick keep the stricter minimum or maximum."""
    tz = pytz.timezone("Europe/Amsterdam")
    resolution = timedelta(minutes=15)
    previous_tick = pd.Timestamp(tz.localize(datetime(2015, 1, 1, 17)))
    next_tick = previous_tick + resolution
    capacity = pd.Series(
        0, index=pd.date_range(previous_tick, next_tick, freq=resolution)
    )

    _, projected_maxima, projected_minima = project_off_tick_soc_constraints(
        soc_targets=None,
        soc_maxima=[
            {
                "datetime": tz.localize(datetime(2015, 1, 1, 17, 4)),
                "start": tz.localize(datetime(2015, 1, 1, 17, 4)),
                "end": tz.localize(datetime(2015, 1, 1, 17, 4)),
                "value": 0.8,
            },
            {
                "datetime": tz.localize(datetime(2015, 1, 1, 17, 8)),
                "start": tz.localize(datetime(2015, 1, 1, 17, 8)),
                "end": tz.localize(datetime(2015, 1, 1, 17, 8)),
                "value": 0.6,
            },
        ],
        soc_minima=[
            {
                "datetime": tz.localize(datetime(2015, 1, 1, 17, 4)),
                "start": tz.localize(datetime(2015, 1, 1, 17, 4)),
                "end": tz.localize(datetime(2015, 1, 1, 17, 4)),
                "value": 0.4,
            },
            {
                "datetime": tz.localize(datetime(2015, 1, 1, 17, 8)),
                "start": tz.localize(datetime(2015, 1, 1, 17, 8)),
                "end": tz.localize(datetime(2015, 1, 1, 17, 8)),
                "value": 0.7,
            },
        ],
        consumption_capacity=capacity,
        production_capacity=capacity,
        resolution=resolution,
        soc_min=0,
        soc_max=1,
    )

    assert _soc_event_value_at(projected_minima, previous_tick) == pytest.approx(
        0.7
    ), "merged minima should keep the stricter lower bound on the previous tick"
    assert _soc_event_value_at(projected_minima, next_tick) == pytest.approx(
        0.7
    ), "merged minima should keep the stricter lower bound on the next tick"
    assert _soc_event_value_at(projected_maxima, previous_tick) == pytest.approx(
        0.6
    ), "merged maxima should keep the stricter upper bound on the previous tick"
    assert _soc_event_value_at(projected_maxima, next_tick) == pytest.approx(
        0.6
    ), "merged maxima should keep the stricter upper bound on the next tick"


@pytest.mark.parametrize("explicit_relax_setting", [None, False])
def test_off_tick_soc_constraints_enable_relax_soc_constraints(
    add_battery_assets, db, explicit_relax_setting
):
    """Off-tick SoC constraints enable relaxation because projection can add bounds.

    An explicit ``relax-soc-constraints: False`` is respected, though.
    """
    _, battery = get_sensors_from_db(
        db, add_battery_assets, battery_name="Test battery"
    )
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 1, 16, 45))
    end = tz.localize(datetime(2015, 1, 1, 17, 15))
    resolution = timedelta(minutes=15)

    scheduler = StorageScheduler(
        battery,
        start,
        end,
        resolution,
        flex_model={
            "soc-at-start": "0 MWh",
            "soc-min": "0 MWh",
            "soc-max": "1 MWh",
            "power-capacity": "0.04 MW",
            "soc-targets": [
                {
                    "datetime": "2015-01-01T17:12:00+01:00",
                    "value": "1 MWh",
                }
            ],
        },
        flex_context={
            "consumption-price": "0 EUR/MWh",
            "production-price": "0 EUR/MWh",
            **(
                {}
                if explicit_relax_setting is None
                else {"relax-soc-constraints": explicit_relax_setting}
            ),
        },
    )

    scheduler.deserialize_config()

    if explicit_relax_setting is False:
        assert (
            scheduler.flex_context["relax_soc_constraints"] is False
        ), "an explicit relax-soc-constraints: False should be respected"
    else:
        assert (
            scheduler.flex_context["relax_soc_constraints"] is True
        ), "off-tick SoC constraints should automatically enable SoC relaxation"
        assert (
            scheduler.flex_context["soc_minima_breach_price"] is not None
        ), "auto-enabled SoC relaxation should include a minima breach price"
        assert (
            scheduler.flex_context["soc_maxima_breach_price"] is not None
        ), "auto-enabled SoC relaxation should include a maxima breach price"


def test_off_tick_soc_projection_accounts_for_efficiencies():
    """Reachable energy converts grid power to stock change using the (dis)charging efficiencies."""
    tz = pytz.timezone("Europe/Amsterdam")
    resolution = timedelta(minutes=15)
    previous_tick = pd.Timestamp(tz.localize(datetime(2015, 1, 1, 17)))
    next_tick = previous_tick + resolution
    capacity = pd.Series(
        0.04, index=pd.date_range(previous_tick, next_tick, freq=resolution)
    )

    _, _, projected_minima = project_off_tick_soc_constraints(
        soc_targets=None,
        soc_maxima=None,
        soc_minima=[
            {
                "datetime": tz.localize(datetime(2015, 1, 1, 17, 12)),
                "start": tz.localize(datetime(2015, 1, 1, 17, 12)),
                "end": tz.localize(datetime(2015, 1, 1, 17, 12)),
                "value": 1,
            }
        ],
        consumption_capacity=capacity,
        production_capacity=capacity,
        resolution=resolution,
        soc_min=0,
        soc_max=None,
        charging_efficiency=4,  # e.g. a heat pump's COP
        discharging_efficiency=0.8,
    )

    # Charging between 17:00 and 17:12 moves the stock by 0.04 MW * 4 * 0.2 h.
    assert _soc_event_value_at(projected_minima, previous_tick) == pytest.approx(
        1 - 0.04 * 4 * 0.2
    ), "the previous-tick minimum should account for the charging efficiency"
    # Discharging between 17:12 and 17:15 moves the stock by 0.04 MW / 0.8 * 0.05 h.
    assert _soc_event_value_at(projected_minima, next_tick) == pytest.approx(
        1 - 0.04 / 0.8 * 0.05
    ), "the next-tick minimum should account for the discharging efficiency"


def test_off_tick_soc_target_extends_schedule_end_to_next_tick(add_battery_assets, db):
    """A target beyond the schedule end extends it to a scheduling tick covering the projection."""
    _, battery = get_sensors_from_db(
        db, add_battery_assets, battery_name="Test battery"
    )
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 1, 16, 45))
    end = tz.localize(datetime(2015, 1, 1, 17, 0))  # before the off-tick target
    resolution = timedelta(minutes=15)

    scheduler = StorageScheduler(
        battery,
        start,
        end,
        resolution,
        flex_model={
            "soc-at-start": "0 MWh",
            "soc-min": "0 MWh",
            "soc-max": "1 MWh",
            "power-capacity": "0.04 MW",
            "consumption-capacity": "0.04 MW",
            "production-capacity": "0 MW",
            "roundtrip-efficiency": 1,
            "storage-efficiency": 1,
            "soc-targets": [
                {
                    "datetime": "2015-01-01T17:12:00+01:00",
                    "value": "1 MWh",
                }
            ],
        },
        flex_context={
            "consumption-price": "0 EUR/MWh",
            "production-price": "0 EUR/MWh",
            "site-power-capacity": "1 MW",
            # Keep SoC constraints hard, so we can assert the projected target directly.
            # An explicit "relax-soc-constraints" is needed (rather than only "relax-constraints"),
            # because off-tick projection otherwise enables SoC relaxation automatically.
            "relax-soc-constraints": False,
        },
    )

    _, _, schedule_end, _, _, device_constraints, _, _ = scheduler._prepare(
        skip_validation=True
    )

    assert schedule_end == tz.localize(
        datetime(2015, 1, 1, 17, 15)
    ), "the schedule end should be ceiled to the tick carrying the projected target"
    storage_constraints = device_constraints[0].tz_convert(tz)
    assert storage_constraints.loc[start + resolution, "equals"] == pytest.approx(
        4
    ), "the projected target should fall within the (extended) schedule"


def test_off_tick_soc_minima_are_projected_into_soft_commitments(
    add_battery_assets, db
):
    """With a breach price, projected off-tick minima feed the soft commitments, not hard bounds."""
    _, battery = get_sensors_from_db(
        db, add_battery_assets, battery_name="Test battery"
    )
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 1, 16, 45))
    end = tz.localize(datetime(2015, 1, 1, 17, 15))
    resolution = timedelta(minutes=15)

    scheduler = StorageScheduler(
        battery,
        start,
        end,
        resolution,
        flex_model={
            "soc-at-start": "0 MWh",
            "soc-min": "0 MWh",
            "soc-max": "1 MWh",
            "power-capacity": "0.04 MW",
            "consumption-capacity": "0.04 MW",
            "production-capacity": "0.04 MW",
            "roundtrip-efficiency": 1,
            "storage-efficiency": 1,
            "soc-minima": [
                {
                    "datetime": "2015-01-01T17:12:00+01:00",
                    "value": "1 MWh",
                }
            ],
        },
        flex_context={
            "consumption-price": "0 EUR/MWh",
            "production-price": "0 EUR/MWh",
            "site-power-capacity": "1 MW",
            "soc-minima-breach-price": "1000 EUR/MWh",
        },
    )

    _, _, _, _, _, device_constraints, _, commitments = scheduler._prepare(
        skip_validation=True
    )

    storage_constraints = device_constraints[0].tz_convert(tz)
    assert (
        storage_constraints["min"] == 0
    ).all(), (
        "with a breach price, only the global soc-min should remain a hard constraint"
    )

    soc_minima_commitments = [
        c for c in commitments if getattr(c, "name", "") == "any soc minima"
    ]
    assert len(soc_minima_commitments) == 1
    quantity = soc_minima_commitments[0].quantity.tz_convert(tz)
    # The projected previous-tick minimum (1 MWh - 0.04 MW * 0.2 h = 0.992 MWh)
    # constrains the stock at the end of the slot starting at 16:45.
    assert quantity.loc[start] == pytest.approx(
        0.992 * 4
    ), "the soft commitment should use the projected previous-tick minimum"
    # The projected next-tick minimum (1 MWh - 0.04 MW * 0.05 h = 0.998 MWh)
    # constrains the stock at the end of the slot starting at 17:00.
    assert quantity.loc[start + resolution] == pytest.approx(
        0.998 * 4
    ), "the soft commitment should use the projected next-tick minimum"


def test_off_tick_soc_relaxation_is_scoped_to_the_off_tick_device(
    add_battery_assets, db
):
    """In a multi-device flex-model, auto-relaxation softens only the off-tick device.

    Device 0 uses an off-tick soc-minima (triggering automatic relaxation and
    projection), while device 1 uses an on-tick soc-minima. With relaxation
    otherwise disabled, device 0's minima should become soft commitments and
    device 1's minima should remain hard constraints.
    """
    template = add_battery_assets["Test battery"]
    asset = GenericAsset(
        name="Test multi-device battery site",
        generic_asset_type=template.generic_asset_type,
        owner=template.owner,
    )
    sensor_0 = Sensor(
        name="multi-device power 0",
        generic_asset=asset,
        event_resolution=timedelta(minutes=15),
        unit="MW",
    )
    sensor_1 = Sensor(
        name="multi-device power 1",
        generic_asset=asset,
        event_resolution=timedelta(minutes=15),
        unit="MW",
    )
    db.session.add_all([asset, sensor_0, sensor_1])
    db.session.flush()
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 1, 16, 45))
    end = tz.localize(datetime(2015, 1, 1, 17, 15))
    resolution = timedelta(minutes=15)

    common_flex_model = {
        "soc-at-start": "0 MWh",
        "soc-min": "0 MWh",
        "soc-max": "1 MWh",
        "power-capacity": "0.04 MW",
        "consumption-capacity": "0.04 MW",
        "production-capacity": "0.04 MW",
        "roundtrip-efficiency": 1,
        "storage-efficiency": 1,
    }
    scheduler = StorageScheduler(
        asset,
        start,
        end,
        resolution,
        flex_model=[
            {
                "sensor": sensor_0.id,
                **common_flex_model,
                "soc-minima": [
                    {
                        "datetime": "2015-01-01T17:12:00+01:00",
                        "value": "1 MWh",
                    }
                ],
            },
            {
                "sensor": sensor_1.id,
                **common_flex_model,
                "soc-minima": [
                    {
                        "datetime": "2015-01-01T17:00:00+01:00",
                        "value": "1 MWh",
                    }
                ],
            },
        ],
        flex_context={
            "consumption-price": "0 EUR/MWh",
            "production-price": "0 EUR/MWh",
            "site-power-capacity": "1 MW",
            # relaxation is otherwise off, so any softening is due to off-tick projection
            "relax-constraints": False,
        },
    )

    _, _, _, _, _, device_constraints, _, commitments = scheduler._prepare(
        skip_validation=True
    )

    assert (
        scheduler.flex_context["relax_soc_constraints"] is True
    ), "off-tick SoC constraints should automatically enable SoC relaxation"

    soc_minima_commitments = [
        c for c in commitments if getattr(c, "name", "") == "any soc minima"
    ]
    assert (
        len(soc_minima_commitments) == 1
        and (soc_minima_commitments[0].device == 0).all()
    ), "only the off-tick device should have its soc-minima softened into commitments"
    quantity = soc_minima_commitments[0].quantity.tz_convert(tz)
    assert quantity.loc[start] == pytest.approx(
        0.992 * 4
    ), "the soft commitment should use the projected previous-tick minimum"
    assert quantity.loc[start + resolution] == pytest.approx(
        0.998 * 4
    ), "the soft commitment should use the projected next-tick minimum"

    constraints_0 = device_constraints[0].tz_convert(tz)
    assert (
        constraints_0["min"] == 0
    ).all(), "the off-tick device should keep only the global soc-min as a hard bound"

    constraints_1 = device_constraints[1].tz_convert(tz)
    assert constraints_1.loc[start, "min"] == pytest.approx(
        4
    ), "the on-tick device's soc-minima should remain a hard constraint"


def test_project_off_tick_soc_at_start_bounds_the_next_tick():
    """An off-tick starting SoC bounds the next tick by reachable (dis)charge energy."""
    tz = pytz.timezone("Europe/Amsterdam")
    resolution = timedelta(minutes=15)
    start = pd.Timestamp(tz.localize(datetime(2015, 1, 1, 16, 45)))
    next_tick = start + resolution
    capacity = pd.Series(0.04, index=pd.date_range(start, next_tick, freq=resolution))

    soc_maxima, soc_minima = project_off_tick_soc_at_start(
        soc_at_start_time=tz.localize(datetime(2015, 1, 1, 16, 47)),
        soc_at_start=0.5,
        soc_maxima=None,
        soc_minima=None,
        schedule_start=start,
        consumption_capacity=capacity,
        production_capacity=capacity,
        resolution=resolution,
        soc_min=0,
        soc_max=1,
        charging_efficiency=0.9,
        discharging_efficiency=0.8,
    )

    # 13 minutes remain between the known SoC (16:47) and the next tick (17:00).
    assert _soc_event_value_at(soc_maxima, next_tick) == pytest.approx(
        0.5 + 0.04 * 0.9 * (13 / 60)
    ), "the next tick's upper bound should reflect the chargeable energy since 16:47"
    assert _soc_event_value_at(soc_minima, next_tick) == pytest.approx(
        0.5 - 0.04 / 0.8 * (13 / 60)
    ), "the next tick's lower bound should reflect the dischargeable energy since 16:47"

    # A known SoC time on a scheduling tick (or outside the first interval) is a no-op.
    assert project_off_tick_soc_at_start(
        soc_at_start_time=start.to_pydatetime(),
        soc_at_start=0.5,
        soc_maxima=None,
        soc_minima=None,
        schedule_start=start,
        consumption_capacity=capacity,
        production_capacity=capacity,
        resolution=resolution,
        soc_min=0,
        soc_max=1,
    ) == (None, None)


def test_off_tick_state_of_charge_bounds_first_scheduling_interval(
    add_battery_assets, db
):
    """A state-of-charge measurement at an off-tick time caps the SoC at the next tick."""
    _, battery = get_sensors_from_db(
        db, add_battery_assets, battery_name="Test battery"
    )
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 1, 16, 45))
    end = tz.localize(datetime(2015, 1, 1, 17, 15))
    resolution = timedelta(minutes=15)

    scheduler = StorageScheduler(
        battery,
        start,
        end,
        resolution,
        flex_model={
            "soc-min": "0 MWh",
            "soc-max": "1 MWh",
            "power-capacity": "0.04 MW",
            "consumption-capacity": "0.04 MW",
            "production-capacity": "0.04 MW",
            "roundtrip-efficiency": 1,
            "storage-efficiency": 1,
            # the starting SoC is known at 16:47, not at the schedule start
            "state-of-charge": [
                {
                    "start": "2015-01-01T16:47:00+01:00",
                    "end": "2015-01-01T16:47:00+01:00",
                    "value": "0 MWh",
                }
            ],
        },
        flex_context={
            "consumption-price": "0 EUR/MWh",
            "production-price": "0 EUR/MWh",
            "site-power-capacity": "1 MW",
            # keep SoC constraints hard, so we can assert the projected bounds directly
            "relax-constraints": False,
            "relax-soc-constraints": False,
        },
    )

    _, _, _, _, soc_at_start, device_constraints, _, _ = scheduler._prepare(
        skip_validation=True
    )

    assert soc_at_start[0] == pytest.approx(0), "the starting SoC should be resolved"
    storage_constraints = device_constraints[0].tz_convert(tz)
    # Charging can only start at 16:47, so by 17:00 at most 13 minutes of charging fit.
    assert storage_constraints.loc[start, "max"] == pytest.approx(
        0.04 * (13 / 60) * 4
    ), "the first interval should be capped by the chargeable energy since 16:47"
    assert storage_constraints.loc[start, "min"] == pytest.approx(
        0
    ), "the lower bound should be clamped to soc-min"


def test_deserialize_storage_soc_at_start_from_state_of_charge_sensor(
    add_charging_station_assets, setup_markets, setup_sources, db
):
    start = pd.Timestamp("2015-01-01T00:00:00+01:00")
    end = start + timedelta(hours=12)
    charging_station = add_charging_station_assets["Test charging station"]
    power_sensor = next(s for s in charging_station.sensors if s.name == "power")
    soc_sensor = add_charging_station_assets["uni-soc"]

    db.session.add(
        TimedBelief(
            sensor=soc_sensor,
            source=setup_sources["Seita"],
            event_start=start - timedelta(minutes=45),
            belief_horizon=timedelta(0),
            event_value=2.75,
        )
    )
    db.session.flush()

    scheduler = StorageScheduler(
        power_sensor,
        start,
        end,
        power_sensor.event_resolution,
        flex_model={
            "state-of-charge": {"sensor": soc_sensor.id},
            "soc-min": "0 MWh",
            "soc-max": "5 MWh",
            "power-capacity": "2 MW",
        },
        flex_context={"consumption-price": {"sensor": setup_markets["epex_da"].id}},
    )

    scheduler.deserialize_config()

    assert scheduler.flex_model["soc_at_start"] == 2.75
    assert scheduler.flex_model["soc_unit"] == "MWh"


def test_deserialize_storage_soc_at_start_from_filtered_state_of_charge_sensor(
    add_charging_station_assets, setup_markets, setup_sources, db
):
    start = pd.Timestamp("2015-01-01T00:00:00+01:00")
    end = start + timedelta(hours=12)
    charging_station = add_charging_station_assets["Test charging station"]
    power_sensor = next(s for s in charging_station.sensors if s.name == "power")
    soc_sensor = add_charging_station_assets["uni-soc"]

    db.session.add(
        TimedBelief(
            sensor=soc_sensor,
            source=setup_sources["Seita"],
            event_start=start - timedelta(minutes=30),
            belief_horizon=timedelta(0),
            event_value=2.75,
        )
    )
    db.session.add(
        TimedBelief(
            sensor=soc_sensor,
            source=setup_sources["ENTSO-E"],
            event_start=start - timedelta(minutes=30),
            belief_horizon=timedelta(minutes=-15),
            event_value=9.75,
        )
    )
    db.session.flush()

    scheduler = StorageScheduler(
        power_sensor,
        start,
        end,
        power_sensor.event_resolution,
        flex_model={
            "state-of-charge": {
                "sensor": soc_sensor.id,
                "sources": [setup_sources["Seita"].id],
            },
            "soc-min": "0 MWh",
            "soc-max": "5 MWh",
            "power-capacity": "2 MW",
        },
        flex_context={"consumption-price": {"sensor": setup_markets["epex_da"].id}},
    )

    scheduler.deserialize_config()

    assert scheduler.flex_model["soc_at_start"] == 2.75


def test_deserialize_storage_efficiency_from_filtered_sensor(
    add_battery_assets, setup_sources, db
):
    battery = add_battery_assets["Test battery"]
    power_sensor = next(s for s in battery.sensors if s.name == "power")
    efficiency_sensor = Sensor(
        name="storage-efficiency",
        generic_asset=battery,
        event_resolution=timedelta(hours=1),
        unit="%",
    )
    db.session.add(efficiency_sensor)
    db.session.add(
        TimedBelief(
            sensor=efficiency_sensor,
            source=setup_sources["Seita"],
            event_start="2015-01-01T00:00:00+01:00",
            belief_horizon=timedelta(0),
            event_value=90,
        )
    )
    db.session.add(
        TimedBelief(
            sensor=efficiency_sensor,
            source=setup_sources["ENTSO-E"],
            event_start="2015-01-01T00:00:00+01:00",
            belief_horizon=timedelta(minutes=-15),
            event_value=80,
        )
    )
    db.session.flush()

    scheduler = StorageScheduler(
        power_sensor,
        pd.Timestamp("2015-01-01T00:00:00+01:00"),
        pd.Timestamp("2015-01-01T02:00:00+01:00"),
        power_sensor.event_resolution,
        flex_model={
            "soc-at-start": "2.5 MWh",
            "soc-min": "0 MWh",
            "soc-max": "5 MWh",
            "power-capacity": "2 MW",
            "storage-efficiency": {
                "sensor": efficiency_sensor.id,
                "sources": [setup_sources["Seita"].id],
            },
        },
        flex_context={"consumption-price": "1 EUR/MWh"},
    )

    _, _, _, _, _, device_constraints, _, _ = scheduler._prepare(skip_validation=True)

    assert device_constraints[0]["efficiency"].iloc[0] == pytest.approx(0.9**0.25)


def test_deserialize_storage_soc_at_start_from_state_of_charge_time_series(
    add_charging_station_assets, setup_markets
):
    start = pd.Timestamp("2015-01-01T00:00:00+01:00")
    end = start + timedelta(hours=12)
    charging_station = add_charging_station_assets["Test charging station"]
    power_sensor = next(s for s in charging_station.sensors if s.name == "power")

    scheduler = StorageScheduler(
        power_sensor,
        start,
        end,
        power_sensor.event_resolution,
        flex_model={
            "state-of-charge": [
                {
                    "start": "2014-12-31T23:30:00+01:00",
                    "end": "2015-01-01T00:30:00+01:00",
                    "value": "3.1 MWh",
                }
            ],
            "soc-min": "0 MWh",
            "soc-max": "5 MWh",
            "power-capacity": "2 MW",
        },
        flex_context={"consumption-price": {"sensor": setup_markets["epex_da"].id}},
    )

    scheduler.deserialize_config()

    assert scheduler.flex_model["soc_at_start"] == 3.1


def test_deserialize_storage_soc_at_start_rejects_stale_state_of_charge_sensor(
    add_charging_station_assets, setup_markets, setup_sources, db
):
    start = pd.Timestamp("2015-01-01T06:00:00+01:00")
    end = start + timedelta(hours=12)
    charging_station = add_charging_station_assets["Test charging station"]
    power_sensor = next(s for s in charging_station.sensors if s.name == "power")
    soc_sensor = add_charging_station_assets["uni-soc"]

    db.session.add(
        TimedBelief(
            sensor=soc_sensor,
            source=setup_sources["Seita"],
            event_start=start - timedelta(hours=2),
            belief_horizon=timedelta(0),
            event_value=2.75,
        )
    )
    db.session.flush()

    scheduler = StorageScheduler(
        power_sensor,
        start,
        end,
        power_sensor.event_resolution,
        flex_model={
            "state-of-charge": {"sensor": soc_sensor.id},
            "soc-min": "0 MWh",
            "soc-max": "5 MWh",
            "power-capacity": "2 MW",
        },
        flex_context={"consumption-price": {"sensor": setup_markets["epex_da"].id}},
    )

    with pytest.raises(ValueError, match="No recent state-of-charge value found"):
        scheduler.deserialize_config()


@pytest.mark.parametrize(
    "capacities",
    [
        {"consumption-capacity": "0 kW", "production-capacity": "0 kW"},
        {"power-capacity": "0 kW"},
    ],
)
def test_deserialize_storage_soc_at_start_accepts_no_recent_state_of_charge_when_idle(
    add_charging_station_assets, setup_markets, capacities
):
    """A device pinned at zero power throughout the schedule needs no recent state-of-charge reading, and gets no stock constraints."""
    start = pd.Timestamp("2015-01-01T06:00:00+01:00")
    end = start + timedelta(hours=12)
    charging_station = add_charging_station_assets["Test charging station"]
    power_sensor = next(s for s in charging_station.sensors if s.name == "power")
    soc_sensor = add_charging_station_assets["uni-soc"]

    scheduler = StorageScheduler(
        power_sensor,
        start,
        end,
        power_sensor.event_resolution,
        flex_model={
            "state-of-charge": {"sensor": soc_sensor.id},
            "soc-min": "0 MWh",
            "soc-max": "5 MWh",
            **capacities,
        },
        flex_context={"consumption-price": {"sensor": setup_markets["epex_da"].id}},
    )

    scheduler.deserialize_config()

    assert scheduler.flex_model.get("soc_at_start") is None


def test_deserialize_storage_soc_at_start_rejects_missing_state_of_charge_sensor(
    add_charging_station_assets, setup_markets
):
    start = pd.Timestamp("2015-01-01T00:00:00+01:00")
    end = start + timedelta(hours=12)
    charging_station = add_charging_station_assets["Test charging station"]
    power_sensor = next(s for s in charging_station.sensors if s.name == "power")

    scheduler = StorageScheduler(
        power_sensor,
        start,
        end,
        power_sensor.event_resolution,
        flex_model={
            "state-of-charge": {"sensor": 999999},
            "soc-min": "0 MWh",
            "soc-max": "5 MWh",
            "power-capacity": "2 MW",
        },
        flex_context={"consumption-price": {"sensor": setup_markets["epex_da"].id}},
    )

    with pytest.raises(
        ValueError,
        match="State-of-charge sensor with id 999999 was not found.",
    ):
        scheduler._resolve_soc_at_start_from_state_of_charge(  # noqa: SLF001
            scheduler.flex_model, power_sensor
        )


def test_resolve_soc_at_start_from_percent_sensor_uses_device_sensor_fallback(
    add_charging_station_assets, db, setup_sources
):
    start = pd.Timestamp("2015-01-01T00:00:00+01:00")
    end = start + timedelta(hours=12)
    charging_station = add_charging_station_assets["Test charging station"]
    power_sensor = next(s for s in charging_station.sensors if s.name == "power")
    soc_sensor = Sensor(
        name="soc-percent",
        generic_asset=charging_station,
        event_resolution=timedelta(0),
        unit="%",
    )
    db.session.add(soc_sensor)
    db.session.flush()
    db.session.add(
        TimedBelief(
            sensor=soc_sensor,
            source=setup_sources["Seita"],
            event_start=start - timedelta(minutes=15),
            belief_horizon=timedelta(0),
            event_value=50,
        )
    )
    db.session.flush()

    scheduler = StorageScheduler(
        asset_or_sensor=power_sensor.generic_asset.parent_asset,
        start=start,
        end=end,
        resolution=power_sensor.event_resolution,
        flex_model={},
    )

    assert scheduler.sensor is None
    assert (
        scheduler._resolve_soc_at_start_from_sensor(  # noqa: SLF001
            soc_sensor, {}, power_sensor
        )
        == 2.5
    )


def test_storage_scheduler_chp_coupling(app, db):
    """Test that the StorageScheduler enforces CHP coupling constraints between devices.

    Models a Combined Heat and Power unit with three sensors.

    In the flex-model, the coupling coefficients are entered as positive magnitudes::

        gas input   -> 1.0
        heat output -> 0.5
        power output -> 0.3

    Internally, the CHP is interpreted with the signed commodity-flow coefficients::

        P_gas   ->  1.0
        P_heat  -> -0.5
        P_power -> -0.3

    The returned storage schedule for the heat buffer is still positive, because this
    test uses the storage sign convention for buffer charging.

    - d=0  gas input:    CHP gas consumption
    - d=1  heat output:  CHP heat -> heat buffer
    - d=2  power output: CHP electricity production

    The heat output is forced to exactly 5 kW per step by combining:
    - ``production-capacity: "0 kW"``  (hard lower bound: derivative_min = 0)
    - ``consumption-capacity: "5 kW"`` (hard upper bound: derivative_max = 0.005 MW)
    - ``soc-targets`` requiring 20 kWh at the end of the 4-hour window

    With soc_at_start = 0 and max 5 kW over 4 × 1-hour steps the only feasible
    solution is P_heat = 5 kW every step. Substituting P_heat = 5 kW gives
    alpha = 5 / 0.5 = 10 kW, so:

        P_gas   =  1.0 × 10 kW = 10 kW
        P_power = −0.3 × 10 kW = −3 kW
    """
    # ---- asset type + asset
    chp_type = get_or_create_model(GenericAssetType, name="chp-plant")
    chp = GenericAsset(name="CHP plant (coupling test)", generic_asset_type=chp_type)
    db.session.add(chp)
    db.session.flush()

    # ---- schedule window
    start = pd.Timestamp("2026-01-01T00:00:00+01:00")
    end = pd.Timestamp("2026-01-01T04:00:00+01:00")
    resolution = timedelta(hours=1)

    # CHP efficiencies (same values as the factory scenario in test_commitments.py)
    ETA_HEAT = 0.5  # fraction of gas input that becomes heat
    ETA_POWER = 0.3  # fraction of gas input that becomes electricity

    # ---- sensors
    gas_input_sensor = Sensor(
        name="CHP gas input (coupling test)",
        generic_asset=chp,
        unit="MW",
        event_resolution=resolution,
    )
    heat_output_sensor = Sensor(
        name="CHP heat output (coupling test)",
        generic_asset=chp,
        unit="MW",
        event_resolution=resolution,
    )
    power_output_sensor = Sensor(
        name="CHP power output (coupling test)",
        generic_asset=chp,
        unit="MW",
        event_resolution=resolution,
    )
    db.session.add_all([gas_input_sensor, heat_output_sensor, power_output_sensor])
    db.session.flush()

    # ---- flex model
    # Flex-model coupling-coefficients are user-facing positive magnitudes.
    # The intended internal CHP coefficients are +1.0 for gas, -0.5 for heat,
    # and -0.3 for power.
    flex_model = [
        {
            # d=0: gas input — pure flow device (no SoC), can only consume gas.
            "sensor": gas_input_sensor.id,
            "power-capacity": "20 kW",
            "production-capacity": "0 kW",  # derivative_min = 0
            "coupling": "chp",
            "coupling-coefficient": 1.0,
        },
        {
            # d=1: heat output — tracks heat-buffer SoC, positive ems_power = heat
            # added to buffer. The SoC target forces P_heat = 5 kW per step.
            "sensor": heat_output_sensor.id,
            "soc-at-start": "0 MWh",
            "soc-min": "0 MWh",
            "soc-max": "0.02 MWh",  # 20 kWh — matches the SoC target
            "soc-targets": [
                {
                    # Single target at the schedule end: cumulative heat = 20 kWh.
                    # With max 5 kW and 4 × 1 h steps the only feasible solution
                    # is 5 kW every step.
                    "start": "2026-01-01T04:00:00+01:00",
                    "duration": "PT1H",
                    "value": "0.02 MWh",
                }
            ],
            "power-capacity": "5 kW",
            "consumption-capacity": "5 kW",
            "production-capacity": "0 kW",  # can only add heat, not extract
            "prefer-charging-sooner": True,
            "coupling": "chp",
            "coupling-coefficient": ETA_HEAT,  # = 0.5
        },
        {
            # d=2: power output — pure flow device (no SoC), can only produce
            # electricity (negative ems_power).
            "sensor": power_output_sensor.id,
            "power-capacity": "6 kW",
            "consumption-capacity": "0 kW",  # derivative_max = 0
            "coupling": "chp",
            "coupling-coefficient": ETA_POWER,  # = 0.3 (sign inferred from capacities)
        },
    ]

    flex_context = {
        "consumption-price": "50 EUR/MWh",
        "production-price": "50 EUR/MWh",
        "site-power-capacity": "1 MW",  # large enough to avoid EMS constraints
    }

    scheduler = StorageScheduler(
        asset_or_sensor=chp,
        start=start,
        end=end,
        resolution=resolution,
        flex_model=flex_model,
        flex_context=flex_context,
        return_multiple=True,
    )

    results = scheduler.compute(skip_validation=True)

    # ---- extract storage schedules per sensor
    storage_schedules = {
        r["sensor"]: r["data"] for r in results if r.get("name") == "storage_schedule"
    }

    assert gas_input_sensor in storage_schedules, "Gas input schedule missing"
    assert heat_output_sensor in storage_schedules, "Heat output schedule missing"
    assert power_output_sensor in storage_schedules, "Power output schedule missing"

    gas_schedule = storage_schedules[gas_input_sensor]
    heat_schedule = storage_schedules[heat_output_sensor]
    power_schedule = storage_schedules[power_output_sensor]

    # The SoC target of 20 kWh is met after 4 × 1-hour steps at 5 kW.
    # The schedule index runs from ``start`` to ``end`` inclusive (5 time slots),
    # so the last slot has no binding SoC constraint and the CHP is idle there.
    # All assertions therefore apply to the first four active slots only.
    active_steps = slice(None, -1)  # exclude the final trailing idle slot

    # Heat output is forced to exactly 5 kW per step by the SoC target.
    # alpha = P_heat / ETA_HEAT = 0.005 / 0.5 = 0.010 MW
    np.testing.assert_allclose(
        heat_schedule.iloc[active_steps],
        0.005,  # 5 kW expressed in MW
        rtol=1e-4,
        err_msg="Heat output should be exactly 5 kW per step (forced by SoC target)",
    )

    # Coupling: P_gas = 1.0 * alpha = 0.010 MW = 10 kW
    np.testing.assert_allclose(
        gas_schedule.iloc[active_steps],
        0.010,  # 10 kW expressed in MW
        rtol=1e-4,
        err_msg="Gas input must be 10 kW — determined by coupling (1.0 * alpha)",
    )

    # Coupling: P_power = -ETA_POWER * alpha = -0.3 * 0.010 MW = -0.003 MW = -3 kW
    np.testing.assert_allclose(
        power_schedule.iloc[active_steps],
        -0.003,  # -3 kW expressed in MW
        rtol=1e-4,
        err_msg="Power output must be -3 kW — determined by coupling (-0.3 * alpha)",
    )


def test_factory_chp_dispatch_through_storage_scheduler(app, db):
    """The full factory scenario, scheduled end-to-end through ``StorageScheduler.compute()``.

    That is a CHP, a gas boiler and an e-heater, together meeting a fixed steam demand.

    Unlike the engine-level ``test_factory_chp_dispatch``, which passes balance groups to ``device_scheduler`` directly,
    this test only supplies a flex-model and a flex-context.
    Each converter is described as one device per commodity port, tied together by a coupling group.
    The heat and steam commodities have no energy prices in the flex-context,
    so the scheduler derives internal-node balance groups for them.

    Topology (flex-model device indices)::

        electricity (grid) --0--> [e-heater] --1--> heat
        gas (grid)         --2--> [boiler]   --3--> heat
        heat               --4--> [steamer]  --5--> steam
        gas (grid)         --6--> [CHP]      --7--> steam
                                             --8--> electricity (grid)
        steam              --9--> fixed 15 kW demand (inflexible sensor)

    Prices: gas 20 EUR/MWh, electricity 50 EUR/MWh.
    Marginal cost per kW of steam: CHP (20·20 − 50·6) / 10 = 10, boiler-via-steamer 20, e-heater-via-steamer 50.
    So the CHP runs at maximum (20 kW gas → 10 kW steam + 6 kW power),
    and the boiler covers the remaining 5 kW of steam via the steamer;
    the e-heater stays off.
    """
    factory_type = get_or_create_model(GenericAssetType, name="factory")
    factory = GenericAsset(
        name="Factory (end-to-end CHP dispatch)", generic_asset_type=factory_type
    )
    db.session.add(factory)
    db.session.flush()

    start = pd.Timestamp("2026-01-01T00:00:00+01:00")
    end = pd.Timestamp("2026-01-01T04:00:00+01:00")
    resolution = timedelta(hours=1)

    def make_sensor(name: str) -> Sensor:
        sensor = Sensor(
            name=name, generic_asset=factory, unit="MW", event_resolution=resolution
        )
        db.session.add(sensor)
        return sensor

    eheater_elec_in = make_sensor("e-heater electricity input")
    eheater_heat_out = make_sensor("e-heater heat output")
    boiler_gas_in = make_sensor("boiler gas input")
    boiler_heat_out = make_sensor("boiler heat output")
    steamer_heat_in = make_sensor("steamer heat input")
    steamer_steam_out = make_sensor("steamer steam output")
    chp_gas_in = make_sensor("CHP gas input")
    chp_steam_out = make_sensor("CHP steam output")
    chp_power_out = make_sensor("CHP power output")
    steam_demand = make_sensor("steam demand")
    db.session.flush()

    # A constant 15 kW steam demand, recorded as beliefs.
    # By default, power sensors store consumption as negative values.
    # (get_power_values flips the sign to the scheduler's consumption-positive convention.)
    index = initialize_index(start, end, resolution)
    source = get_or_create_model(DataSource, name="test source", type="forecaster")
    db.session.add_all(
        TimedBelief(
            sensor=steam_demand,
            source=source,
            event_start=dt,
            belief_time=start,
            event_value=-15e-3,  # 15 kW in MW
        )
        for dt in index
    )
    db.session.commit()

    def input_port(sensor: Sensor, commodity: str, coupling: str, max_power: str):
        return {
            "sensor": sensor.id,
            "commodity": commodity,
            "coupling": coupling,
            "coupling-coefficient": 1.0,
            "power-capacity": max_power,
            "production-capacity": "0 kW",
        }

    def output_port(
        sensor: Sensor, commodity: str, coupling: str, coefficient: float = 1.0
    ):
        return {
            "sensor": sensor.id,
            "commodity": commodity,
            "coupling": coupling,
            "coupling-coefficient": coefficient,
            "power-capacity": "1 MW",
            "consumption-capacity": "0 kW",
        }

    flex_model = [
        input_port(eheater_elec_in, "electricity", "eheater", "100 kW"),
        output_port(eheater_heat_out, "heat", "eheater"),
        input_port(boiler_gas_in, "gas", "boiler", "10 kW"),
        output_port(boiler_heat_out, "heat", "boiler"),
        input_port(steamer_heat_in, "heat", "steamer", "1 MW"),
        output_port(steamer_steam_out, "steam", "steamer"),
        input_port(chp_gas_in, "gas", "chp", "20 kW"),
        output_port(chp_steam_out, "steam", "chp", coefficient=0.5),
        output_port(chp_power_out, "electricity", "chp", coefficient=0.3),
    ]

    flex_context = [
        {
            "commodity": "electricity",
            "consumption-price": "50 EUR/MWh",
            "production-price": "50 EUR/MWh",
        },
        {
            "commodity": "gas",
            "consumption-price": "20 EUR/MWh",
            "production-price": "20 EUR/MWh",
        },
        {
            # No prices: steam is an internal node. Its fixed demand is inflexible.
            "commodity": "steam",
            "inflexible-device-sensors": [steam_demand.id],
        },
        # The heat commodity has no context at all: also an internal node.
    ]

    scheduler = StorageScheduler(
        asset_or_sensor=factory,
        start=start,
        end=end,
        resolution=resolution,
        belief_time=start,
        flex_model=flex_model,
        flex_context=flex_context,
        return_multiple=True,
    )

    results = scheduler.compute(skip_validation=True)

    # The scheduler derived one balance group per priceless commodity:
    # heat: e-heater out (1), boiler out (3), steamer in (4)
    # steam: steamer out (5), CHP out (7), inflexible demand (9)
    assert scheduler.balance_groups == {"heat": [1, 3, 4], "steam": [5, 7, 9]}

    schedules = {
        r["sensor"]: r["data"] for r in results if r.get("name") == "storage_schedule"
    }

    expected_mw = {
        eheater_elec_in: 0.0,
        eheater_heat_out: 0.0,
        boiler_gas_in: 0.005,
        boiler_heat_out: -0.005,
        steamer_heat_in: 0.005,
        steamer_steam_out: -0.005,
        chp_gas_in: 0.020,
        chp_steam_out: -0.010,
        chp_power_out: -0.006,
    }
    for sensor, expected_value in expected_mw.items():
        np.testing.assert_allclose(
            schedules[sensor],
            expected_value,
            rtol=1e-4,
            atol=1e-9,
            err_msg=f"Unexpected schedule for {sensor.name}",
        )

    commodity_costs = next(
        r["data"] for r in results if r.get("name") == "commodity_costs"
    )
    assert set(commodity_costs.keys()) == {"electricity", "gas"}
    assert commodity_costs["gas"] > 0
    assert commodity_costs["electricity"] < 0  # CHP produces net electricity sales


def test_off_tick_soc_relaxation_covers_all_devices_of_a_shared_stock(
    add_battery_assets, db
):
    """Auto-relaxation scoped by stock covers the whole stock group.

    Devices 0 and 1 share a stock whose SoC parameters - including an off-tick
    soc-minima - live on a stock-only entry, while device 2 uses an on-tick
    soc-minima of its own. The shared stock's minima should be softened into
    commitments (landing on the group's first device), while device 2's minima
    should remain hard constraints.
    """
    template = add_battery_assets["Test battery"]
    asset = GenericAsset(
        name="Test shared-stock battery site",
        generic_asset_type=template.generic_asset_type,
        owner=template.owner,
    )
    power_sensors = [
        Sensor(
            name=f"shared-stock power {i}",
            generic_asset=asset,
            event_resolution=timedelta(minutes=15),
            unit="MW",
        )
        for i in range(3)
    ]
    soc_sensor = Sensor(
        name="shared-stock state of charge",
        generic_asset=asset,
        event_resolution=timedelta(0),
        unit="MWh",
    )
    db.session.add_all([asset, soc_sensor, *power_sensors])
    db.session.flush()
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 1, 16, 45))
    end = tz.localize(datetime(2015, 1, 1, 17, 15))
    resolution = timedelta(minutes=15)

    device_properties = {
        "power-capacity": "0.04 MW",
        "consumption-capacity": "0.04 MW",
        "production-capacity": "0.04 MW",
        "roundtrip-efficiency": 1,
    }
    soc_parameters = {
        "soc-at-start": "0 MWh",
        "soc-min": "0 MWh",
        "soc-max": "1 MWh",
    }
    off_tick_minima = [{"datetime": "2015-01-01T17:12:00+01:00", "value": "1 MWh"}]
    on_tick_minima = [{"datetime": "2015-01-01T17:00:00+01:00", "value": "1 MWh"}]

    scheduler = StorageScheduler(
        asset,
        start,
        end,
        resolution,
        flex_model=[
            {
                "sensor": power_sensors[0].id,
                "state-of-charge": {"sensor": soc_sensor.id},
                **device_properties,
            },
            {
                "sensor": power_sensors[1].id,
                "state-of-charge": {"sensor": soc_sensor.id},
                **device_properties,
            },
            {
                # Stock-only entry holding the shared stock's SoC parameters
                "state-of-charge": {"sensor": soc_sensor.id},
                **soc_parameters,
                "soc-minima": off_tick_minima,
            },
            {
                "sensor": power_sensors[2].id,
                **device_properties,
                **soc_parameters,
                "soc-minima": on_tick_minima,
            },
        ],
        flex_context={
            "consumption-price": "0 EUR/MWh",
            "production-price": "0 EUR/MWh",
            "site-power-capacity": "1 MW",
            # relaxation is otherwise off, so any softening is due to off-tick projection
            "relax-constraints": False,
        },
    )

    _, _, _, _, _, device_constraints, _, commitments = scheduler._prepare(
        skip_validation=True
    )

    assert (
        scheduler.flex_context["relax_soc_constraints"] is True
    ), "off-tick SoC constraints should automatically enable SoC relaxation"

    soc_minima_commitments = [
        c for c in commitments if getattr(c, "name", "") == "any soc minima"
    ]
    assert (
        len(soc_minima_commitments) == 1
        and (soc_minima_commitments[0].device == 0).all()
    ), "the shared stock's soc-minima should be softened once, on the group's first device"

    constraints_2 = device_constraints[2].tz_convert(tz)
    assert constraints_2.loc[start, "min"] == pytest.approx(
        4
    ), "the on-tick device's soc-minima should remain a hard constraint"


def test_stock_only_soc_targets_skip_instantaneous_sensor_horizon_check(app, caplog):
    """A stock-only SoC entry must not use an instantaneous sensor as a time horizon."""
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 1, 16, 45))
    target_end = tz.localize(datetime(2015, 1, 1, 17, 12))
    sensor = SimpleNamespace(
        event_resolution=timedelta(0),
        timezone=tz,
        unit="MWh",
    )
    schema = StorageFlexModelSchema(start=start, sensor=sensor)
    with caplog.at_level(logging.WARNING), app.app_context():
        flex_model = schema.load(
            {
                "soc-at-start": "0 MWh",
                "soc-min": "0 MWh",
                "soc-max": "1 MWh",
                "soc-targets": [
                    {"datetime": target_end.isoformat(), "value": "0.5 MWh"}
                ],
            }
        )

    assert not any(
        "Maximum scheduling horizon is 0:00:00" in record.getMessage()
        for record in caplog.records
    )
    target = flex_model["soc_targets"][0]
    assert target["end"] == target_end
    assert target["value"].magnitude == pytest.approx(0.5)


def test_soc_targets_allow_disabled_horizon(app, monkeypatch):
    """A disabled horizon limit must allow targets with a sensor."""
    start = datetime(2015, 1, 1, 16, 45, tzinfo=pytz.UTC)
    target_end = start + timedelta(hours=2)
    monkeypatch.setitem(app.config, "FLEXMEASURES_MAX_PLANNING_HORIZON", None)
    sensor = SimpleNamespace(
        event_resolution=timedelta(minutes=15),
        timezone=pytz.UTC,
        unit="MWh",
    )
    schema = StorageFlexModelSchema(start=start, sensor=sensor)

    with app.app_context():
        flex_model = schema.load(
            {
                "soc-at-start": "0 MWh",
                "soc-min": "0 MWh",
                "soc-max": "1 MWh",
                "soc-targets": [
                    {"datetime": target_end.isoformat(), "value": "0.5 MWh"}
                ],
            }
        )

    assert flex_model["soc_targets"][0]["end"] == target_end


def test_instantaneous_sensor_still_checks_fixed_duration_horizon(
    app, caplog, monkeypatch
):
    """A fixed duration does not depend on the instantaneous sensor resolution."""
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 1, 16, 45))
    target_end = start + timedelta(hours=2)
    sensor = SimpleNamespace(
        event_resolution=timedelta(0),
        timezone=tz,
        unit="MWh",
    )
    monkeypatch.setitem(
        app.config, "FLEXMEASURES_MAX_PLANNING_HORIZON", timedelta(hours=1)
    )
    schema = StorageFlexModelSchema(start=start, sensor=sensor)
    with caplog.at_level(logging.WARNING), app.app_context():
        schema.load(
            {
                "soc-at-start": "0 MWh",
                "soc-min": "0 MWh",
                "soc-max": "1 MWh",
                "soc-targets": [
                    {"datetime": target_end.isoformat(), "value": "0.5 MWh"}
                ],
            }
        )

    assert any(
        "Maximum scheduling horizon is 1:00:00" in record.getMessage()
        for record in caplog.records
    )


def _schedule_shared_and_single_stock(
    template: GenericAsset,
    db,
    asset_name: str,
    device_properties: list[dict],
    soc_parameters: dict,
    resolution: timedelta = timedelta(minutes=15),
) -> tuple[pd.Series, pd.Series | None, pd.Series]:
    """Schedule a shared stock and, if it has a single device, the same stock without sharing.

    Each entry of ``device_properties`` becomes a device on the shared stock,
    whose SoC parameters live on a stock-only entry.
    For a single entry, the same device is also scheduled as an ordinary single-device stock.

    :returns: The stored SoC schedule of the shared stock (in MWh),
              that of the single-device stock (or None),
              and the shared stock as the solver itself modelled it (in MWh, on the same index).
    """
    asset = GenericAsset(
        name=asset_name,
        generic_asset_type=template.generic_asset_type,
        owner=template.owner,
    )
    power_sensors = [
        Sensor(
            name=f"{asset_name} power {i}",
            generic_asset=asset,
            event_resolution=resolution,
            unit="MW",
        )
        for i in range(len(device_properties) + 1)
    ]
    shared_soc_sensor, single_soc_sensor = (
        Sensor(
            name=f"{asset_name} {kind} state of charge",
            generic_asset=asset,
            event_resolution=timedelta(0),
            unit="MWh",
        )
        for kind in ("shared", "single")
    )
    db.session.add_all([asset, shared_soc_sensor, single_soc_sensor, *power_sensors])
    db.session.flush()
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 1, 12))
    end = tz.localize(datetime(2015, 1, 1, 14))
    flex_context = {
        "consumption-price": "0 EUR/MWh",
        "production-price": "0 EUR/MWh",
        "site-power-capacity": "10 MW",
    }

    # The shared stock: its devices only point at the stock, whose SoC parameters live on a stock-only entry
    flex_model = [
        {
            "sensor": power_sensors[i].id,
            "state-of-charge": {"sensor": shared_soc_sensor.id},
            **properties,
        }
        for i, properties in enumerate(device_properties)
    ] + [
        {
            "state-of-charge": {"sensor": shared_soc_sensor.id},
            **soc_parameters,
        }
    ]
    captured = {}

    def capture_model(*args, **kwargs):
        results = device_scheduler(*args, **kwargs)
        captured["model"] = results[-1]
        return results

    with mock.patch(
        "flexmeasures.data.models.planning.storage.device_scheduler",
        side_effect=capture_model,
    ):
        results = StorageScheduler(
            asset,
            start,
            end,
            resolution,
            flex_model=flex_model,
            flex_context=flex_context,
            return_multiple=True,
        ).compute()
    shared_soc = next(
        r["data"] for r in results if r.get("sensor") == shared_soc_sensor
    )

    # The solver's own stock: the Pyomo model holds it per stock group, in MW times the resolution, at the end of each step
    solver_stock = captured["model"].group_stock
    group = f"stock:{shared_soc_sensor.id}"
    solver_soc = pd.Series(
        [
            solver_stock[group, j].value * (resolution / timedelta(hours=1))
            for j in captured["model"].j
        ],
        index=shared_soc.index[1:],
    )

    if len(device_properties) > 1:
        return shared_soc, None, solver_soc

    # The same stock, scheduled as an ordinary single-device stock
    results = StorageScheduler(
        asset,
        start,
        end,
        resolution,
        flex_model={
            "sensor": power_sensors[-1].id,
            "state-of-charge": {"sensor": single_soc_sensor.id},
            **device_properties[0],
            **soc_parameters,
        },
        flex_context=flex_context,
        return_multiple=True,
    ).compute()
    single_soc = next(
        r["data"] for r in results if r.get("sensor") == single_soc_sensor
    )
    return shared_soc, single_soc, solver_soc


def test_shared_stock_soc_decays_like_single_device_stock(
    add_battery_assets, db, app, monkeypatch
):
    """A shared stock's stored state of charge applies the storage losses to its starting stock, too.

    Without flows, a stock with a storage efficiency below 1 can only decay.
    Its stored SoC should be the same whether the stock is shared or not,
    and equal the stock that the solver itself modelled.
    """
    # Pyomo exposes the solver's stock per stock group, the direct HiGHS backend does not
    monkeypatch.setitem(app.config, "FLEXMEASURES_LP_SOLVER", "appsi_highs")
    idle_device = {"power-capacity": "0 MW"}
    soc_parameters = {
        "soc-at-start": "0.8 MWh",
        "soc-min": "0 MWh",
        "soc-max": "1 MWh",
        "storage-efficiency": "90%",  # per 15 minutes, the resolution of the power sensors
    }
    template = add_battery_assets["Test battery"]

    shared_soc, _, solver_soc = _schedule_shared_and_single_stock(
        template,
        db,
        "Test decaying shared stock",
        [idle_device, idle_device],
        soc_parameters,
    )
    _, single_soc, _ = _schedule_shared_and_single_stock(
        template,
        db,
        "Test decaying single stock",
        [idle_device],
        soc_parameters,
    )

    expected_soc = 0.8 * 0.9 ** np.arange(len(shared_soc))
    assert single_soc.values == pytest.approx(expected_soc, abs=1e-6)
    assert shared_soc.values == pytest.approx(
        single_soc.values, abs=1e-6
    ), "the shared stock's starting stock should decay like that of a single-device stock"
    assert shared_soc.iloc[1:].values == pytest.approx(
        solver_soc.values, abs=1e-6
    ), "the stored SoC should be the stock that the solver modelled"


def test_shared_stock_soc_with_flows_matches_solver_stock(
    add_battery_assets, db, app, monkeypatch
):
    """A shared stock's stored state of charge equals the solver's stock, also when its devices have flows.

    The devices convert with different efficiencies, and a target forces them to move the stock.
    """
    monkeypatch.setitem(app.config, "FLEXMEASURES_LP_SOLVER", "appsi_highs")
    device_properties = [
        {"power-capacity": "0.2 MW", "charging-efficiency": "95%"},
        {"power-capacity": "0.3 MW", "discharging-efficiency": "80%"},
    ]
    soc_parameters = {
        "soc-at-start": "0.8 MWh",
        "soc-min": "0 MWh",
        "soc-max": "1 MWh",
        "storage-efficiency": "99%",
        "soc-targets": [
            {"datetime": "2015-01-01T13:00:00+01:00", "value": "0.3 MWh"},
            {"datetime": "2015-01-01T14:00:00+01:00", "value": "0.6 MWh"},
        ],
    }

    shared_soc, _, solver_soc = _schedule_shared_and_single_stock(
        add_battery_assets["Test battery"],
        db,
        "Test shared stock with flows",
        device_properties,
        soc_parameters,
    )

    assert shared_soc.iloc[1:].values == pytest.approx(
        solver_soc.values, abs=1e-6
    ), "the stored SoC should be the stock that the solver modelled"
    tz = pytz.timezone("Europe/Amsterdam")
    assert shared_soc[tz.localize(datetime(2015, 1, 1, 13))] == pytest.approx(0.3)
    assert shared_soc[tz.localize(datetime(2015, 1, 1, 14))] == pytest.approx(0.6)


def test_validate_power_constraints():
    """Contradictory power bounds are reported as violations; unset (NaN) time steps are skipped."""
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 1))
    end = tz.localize(datetime(2015, 1, 1, 1))
    resolution = timedelta(minutes=15)
    constraints = initialize_df(StorageScheduler.COLUMNS, start, end, resolution)

    # A consistent frame yields no violations.
    constraints["derivative min"] = -1
    constraints["derivative max"] = 1
    assert validate_power_constraints(constraints) == []

    # Time steps where a bound is unset are skipped.
    constraints["derivative equals"] = [2, None, None, None]
    violations = validate_power_constraints(constraints)
    assert len(violations) == 1
    assert "derivative_equals(t) <= derivative_max(t)" in violations[0]["condition"]

    # A lower bound above the upper bound is flagged for each affected time step.
    constraints["derivative equals"] = None
    constraints["derivative min"] = [2, 2, -1, -1]
    violations = validate_power_constraints(constraints)
    assert len(violations) == 2
    assert all(
        "derivative_min(t) <= derivative_max(t)" in v["condition"] for v in violations
    )


def test_multi_device_validation_survives_stockless_device(add_battery_assets, db):
    """A stock-less device must not disable constraint validation for subsequent devices.

    Device 0 has no stock (no soc-at-start), so its storage constraints are not validated.
    Device 1 has an unreachable hard soc-target (above soc-max),
    which validation should still report as a clear error, rather than passing it on to the solver.
    """
    template = add_battery_assets["Test battery"]
    asset = GenericAsset(
        name="Test stock-less device site",
        generic_asset_type=template.generic_asset_type,
        owner=template.owner,
    )
    sensor_0 = Sensor(
        name="stock-less power",
        generic_asset=asset,
        event_resolution=timedelta(minutes=15),
        unit="MW",
    )
    sensor_1 = Sensor(
        name="battery power",
        generic_asset=asset,
        event_resolution=timedelta(minutes=15),
        unit="MW",
    )
    db.session.add_all([asset, sensor_0, sensor_1])
    db.session.flush()
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 1))
    end = tz.localize(datetime(2015, 1, 2))
    resolution = timedelta(minutes=15)

    scheduler = StorageScheduler(
        asset,
        start,
        end,
        resolution,
        flex_model=[
            {
                # A stock-less device (e.g. a PV curtailment or converter port): no soc-at-start.
                "sensor": sensor_0.id,
                "power-capacity": "1 MW",
                "production-capacity": "1 MW",
                "consumption-capacity": "0 MW",
            },
            {
                "sensor": sensor_1.id,
                "soc-at-start": "0 MWh",
                "soc-min": "0 MWh",
                "soc-max": "1 MWh",
                "power-capacity": "0.04 MW",
                "soc-targets": [
                    {
                        "datetime": "2015-01-01T12:00:00+01:00",
                        # unreachable: above soc-max
                        "value": "2 MWh",
                    }
                ],
            },
        ],
        flex_context={
            "consumption-price": "0 EUR/MWh",
            "production-price": "0 EUR/MWh",
            "site-power-capacity": "2 MW",
            # Keep the target hard, so that validation has something to report.
            # Relaxed targets are breached at a price instead, which is a schedule, not an error.
            "relax-soc-constraints": False,
        },
    )

    with pytest.raises(ValueError, match="Constraint validation"):
        scheduler.compute()


def test_multi_device_accepts_state_of_charge_time_series(add_battery_assets, db):
    """A device in a multi-device flex-model may give its state of charge as a time series.

    This used to crash with ``AttributeError: 'list' object has no attribute 'get'``,
    because only a sensor reference (a dict) has a ``sensor`` key.
    The first device has to reach 1 MWh by the end of the day, without losses,
    so it charges exactly what its state of charge at the start (0.5 MWh) lacks.
    """
    template = add_battery_assets["Test battery"]
    asset = GenericAsset(
        name="Test soc time series site",
        generic_asset_type=template.generic_asset_type,
        owner=template.owner,
    )
    sensors = [
        Sensor(
            name=f"power {i}",
            generic_asset=asset,
            event_resolution=timedelta(minutes=15),
            unit="MW",
        )
        for i in range(2)
    ]
    db.session.add_all([asset, *sensors])
    db.session.flush()
    tz = pytz.timezone("Europe/Amsterdam")
    start = tz.localize(datetime(2015, 1, 1))
    end = tz.localize(datetime(2015, 1, 2))

    scheduler = StorageScheduler(
        asset,
        start,
        end,
        timedelta(minutes=15),
        flex_model=[
            {
                "sensor": sensors[0].id,
                "soc-min": "0 MWh",
                "soc-max": "1 MWh",
                "power-capacity": "0.04 MW",
                "charging-efficiency": "100%",
                "storage-efficiency": "100%",
                "state-of-charge": [
                    {
                        "start": "2015-01-01T00:00:00+01:00",
                        "end": "2015-01-01T00:00:00+01:00",
                        "value": "0.5 MWh",
                    }
                ],
                "soc-targets": [
                    {
                        "start": "2015-01-02T00:00:00+01:00",
                        "end": "2015-01-02T00:00:00+01:00",
                        "value": "1 MWh",
                    }
                ],
            },
            {
                "sensor": sensors[1].id,
                "soc-at-start": "0 MWh",
                "soc-min": "0 MWh",
                "soc-max": "1 MWh",
                "power-capacity": "0.04 MW",
            },
        ],
        flex_context={
            "consumption-price": "10 EUR/MWh",
            "production-price": "5 EUR/MWh",
            "site-power-capacity": "2 MW",
        },
        return_multiple=True,
    )

    results = scheduler.compute()

    for sensor in sensors:
        schedule = _storage_schedule_for_sensor(results, sensor)
        assert len(schedule) == 96
    # The time series sets the first device's state of charge at the start (0.5 MWh),
    # so it charges the other 0.5 MWh (in MW per quarter-hour) to reach its 1 MWh target.
    charged_mwh = _storage_schedule_for_sensor(results, sensors[0]).sum() / 4
    assert charged_mwh == pytest.approx(0.5)


def test_multi_device_accepts_state_of_charge_time_series_on_stock_only_entry(
    add_battery_assets, db
):
    """An entry without a power sensor may give its state of charge as a time series, too.

    Finding the entry's asset used to crash with
    ``TypeError: list indices must be integers or slices, not str``,
    because only a sensor reference (a dict) points to an asset.
    """
    template = add_battery_assets["Test battery"]
    asset = GenericAsset(
        name="Test soc time series stock-only site",
        generic_asset_type=template.generic_asset_type,
        owner=template.owner,
    )
    sensor = Sensor(
        name="power",
        generic_asset=asset,
        event_resolution=timedelta(minutes=15),
        unit="MW",
    )
    db.session.add_all([asset, sensor])
    db.session.flush()
    tz = pytz.timezone("Europe/Amsterdam")

    scheduler = StorageScheduler(
        asset,
        tz.localize(datetime(2015, 1, 1)),
        tz.localize(datetime(2015, 1, 2)),
        timedelta(minutes=15),
        flex_model=[
            {
                "soc-min": "0 MWh",
                "soc-max": "1 MWh",
                "state-of-charge": [
                    {
                        "start": "2015-01-01T00:00:00+01:00",
                        "end": "2015-01-01T00:00:00+01:00",
                        "value": "0.5 MWh",
                    }
                ],
            },
            {
                "sensor": sensor.id,
                "soc-at-start": "0 MWh",
                "soc-min": "0 MWh",
                "soc-max": "1 MWh",
                "power-capacity": "0.04 MW",
            },
        ],
        flex_context={
            "consumption-price": "10 EUR/MWh",
            "production-price": "5 EUR/MWh",
            "site-power-capacity": "2 MW",
        },
        return_multiple=True,
    )

    results = scheduler.compute()

    assert len(_storage_schedule_for_sensor(results, sensor)) == 96


def _evse_power_sensor(db, asset, resolution, name):
    power_sensor = Sensor(
        name=name,
        generic_asset=asset,
        event_resolution=resolution,
        unit="kW",
    )
    db.session.add(power_sensor)
    db.session.commit()
    return power_sensor


def _storage_schedule_for_sensor(results, power_sensor):
    storage_for_sensor = [
        r
        for r in results
        if r.get("name") == "storage_schedule" and r.get("sensor") is power_sensor
    ]
    assert (
        len(storage_for_sensor) == 1
    ), "expected exactly one combined storage_schedule for this sensor"
    return storage_for_sensor[0]["data"]


def test_multiple_sessions_same_sensor_accumulate_schedules(db, charge_point):
    """Two flex-model sessions on one power sensor must sum schedules (not overwrite).

    Multiple independent storage entries may share a power sensor (e.g. two EV
    sessions plugged into the same charge point connector, one after the
    other). Their device schedules must be accumulated into a single sensor
    schedule.

    Setup: two non-overlapping sessions, each needing 2 kWh at 1 kW over a 2-hour
    window. Overwrite behaviour would keep only the second session (~2 kWh total,
    zeros in the first half); correct accumulation yields ~4 kWh with power in
    both halves of the horizon.
    """
    resolution = timedelta(hours=1)
    start = pd.Timestamp("2020-01-01T00:00:00", tz="Europe/Amsterdam")
    end = start + 4 * resolution
    mid = start + 2 * resolution

    power_sensor = _evse_power_sensor(
        db, charge_point, resolution, name="connector power non-overlap"
    )

    index = initialize_index(start=start, end=end, resolution=resolution)
    # Pre-allocate capacity per session (required when sessions would otherwise
    # compete for the same charger capacity; here they are non-overlapping).
    session1_capacity = pd.Series([1.0, 1.0, 0.0, 0.0], index=index)
    session2_capacity = pd.Series([0.0, 0.0, 1.0, 1.0], index=index)

    flex_model = [
        {
            "sensor": power_sensor.id,
            "soc-at-start": "0 kWh",
            "soc-min": "0 kWh",
            "soc-max": "100 kWh",
            "soc-minima": [{"datetime": mid.isoformat(), "value": "2 kWh"}],
            "power-capacity": "1 kW",
            "consumption-capacity": series_to_ts_specs(session1_capacity, unit="kW"),
            "production-capacity": "0 kW",
        },
        {
            "sensor": power_sensor.id,
            "soc-at-start": "0 kWh",
            "soc-min": "0 kWh",
            "soc-max": "100 kWh",
            "soc-minima": [{"datetime": end.isoformat(), "value": "2 kWh"}],
            "power-capacity": "1 kW",
            "consumption-capacity": series_to_ts_specs(session2_capacity, unit="kW"),
            "production-capacity": "0 kW",
        },
    ]

    scheduler: Scheduler = StorageScheduler(
        asset_or_sensor=charge_point,
        start=start,
        end=end,
        resolution=resolution,
        flex_model=flex_model,
        flex_context={
            "consumption-price": "100 EUR/MWh",
            "production-price": "0 EUR/MWh",
            "site-power-capacity": "10 kW",
            "soc-minima-breach-price": "6000 EUR/kWh",
        },
        return_multiple=True,
    )
    results = scheduler.compute()
    schedule = _storage_schedule_for_sensor(results, power_sensor)

    # Each session charges 2 kWh at 1 kW over its half window → [1, 1, 1, 1] kW.
    np.testing.assert_allclose(schedule.values, [1.0, 1.0, 1.0, 1.0], atol=1e-3)
    # Overwrite would leave only the second session (zeros first half, ~2 kWh total).
    np.testing.assert_allclose(schedule.iloc[:2].values, [1.0, 1.0], atol=1e-3)
    np.testing.assert_allclose(schedule.iloc[2:].values, [1.0, 1.0], atol=1e-3)
    np.testing.assert_allclose(schedule.sum(), 4.0, atol=1e-3)


def test_multiple_sessions_different_connectors_preallocate_overlap_capacity(
    db, charge_point
):
    """Overlapping sessions live on different connectors and pre-split capacity.

    Companion to ``test_multiple_sessions_same_sensor_accumulate_schedules``.
    Two EV sessions cannot overlap on the same connector, so overlap is only
    meaningful across two connectors of one charge point. Each connector has
    its own power sensor. During the shared hours the available power is
    pre-allocated in each flex-model (each connector's power-capacity is
    decreased).

    Setup: session A on hours 0-3, session B on hours 1-4. Both run at 1 kW
    when alone and at 0.5 kW in the two overlapping hours. Each still needs
    2 kWh. Site capacity is left slack so the binding limits are the
    per-connector pre-split windows.
    """
    resolution = timedelta(hours=1)
    start = pd.Timestamp("2020-01-01T00:00:00", tz="Europe/Amsterdam")
    end = start + 4 * resolution

    connector_a = _evse_power_sensor(
        db, charge_point, resolution, name="connector A power"
    )
    connector_b = _evse_power_sensor(
        db, charge_point, resolution, name="connector B power"
    )

    index = initialize_index(start=start, end=end, resolution=resolution)
    # A: 1 kW, then 0.5 + 0.5 kW in the overlap, then unplugged.
    # B: unplugged, then 0.5 + 0.5 kW in the overlap, then 1 kW.
    cap_a = pd.Series([1.0, 0.5, 0.5, 0.0], index=index)
    cap_b = pd.Series([0.0, 0.5, 0.5, 1.0], index=index)

    def session_flex_model(sensor, capacity, soc_deadline):
        return {
            "sensor": sensor.id,
            "soc-at-start": "0 kWh",
            "soc-min": "0 kWh",
            "soc-max": "100 kWh",
            "soc-minima": [{"datetime": soc_deadline.isoformat(), "value": "2 kWh"}],
            "power-capacity": series_to_ts_specs(capacity, unit="kW"),
            "consumption-capacity": series_to_ts_specs(capacity, unit="kW"),
            "production-capacity": "0 kW",
        }

    scheduler: Scheduler = StorageScheduler(
        asset_or_sensor=charge_point,
        start=start,
        end=end,
        resolution=resolution,
        flex_model=[
            session_flex_model(connector_a, cap_a, start + 3 * resolution),
            session_flex_model(connector_b, cap_b, end),
        ],
        flex_context={
            "consumption-price": "100 EUR/MWh",
            "production-price": "0 EUR/MWh",
            "site-power-capacity": "10 kW",
            "soc-minima-breach-price": "6000 EUR/kWh",
        },
        return_multiple=True,
    )
    results = scheduler.compute()
    schedule_a = _storage_schedule_for_sensor(results, connector_a)
    schedule_b = _storage_schedule_for_sensor(results, connector_b)

    # Each connector follows its pre-split window, not the other's.
    np.testing.assert_allclose(schedule_a.values, [1.0, 0.5, 0.5, 0.0], atol=1e-3)
    np.testing.assert_allclose(schedule_b.values, [0.0, 0.5, 0.5, 1.0], atol=1e-3)
    # Combined draw in the overlap hours is the sum of the decreased capacities.
    np.testing.assert_allclose(
        schedule_a.values + schedule_b.values, [1.0, 1.0, 1.0, 1.0], atol=1e-3
    )
    np.testing.assert_allclose(schedule_a.sum(), 2.0, atol=1e-3)
    np.testing.assert_allclose(schedule_b.sum(), 2.0, atol=1e-3)


def _in_form(
    form: str,
    electricity_context: dict,
    *other_contexts: dict,
    top_level_context: dict | None = None,
) -> dict | list[dict]:
    """Put an electricity context (and other commodity contexts) in one of the forms of a flex-context.

    The forms are a "dict", a dict with "commodities" (what a list passed to the API becomes), or a "list".
    The dict form only has room for the electricity context,
    and only the "commodities" form has a top level next to the commodity contexts, for the top-level context (if any).
    """
    if form == "dict":
        assert not other_contexts and top_level_context is None
        return electricity_context
    contexts = [{"commodity": "electricity", **electricity_context}, *other_contexts]
    if form == "commodities":
        return {**(top_level_context or {}), "commodities": contexts}
    assert top_level_context is None
    return contexts


def _schedule_two_evs_on_a_tight_site(
    db,
    charge_point,
    soc_field: str,
    device_priorities: list[str | None],
    form: str = "dict",
    top_level_flex_context: dict | None = None,
    **flex_context,
):
    """Schedule two EVs on two connectors (1 kW each) of a site with 1.25 kW, each needing 3 kWh within 4 hours.

    Together they can only get 5 kWh, so they fall short by 1 kWh.

    :returns: The energy charged per EV (in kWh), and the costs per commitment.
    """
    resolution = timedelta(hours=1)
    start = pd.Timestamp("2020-01-01T00:00:00", tz="Europe/Amsterdam")
    end = start + 4 * resolution
    connectors = [
        _evse_power_sensor(
            db,
            charge_point,
            resolution,
            # The db fixture outlives a single test case, so each case gets its own sensors.
            name=f"fleet EV {ev} power ({soc_field}, priorities {device_priorities}, {form} form{', with top-level context' if top_level_flex_context else ''})",
        )
        for ev in ("A", "B")
    ]
    flex_model = []
    for connector, priority in zip(connectors, device_priorities):
        flex_model_d = {
            "sensor": connector.id,
            "soc-at-start": "0 kWh",
            "soc-min": "0 kWh",
            "soc-max": "100 kWh",
            soc_field: [{"datetime": end.isoformat(), "value": "3 kWh"}],
            "power-capacity": "1 kW",
            "production-capacity": "0 kW",
        }
        if priority is not None:
            flex_model_d["priority"] = priority
        flex_model.append(flex_model_d)
    scheduler: Scheduler = StorageScheduler(
        asset_or_sensor=charge_point,
        start=start,
        end=end,
        resolution=resolution,
        flex_model=flex_model,
        flex_context=_in_form(
            form,
            {
                "consumption-price": "100 EUR/MWh",
                "production-price": "0 EUR/MWh",
                "site-power-capacity": "1.25 kW",
                "soc-minima-breach-price": "1000 EUR/kWh",
                "soc-maxima-breach-price": "1000 EUR/kWh",
                **flex_context,
            },
            top_level_context=top_level_flex_context,
        ),
        return_multiple=True,
    )
    results = scheduler.compute()
    charged = [
        _storage_schedule_for_sensor(results, connector).sum()
        for connector in connectors
    ]
    costs = next(r for r in results if r.get("name") == "commitment_costs")
    return charged, costs["data"]


@pytest.mark.parametrize("form", ["dict", "commodities", "list"])
@pytest.mark.parametrize("soc_field", ["soc-minima", "soc-targets"])
@pytest.mark.parametrize(
    "priorities, expected_charged",
    [
        # The EV with the high priority gets all it needs, so the other one takes the whole shortfall.
        (["high", None], [3, 2]),
        ([None, "high"], [2, 3]),
        # Likewise, the EV with the low priority takes the whole shortfall.
        (["low", None], [2, 3]),
        # Two EVs with the same priority are both priced like that priority (one of them takes the whole shortfall, either one).
        (["high", "high"], None),
    ],
)
def test_soc_breach_priorities_decide_which_ev_falls_short(
    db, charge_point, form, soc_field, priorities, expected_charged
):
    """A priority overrides the SoC breach prices of the devices naming it, so an unavoidable shortfall lands on the EV with the lowest breach price.

    The priorities are listed in the electricity context, which is the top level of a flex-context in the dict form.
    """
    charged, costs = _schedule_two_evs_on_a_tight_site(
        db,
        charge_point,
        soc_field,
        priorities,
        form=form,
        priorities=[
            {"priority": "high", "soc-minima-breach-price": "1500 EUR/kWh"},
            {"priority": "low", "soc-minima-breach-price": "900 EUR/kWh"},
        ],
    )

    # The site is used to the full, so the EVs fall short by 1 kWh together.
    assert sum(charged) == pytest.approx(5, abs=1e-3)
    if expected_charged is not None:
        assert charged == pytest.approx(expected_charged, abs=1e-3)

    # The shortfall of 1 kWh is priced at the breach price of the EV taking it (in EUR/kWh).
    shortfall_price = {
        ("high", None): 1000,
        (None, "high"): 1000,
        ("low", None): 900,
        ("high", "high"): 1500,
    }[tuple(priorities)]
    commitment = f"any {soc_field.replace('-', ' ')}"
    assert costs[commitment] == pytest.approx(shortfall_price, abs=1e-3)


def test_soc_breach_priority_must_be_listed(db, charge_point):
    """A misspelled priority would silently fall back to the top-level breach prices, so it is rejected."""
    with pytest.raises(ValidationError, match="not listed"):
        _schedule_two_evs_on_a_tight_site(
            db,
            charge_point,
            "soc-minima",
            ["hihg", None],
            priorities=[
                {"priority": "high", "soc-minima-breach-price": "1500 EUR/kWh"}
            ],
        )


def test_soc_breach_priorities_at_the_top_level_count_for_the_listed_electricity_context(
    db, charge_point
):
    """Priorities listed at the top level describe electricity, like the other top-level fields, so they count for the listed electricity context, too.

    EV A, on the high priority, gets its 3 kWh, so EV B falls short, at the breach price of the electricity context.
    """
    charged, costs = _schedule_two_evs_on_a_tight_site(
        db,
        charge_point,
        "soc-minima",
        ["high", None],
        form="commodities",
        top_level_flex_context={
            "priorities": [
                {"priority": "high", "soc-minima-breach-price": "1500 EUR/kWh"}
            ]
        },
    )

    assert charged == pytest.approx([3, 2], abs=1e-3)
    assert costs["any soc minima"] == pytest.approx(1000, rel=1e-3)


def _schedule_two_evs(
    db,
    charge_point,
    name: str,
    flex_context,
    commodity_of_ev_b: str = "electricity",
    priority_of_ev_a: str | None = None,
    consumption_capacity: str | None = None,
    **flex_model,
):
    """Schedule two EVs on two connectors (1 kW each) of the charge point, for 4 hours.

    EV B can be given another commodity than electricity, to tell apart the commodity contexts that apply to each EV.
    EV A can be given a priority.
    Both EVs can be given a consumption capacity, below their power capacity.

    :returns: The energy charged per EV (in kWh), and the costs per commitment.
    """
    resolution = timedelta(hours=1)
    start = pd.Timestamp("2020-01-01T00:00:00", tz="Europe/Amsterdam")
    end = start + 4 * resolution
    connectors = [
        _evse_power_sensor(db, charge_point, resolution, name=f"EV {ev} ({name})")
        for ev in ("A", "B")
    ]
    scheduler: Scheduler = StorageScheduler(
        asset_or_sensor=charge_point,
        start=start,
        end=end,
        resolution=resolution,
        flex_model=[
            {
                **(
                    {"priority": priority_of_ev_a}
                    if ev == "A" and priority_of_ev_a
                    else {}
                ),
                "sensor": connector.id,
                "commodity": commodity,
                "soc-at-start": "0 kWh",
                "soc-min": "0 kWh",
                "soc-max": "100 kWh",
                "power-capacity": "1 kW",
                "production-capacity": "0 kW",
                **(
                    {"consumption-capacity": consumption_capacity}
                    if consumption_capacity
                    else {}
                ),
                **{
                    key: [{"datetime": end.isoformat(), "value": value}]
                    for key, value in flex_model.items()
                },
            }
            for ev, connector, commodity in zip(
                ("A", "B"), connectors, ("electricity", commodity_of_ev_b)
            )
        ],
        flex_context=flex_context,
        return_multiple=True,
    )
    results = scheduler.compute()
    charged = [
        _storage_schedule_for_sensor(results, connector).sum()
        for connector in connectors
    ]
    costs = next(r for r in results if r.get("name") == "commitment_costs")
    return charged, costs["data"]


@pytest.mark.parametrize(
    "passed_site_power_capacity, expected_charged",
    [
        # The passed site capacity overrides the 1 MVA stored on the charge point.
        ({"site-power-capacity": "1.25 kW"}, 5),
        # Without a passed site capacity, the stored one still applies, so only the EVs' own capacities limit them.
        ({}, 8),
    ],
)
def test_list_flex_context_takes_precedence_over_stored_flex_context(
    db, charge_point, passed_site_power_capacity, expected_charged
):
    """In a flex-context passed as a list, the electricity context's fields override those stored on the asset, like they do in a flex-context passed as a dict."""
    charged, _ = _schedule_two_evs(
        db,
        charge_point,
        name=f"passed {passed_site_power_capacity}",
        flex_context=[
            {
                "commodity": "electricity",
                # Charging pays, so the EVs charge as much as they can.
                "consumption-price": "-100 EUR/MWh",
                "production-price": "-100 EUR/MWh",
                **passed_site_power_capacity,
            }
        ],
    )
    assert sum(charged) == pytest.approx(expected_charged, abs=1e-3)


@pytest.mark.parametrize("form", ["commodities", "list"])
def test_stored_deprecated_price_sensor_is_rejected_next_to_a_listed_electricity_context(
    db, charge_point, form
):
    """A deprecated price sensor stored at the top level is rejected once the passed flex-context lists an electricity context.

    The top-level fields then count for that electricity context, which does not support the deprecated price sensors.
    Leaving the stored price sensor unused instead would silently price electricity at the smart-default price of zero.
    """
    resolution = timedelta(hours=1)
    start = pd.Timestamp("2020-01-01T00:00:00", tz="Europe/Amsterdam")
    price_sensor = Sensor(
        name=f"deprecated price sensor ({form} form)",
        generic_asset=charge_point,
        event_resolution=resolution,
        unit="EUR/MWh",
    )
    db.session.add(price_sensor)
    db.session.flush()
    connector = _evse_power_sensor(
        db, charge_point, resolution, name=f"EV (deprecated price sensor, {form} form)"
    )
    stored_flex_context = charge_point.flex_context
    charge_point.flex_context = {
        **stored_flex_context,
        "consumption-price-sensor": price_sensor.id,
    }
    try:
        scheduler = StorageScheduler(
            asset_or_sensor=charge_point,
            start=start,
            end=start + 4 * resolution,
            resolution=resolution,
            flex_model=[
                {
                    "sensor": connector.id,
                    "soc-at-start": "0 kWh",
                    "soc-max": "100 kWh",
                    "power-capacity": "1 kW",
                }
            ],
            flex_context=_in_form(form, {"site-power-capacity": "1.25 kW"}),
            return_multiple=True,
        )
        with pytest.raises(
            ValidationError, match="deprecated `consumption-price-sensor`"
        ):
            scheduler.deserialize_flex_config()
    finally:
        charge_point.flex_context = stored_flex_context


# Two EVs on a site with 1.25 kW each need 3 kWh within 4 hours, so they fall short by 1 kWh together.
TIGHT_SITE = {
    "consumption-price": "100 EUR/MWh",
    "production-price": "0 EUR/MWh",
    "site-power-capacity": "1.25 kW",
}


@pytest.mark.parametrize("constraint", ["soc-minima", "soc-targets"])
@pytest.mark.parametrize("form", ["dict", "commodities", "list"])
def test_soc_breach_price_in_a_commodity_context(db, charge_point, form, constraint):
    """A SoC breach price set in a commodity context prices the SoC constraints of that commodity's devices.

    The breach prices are set apart from the default one (1000 EUR/kWh), so that the reported costs show which price applied.
    Falling short of a target is priced with the soc-minima-breach-price, but a target only becomes soft with both breach prices.
    """
    electricity_context = {
        **TIGHT_SITE,
        "soc-minima-breach-price": "777 EUR/kWh",
        "soc-maxima-breach-price": "888 EUR/kWh",
    }
    charged, costs = _schedule_two_evs(
        db,
        charge_point,
        name=f"{constraint} breach price in the {form} form",
        flex_context=_in_form(form, electricity_context),
        **{constraint: "3 kWh"},
    )

    assert sum(charged) == pytest.approx(5, abs=1e-3)
    assert costs[f"any {constraint.replace('-', ' ')}"] == pytest.approx(777, rel=1e-3)


@pytest.mark.parametrize("form", ["dict", "commodities", "list"])
def test_default_soc_breach_price_in_a_commodity_context(db, charge_point, form):
    """A commodity context that sets no SoC breach price gets the default one, as SoC constraints are relaxed by default.

    In the list form, there is no top level that could hold the default price, so the commodity context needs its own.
    """
    charged, costs = _schedule_two_evs(
        db,
        charge_point,
        name=f"default SoC breach price in the {form} form",
        flex_context=_in_form(form, TIGHT_SITE),
        **{"soc-minima": "3 kWh"},
    )

    assert sum(charged) == pytest.approx(5, abs=1e-3)
    assert costs["any soc minima"] == pytest.approx(1000, rel=1e-3)


@pytest.mark.parametrize("relax_flag", ["relax-soc-constraints", "relax-constraints"])
@pytest.mark.parametrize("form", ["dict", "commodities", "list"])
def test_commodity_context_keeps_soc_constraints_hard(
    db, charge_point, form, relax_flag
):
    """A commodity context that turns SoC relaxation off keeps its SoC constraints hard, rather than falling back to the top-level breach price."""
    with pytest.raises(InfeasibleProblemException):
        _schedule_two_evs(
            db,
            charge_point,
            name=f"hard SoC constraints with {relax_flag} in the {form} form",
            flex_context=_in_form(form, {**TIGHT_SITE, relax_flag: False}),
            **{"soc-minima": "3 kWh"},
        )


@pytest.mark.parametrize("form", ["commodities", "list"])
def test_soc_breach_price_per_commodity(db, charge_point, form):
    """Each device's SoC constraints are priced by the context of its own commodity.

    EV A (electricity) and EV B (gas, for the sake of the test) each need 5 kWh, but can charge only 4 kWh within 4 hours,
    so each falls short by 1 kWh, at the breach price of its own commodity context.
    """
    flex_context = _in_form(
        form,
        {
            "consumption-price": "100 EUR/MWh",
            "production-price": "0 EUR/MWh",
            "soc-minima-breach-price": "777 EUR/kWh",
        },
        {
            "commodity": "gas",
            "consumption-price": "50 EUR/MWh",
            "production-price": "0 EUR/MWh",
            "soc-minima-breach-price": "333 EUR/kWh",
        },
    )
    charged, costs = _schedule_two_evs(
        db,
        charge_point,
        name=f"SoC breach price per commodity in the {form} form",
        flex_context=flex_context,
        commodity_of_ev_b="gas",
        **{"soc-minima": "5 kWh"},
    )

    assert charged == pytest.approx([4, 4], abs=1e-3)
    assert costs["any soc minima"] == pytest.approx(777 + 333, rel=1e-3)


@pytest.mark.parametrize(
    "electricity_context",
    [
        {"soc-minima-breach-price": "777 EUR/kWh"},
        {"relax-soc-constraints": False},
    ],
)
@pytest.mark.parametrize("form", ["dict", "commodities", "list"])
def test_soc_breach_price_of_a_commodity_without_a_context(
    db, charge_point, form, electricity_context
):
    """A device of a commodity without a context of its own relaxes its constraints as a bare commodity context does by default.

    EV B (steam, for the sake of the test) has no steam context, so steam is an internal node without a grid connection.
    With no other steam device to balance it, EV B cannot charge, and falls short of its 3 kWh at the default SoC breach price,
    rather than at the breach price or under the relax flags of electricity.
    """
    charged, costs = _schedule_two_evs(
        db,
        charge_point,
        name=f"SoC breach price without a context, given {electricity_context} in the {form} form",
        flex_context=_in_form(
            form,
            {
                "consumption-price": "100 EUR/MWh",
                "production-price": "0 EUR/MWh",
                **electricity_context,
            },
        ),
        commodity_of_ev_b="steam",
        **{"soc-minima": "3 kWh"},
    )

    assert charged == pytest.approx([3, 0], abs=1e-3)
    assert costs["any soc minima"] == pytest.approx(1000 * 3, rel=1e-3)


@pytest.mark.parametrize(
    "deadline_of_ev_b, charged_by_ev_a",
    [
        # EV B takes 1 kW for 3 hours, leaving EV A 0.25 kW, and then 1 kW in the last hour.
        ("03:00", 1.75),
        # EV B's off-tick deadline is projected onto the end of its hour.
        ("03:30", 2),
    ],
)
def test_soc_breach_priority_with_soc_relaxation_off(
    db, charge_point, deadline_of_ev_b, charged_by_ev_a
):
    """A priority's breach price softens the SoC constraints of its devices, even with relax-soc-constraints off.

    Off-tick SoC constraints (EV B's at 03:30, with an hourly resolution) used to make the scheduler soften only the SoC constraints of the devices that have them,
    as long as it did not count a priority's breach price as the user asking to soften SoC constraints.
    Two EVs on a site with 1.25 kW each need 3 kWh, so EV A, on the low priority, falls short.
    """
    resolution = timedelta(hours=1)
    start = pd.Timestamp("2020-01-01T00:00:00", tz="Europe/Amsterdam")
    end = start + 4 * resolution
    connectors = [
        _evse_power_sensor(
            db,
            charge_point,
            resolution,
            name=f"EV {ev} power (low priority, SoC relaxation off, EV B's deadline at {deadline_of_ev_b})",
        )
        for ev in ("A", "B")
    ]
    deadlines = [
        end,
        pd.Timestamp(f"2020-01-01T{deadline_of_ev_b}:00", tz="Europe/Amsterdam"),
    ]
    flex_model = [
        {
            "sensor": connector.id,
            "soc-at-start": "0 kWh",
            "soc-min": "0 kWh",
            "soc-max": "100 kWh",
            "soc-minima": [{"datetime": deadline.isoformat(), "value": "3 kWh"}],
            "power-capacity": "1 kW",
            "production-capacity": "0 kW",
        }
        for connector, deadline in zip(connectors, deadlines)
    ]
    flex_model[0]["priority"] = "low"
    scheduler: Scheduler = StorageScheduler(
        asset_or_sensor=charge_point,
        start=start,
        end=end,
        resolution=resolution,
        flex_model=flex_model,
        flex_context={
            **TIGHT_SITE,
            "relax-soc-constraints": False,
            "priorities": [
                {"priority": "low", "soc-minima-breach-price": "900 EUR/kWh"}
            ],
        },
        return_multiple=True,
    )
    results = scheduler.compute()
    charged = [
        _storage_schedule_for_sensor(results, connector).sum()
        for connector in connectors
    ]
    costs = next(r for r in results if r.get("name") == "commitment_costs")["data"]

    assert charged == pytest.approx([charged_by_ev_a, 3], abs=1e-3)
    assert costs["any soc minima"] == pytest.approx(
        900 * (3 - charged_by_ev_a), rel=1e-3
    )


@pytest.mark.parametrize("form", ["dict", "commodities", "list"])
def test_soc_breach_priority_with_one_price_in_a_context_without_prices(
    db, charge_point, form
):
    """A priority may set only the soc-minima-breach-price, in a context that sets no breach prices itself.

    The soc-maxima-breach-price then falls back to the default one, so that the soc-targets of the priority's devices are soft, too.
    Two EVs on a site with 1.25 kW each need 3 kWh, so EV A, on the low priority, falls short by 1 kWh.
    """
    charged, costs = _schedule_two_evs(
        db,
        charge_point,
        name=f"low priority with one price, in a context without prices, in the {form} form",
        flex_context=_in_form(
            form,
            {
                **TIGHT_SITE,
                "priorities": [
                    {"priority": "low", "soc-minima-breach-price": "900 EUR/kWh"}
                ],
            },
        ),
        priority_of_ev_a="low",
        **{"soc-targets": "3 kWh"},
    )

    assert charged == pytest.approx([2, 3], abs=1e-3)
    assert costs["any soc targets"] == pytest.approx(900, rel=1e-3)


# Two EVs that must each get 3 kWh within 4 hours, at 1 kW at most, which takes 6 kWh together.
HARD_SOC_CONSTRAINTS = {
    "consumption-price": "100 EUR/MWh",
    "production-price": "0 EUR/MWh",
    "relax-soc-constraints": False,
}


@pytest.mark.parametrize(
    "breach_price, expected_cost",
    [
        # The default site capacity breach price
        ({}, 10000 * 0.25),
        ({"site-consumption-breach-price": "5000 EUR/kW"}, 5000 * 0.25),
    ],
)
@pytest.mark.parametrize("form", ["dict", "commodities", "list"])
def test_site_capacity_breach_price_in_a_commodity_context(
    db, charge_point, form, breach_price, expected_cost
):
    """A commodity context relaxes its own site capacity, with its own breach price or the default one.

    The site allows only 1.25 kW (5 kWh within 4 hours), so it must be breached by 0.25 kW.
    """
    electricity_context = {
        **HARD_SOC_CONSTRAINTS,
        "site-consumption-capacity": "1.25 kW",
        **breach_price,
    }
    charged, costs = _schedule_two_evs(
        db,
        charge_point,
        name=f"site breach price {breach_price} in the {form} form",
        flex_context=_in_form(form, electricity_context),
        **{"soc-minima": "3 kWh"},
    )

    assert charged == pytest.approx([3, 3], abs=1e-3)
    assert costs["electricity any consumption breach"] == pytest.approx(
        expected_cost, rel=1e-3
    )


@pytest.mark.parametrize("form", ["commodities", "list"])
def test_default_site_capacity_breach_price_for_another_commodity(
    db, charge_point, form
):
    """The gas context gets the default breach price for its site capacity, which only allows 0.5 kW for gas EV B.

    Spreading its 3 kWh over 4 hours, EV B breaches the site capacity by 0.25 kW.
    """
    flex_context = _in_form(
        form,
        HARD_SOC_CONSTRAINTS,
        {
            "commodity": "gas",
            **HARD_SOC_CONSTRAINTS,
            "site-consumption-capacity": "0.5 kW",
        },
    )
    charged, costs = _schedule_two_evs(
        db,
        charge_point,
        name=f"default gas site breach price in the {form} form",
        flex_context=flex_context,
        commodity_of_ev_b="gas",
        **{"soc-minima": "3 kWh"},
    )

    assert charged == pytest.approx([3, 3], abs=1e-3)
    assert costs["gas any consumption breach"] == pytest.approx(10000 * 0.25, rel=1e-3)


@pytest.mark.parametrize(
    "relaxation",
    [
        {"consumption-breach-price": "100 EUR/kW"},
        # The default device capacity breach price is 100 EUR/kW, too.
        {"relax-capacity-constraints": True},
    ],
)
@pytest.mark.parametrize("form", ["dict", "commodities", "list"])
def test_device_capacity_breach_price_in_a_commodity_context(
    db, charge_point, form, relaxation
):
    """A commodity context relaxes the capacities of its own devices.

    Each EV may consume only 0.5 kW (2 kWh within 4 hours), so each must breach its consumption capacity by 0.25 kW.
    """
    charged, costs = _schedule_two_evs(
        db,
        charge_point,
        name=f"device breach price {relaxation} in the {form} form",
        flex_context=_in_form(form, {**HARD_SOC_CONSTRAINTS, **relaxation}),
        consumption_capacity="0.5 kW",
        **{"soc-minima": "3 kWh"},
    )

    assert charged == pytest.approx([3, 3], abs=1e-3)
    for device in (0, 1):
        assert costs[f"any consumption breach device {device}"] == pytest.approx(
            100 * 0.25, rel=1e-3
        )


@pytest.mark.parametrize("form", ["commodities", "list"])
def test_device_capacity_breach_price_per_commodity(db, charge_point, form):
    """Only the gas context relaxes device capacities, so only gas EV B gets its 3 kWh, while electricity EV A falls short of its (soft) SoC minimum."""
    flex_context = _in_form(
        form,
        {"consumption-price": "100 EUR/MWh", "production-price": "0 EUR/MWh"},
        {
            "commodity": "gas",
            **HARD_SOC_CONSTRAINTS,
            "consumption-breach-price": "100 EUR/kW",
        },
    )
    charged, _ = _schedule_two_evs(
        db,
        charge_point,
        name=f"device breach price per commodity in the {form} form",
        flex_context=flex_context,
        commodity_of_ev_b="gas",
        consumption_capacity="0.5 kW",
        **{"soc-minima": "3 kWh"},
    )

    assert charged == pytest.approx([2, 3], abs=1e-3)


@pytest.mark.parametrize(
    "top_level, electricity_context, expected_cost",
    [
        (
            {"site-consumption-breach-price": "5000 EUR/kW"},
            {"site-consumption-capacity": "1.25 kW"},
            5000 * 0.25,
        ),
        (
            {"site-consumption-capacity": "1.25 kW"},
            {},
            10000 * 0.25,
        ),
    ],
)
def test_top_level_fields_count_for_the_listed_electricity_context(
    db, charge_point, top_level, electricity_context, expected_cost
):
    """The top-level fields of a flex-context describe electricity, also when it lists an electricity context."""
    charged, costs = _schedule_two_evs(
        db,
        charge_point,
        name=f"top-level {top_level} next to a listed electricity context",
        flex_context={
            **top_level,
            "commodities": [
                {
                    "commodity": "electricity",
                    **HARD_SOC_CONSTRAINTS,
                    **electricity_context,
                },
            ],
        },
        **{"soc-minima": "3 kWh"},
    )

    assert charged == pytest.approx([3, 3], abs=1e-3)
    assert costs["electricity any consumption breach"] == pytest.approx(
        expected_cost, rel=1e-3
    )


def test_energy_scheduled_per_calendar_day():
    """Power scheduled per hour turns into the energy per day by the length of the day that each hour falls in."""
    sensor = SimpleNamespace(
        event_resolution=NominalDuration(days=1), timezone="Europe/Amsterdam"
    )
    schedule = pd.Series(
        1.0,
        index=pd.date_range("2026-03-28T23:00Z", "2026-03-30T22:00Z", freq="1h"),
    )
    hours = duration_of_events_around(schedule, sensor) / pd.Timedelta(hours=1)
    # From midnight to midnight: the day the clocks go forward, and the next one
    assert hours.tolist() == [23] * 23 + [24] * 25
    sensor.event_resolution = timedelta(hours=24)
    assert duration_of_events_around(schedule, sensor) == timedelta(hours=24)
