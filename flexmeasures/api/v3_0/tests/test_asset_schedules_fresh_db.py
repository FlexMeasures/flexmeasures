from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from flask import url_for
import pytest
from isodate import parse_datetime, parse_duration

from numpy.testing import assert_almost_equal
import pandas as pd
from rq.job import Job, JobStatus

from flexmeasures import Sensor
from flexmeasures.api.v3_0.tests.utils import message_for_trigger_schedule
from flexmeasures.data.models.planning.exceptions import InfeasibleProblemException
from flexmeasures.data.models.planning.tests.utils import check_constraints
from flexmeasures.data.models.planning.utils import evaluate_curve
from flexmeasures.data.models.generic_assets import GenericAsset
from flexmeasures.data.models.time_series import TimedBelief
from flexmeasures.utils.job_utils import work_on_rq
from flexmeasures.data.services.scheduling import (
    handle_scheduling_exception,
    get_data_source_for_job,
)
from flexmeasures.data.models.planning.storage import StorageScheduler
from flexmeasures.data.services.utils import sort_jobs
from flexmeasures.utils.unit_utils import ur


@pytest.mark.parametrize(
    "message_without_targets, message_with_targets, asset_name",
    [
        (
            message_for_trigger_schedule(resolution="PT30M"),
            message_for_trigger_schedule(resolution="PT30M", with_targets=True),
            "Test battery",
        ),
    ],
)
@pytest.mark.parametrize("sequential", [True, False])
@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_asset_trigger_and_get_schedule(
    app,
    add_market_prices_fresh_db,
    setup_roles_users_fresh_db,
    add_charging_station_assets_fresh_db,
    keep_scheduling_queue_empty,
    message_without_targets,
    message_with_targets,
    asset_name,
    sequential,
    requesting_user,
):  # noqa: C901
    # Include the price sensor and site-power-capacity in the flex-context explicitly, to test deserialization
    price_sensor_id = add_market_prices_fresh_db["epex_da"].id
    message_without_targets["flex-context"] = {
        "consumption-price": {"sensor": price_sensor_id},
        "production-price": {"sensor": price_sensor_id},
        "site-power-capacity": "1 TW",  # should be big enough to avoid any infeasibilities
    }

    # Set up flex-model for CP 1
    CP_1_flex_model = message_without_targets["flex-model"].copy()
    bidirectional_charging_station = add_charging_station_assets_fresh_db[
        "Test charging station (bidirectional)"
    ]
    sensor_1 = bidirectional_charging_station.sensors[0]
    assert sensor_1.name == "power", "expecting to schedule a power sensor"

    # Set up flex-model for CP 2
    charging_station = add_charging_station_assets_fresh_db["Test charging station"]
    CP_2_flex_model = message_with_targets["flex-model"].copy()
    sensor_2 = charging_station.sensors[0]
    assert sensor_2.name == "power", "expecting to schedule a power sensor"

    uni_soc_sensor = add_charging_station_assets_fresh_db["uni-soc"]
    bi_soc_sensor = add_charging_station_assets_fresh_db["bi-soc"]
    CP_1_flex_model["state-of-charge"] = {"sensor": bi_soc_sensor.id}
    CP_2_flex_model["state-of-charge"] = {"sensor": uni_soc_sensor.id}

    # Convert the two flex-models to a single multi-asset flex-model
    CP_1_flex_model["sensor"] = sensor_1.id
    CP_2_flex_model["sensor"] = sensor_2.id
    message = message_without_targets.copy()
    message["flex-model"] = [
        CP_1_flex_model,
        CP_2_flex_model,
    ]
    message["sequential"] = sequential

    # trigger a schedule through the /assets/<id>/schedules/trigger [POST] api endpoint
    assert len(app.queues["scheduling"]) == 0
    with app.test_client() as client:
        print(message)
        print(message["flex-model"])
        trigger_schedule_response = client.post(
            url_for(
                "AssetAPI:trigger_schedule", id=sensor_1.generic_asset.parent_asset.id
            ),
            json=message,
        )
        print("Server responded with:\n%s" % trigger_schedule_response.json)
        assert trigger_schedule_response.status_code == 202
        assert (
            trigger_schedule_response.json["job"]
            == trigger_schedule_response.json["schedule"]
        )
        job_id = trigger_schedule_response.json["schedule"]

    # look for scheduling jobs in queue
    scheduled_jobs = app.queues["scheduling"].jobs
    deferred_job_ids = app.queues["scheduling"].deferred_job_registry.get_job_ids()
    deferred_jobs = sort_jobs(app.queues["scheduling"], deferred_job_ids)

    assert len(scheduled_jobs) == 1, "one scheduling job should be queued"
    if sequential:
        assert len(deferred_jobs) == len(
            message["flex-model"]
        ), "a scheduling job should be made for each sensor flex model (1 was already queued, but there is also 1 wrap-up job that should be triggered when the last scheduling job is done"
        done_job_id = deferred_jobs[-1].id
    else:
        assert (
            len(deferred_jobs) == 0
        ), "the whole scheduling job is handled as a single job (simultaneous scheduling)"
        done_job_id = scheduled_jobs[0].id
    scheduling_job = scheduled_jobs[0]
    assert all(
        job.meta["trigger"] == {"origin": "API"}
        for job in [*scheduled_jobs, *deferred_jobs]
    )

    print(scheduling_job.kwargs)
    if sequential:
        assert (
            scheduling_job.kwargs["asset_or_sensor"]["id"] == sensor_1.id
        ), "first queued job is for scheduling the first sensor"
    else:
        assert (
            scheduling_job.kwargs["asset_or_sensor"]["id"]
            == sensor_1.generic_asset.parent_asset.id
        ), "first queued job is the one for the top-level asset"
    assert scheduling_job.kwargs["start"] == parse_datetime(message["start"])
    assert scheduling_job.kwargs["resolution"] == parse_duration(message["resolution"])
    assert done_job_id == job_id

    assert_polling_returned_job_id_says_to_wait(
        client, job_id, sensor_1.id, sequential, deferred_jobs
    )

    # process the scheduling queue
    work_on_rq(app.queues["scheduling"], exc_handler=handle_scheduling_exception)
    assert (
        Job.fetch(job_id, connection=app.queues["scheduling"].connection).is_finished
        is True
    )

    # Derive some expectations from the POSTed message
    resolution = sensor_1.event_resolution
    expected_length_of_schedule = parse_duration(message["duration"]) / resolution

    # check results are in the database

    # First, make sure the scheduler data source is now there
    scheduling_job.refresh()  # catch meta info that was added on this very instance
    scheduler_source = get_data_source_for_job(scheduling_job)
    assert scheduler_source is not None

    def compute_expected_length(
        message: dict, sensors: list[Sensor], sequential: bool
    ) -> list[int]:
        """We expect a longer schedule if the targets exceeds the original duration in the trigger.

        If the planning happens sequentially, individual schedules may be extended to accommodate for far-away targets.
        If the planning happens jointly, we expect all schedules to be extended.
        """
        expected_durations = [pd.Timedelta(message["duration"])] * len(sensors)
        for d, (sensor, flex_model) in enumerate(zip(sensors, message["flex-model"])):
            assert (
                flex_model["sensor"] == sensor.id
            ), "make sure we are dealing with the assumed sensor"
            if "soc-targets" in flex_model:
                for t in flex_model["soc-targets"]:
                    duration = pd.Timestamp(t["datetime"]) - pd.Timestamp(
                        message["start"]
                    )
                    if duration > expected_durations[d]:
                        if sequential:
                            expected_durations[d] = duration
                        else:
                            expected_durations = [duration] * len(sensors)

        # Convert duration to number of steps in the sensor's resolution
        expected_lengths = [
            expected_durations[d] / sensor.event_resolution
            for d, sensor in enumerate(sensors)
        ]

        return expected_lengths

    sensors = [sensor_1, sensor_2]
    soc_sensors = [bi_soc_sensor, uni_soc_sensor]
    expected_length_of_schedule = compute_expected_length(message, sensors, sequential)

    # The 72nd and 73rd quarter-hours make up the first half-hour within the cheapest hour.
    # That's when we expect all charging for the uni-directional CP.
    expected_uni_schedule = [0] * 188
    expected_uni_schedule[72] = 0.026824
    expected_uni_schedule[73] = 0.026824

    # Each device's own scheduling job (one job for all devices, if not sequential)
    device_job_ids = (
        [scheduling_job.id, deferred_jobs[0].id]
        if sequential
        else [scheduling_job.id] * 2
    )

    # try to retrieve the schedule for each sensor through the /sensors/<id>/schedules/<job_id> [GET] api endpoint
    for d, (sensor, soc_sensor, flex_model) in enumerate(
        zip(sensors, soc_sensors, message["flex-model"])
    ):

        # Fetch power schedule
        sensor_id = flex_model["sensor"]
        get_schedule_response = client.get(
            url_for("SensorAPI:get_schedule", id=sensor_id, uuid=scheduling_job.id),
            query_string={"duration": "PT48H"},
        )
        print("Server responded with:\n%s" % get_schedule_response.json)
        assert get_schedule_response.status_code == 200
        assert (
            get_schedule_response.json["unit"] == "MW"
        ), "by default, the schedules are expected in the sensor unit"
        # assert get_schedule_response.json["type"] == "GetDeviceMessageResponse"
        power_schedule = get_schedule_response.json["values"]
        assert len(power_schedule) == expected_length_of_schedule[d]
        assert_same_schedule_for_returned_job_id(
            client, job_id, sensor_id, get_schedule_response, device_job_ids[d]
        )

        check_constraints(
            sensor=sensor,
            schedule=pd.Series(
                data=power_schedule,
                index=pd.date_range(
                    start=get_schedule_response.json["start"],
                    periods=len(power_schedule),
                    freq=sensor.event_resolution,
                ),
            ),
            soc_at_start=flex_model["soc-at-start"],
            soc_min=flex_model["soc-min"],
            soc_max=flex_model["soc-max"],
            roundtrip_efficiency=ur.Quantity(flex_model["roundtrip-efficiency"])
            .to("dimensionless")
            .magnitude,
            storage_efficiency=ur.Quantity(flex_model["storage-efficiency"])
            .to("dimensionless")
            .magnitude,
        )

        # Fetch SoC schedule
        get_schedule_response = client.get(
            url_for("SensorAPI:get_schedule", id=soc_sensor.id, uuid=scheduling_job.id),
            query_string={"duration": "PT48H"},
        )
        print("Server responded with:\n%s" % get_schedule_response.json)
        assert get_schedule_response.status_code == 200
        assert (
            get_schedule_response.json["unit"] == "MWh"
        ), "by default, the schedules are expected in the sensor unit"
        soc_schedule = get_schedule_response.json["values"]
        assert_same_schedule_for_returned_job_id(
            client, job_id, soc_sensor.id, get_schedule_response
        )
        assert (
            len(soc_schedule)
            == expected_length_of_schedule[d]
            * (sensor.event_resolution / parse_duration(message["resolution"]))
            + 1  # +1 because the SoC schedule is end-inclusive
        )
        assert soc_schedule[0] * 1000 == flex_model["soc-at-start"]

        # Check for cycling and final state
        if sensor_id == sensor_1.id:
            # We expect cycling fully for the bi-directional Charge Point
            assert any(
                [s == flex_model["soc-min"] / 1000 for s in soc_schedule]
            ), "we should reach soc-min at least once, because we expect at least one full cycle"
            assert any(
                [s == flex_model["soc-max"] / 1000 for s in soc_schedule]
            ), "we should reach soc-max at least once, because we expect at least one full cycle"
            # Planned by itself, its schedule ends before a day with much higher prices, so we expect it to end full.
            # Planned jointly, its schedule is extended until just before hours with negative prices, so we expect it to end empty.
            expected_final_soc = flex_model["soc-max" if sequential else "soc-min"]
            assert soc_schedule[-1] * 1000 == expected_final_soc
        else:
            # We expect no cycling for the uni-directional Charge Point
            s = pd.Series(soc_schedule)
            soc_as_percentage_of_previous_soc = 1 + s.diff() / s
            assert (
                soc_as_percentage_of_previous_soc.min()
                <= ur.Quantity(flex_model["storage-efficiency"]).to("").magnitude
            ), "all downwards SoC should be attributable to storage losses"
            assert (
                soc_schedule[-1] * 1000 == flex_model["soc-targets"][0]["value"]
            ), "we should end on target"

        prices = add_market_prices_fresh_db["epex_da"].search_beliefs(
            event_starts_after=message["start"],
            event_ends_before=pd.Timestamp(message["start"])
            + pd.Timedelta(message["duration"]),
        )
        cheapest_hour = prices.values.argmin()
        if sequential and sensor_id == sensor_2.id:
            assert (
                sum(power_schedule[cheapest_hour * 4 : (cheapest_hour + 1) * 4]) > 0
            ), "we expect to charge in the cheapest hour"
            assert_almost_equal(power_schedule, expected_uni_schedule)
        elif not sequential and sensor_id == sensor_2.id:
            assert (
                sum(power_schedule[cheapest_hour * 4 : (cheapest_hour + 1) * 4]) > 0
            ), "we expect to charge in the cheapest hour"
            assert_almost_equal(power_schedule, expected_uni_schedule)

    assert_unknown_schedule_once_device_jobs_expired(
        app, client, job_id, sensor_1.id, device_job_ids, sequential
    )


def assert_polling_returned_job_id_says_to_wait(
    client, job_id: str, sensor_id: int, sequential: bool, deferred_jobs: list[Job]
):
    """Polling the returned job id before the queue is processed tells the client to wait.

    For a sequential schedule, the job wrapping up the chain waits for the last device's job.
    """
    get_schedule_response = client.get(
        url_for("SensorAPI:get_schedule", id=sensor_id, uuid=job_id),
        query_string={"duration": "PT48H"},
    )
    print("Server responded with:\n%s" % get_schedule_response.json)
    assert get_schedule_response.status_code == 202
    if sequential:
        assert get_schedule_response.json["status"] == "DEFERRED"
        assert deferred_jobs[-2].id in get_schedule_response.json["message"]
    else:
        assert get_schedule_response.json["status"] == "QUEUED"


def assert_same_schedule_for_returned_job_id(
    client, job_id: str, sensor_id: int, response, device_job_id: str | None = None
):
    """The job id the trigger endpoint returned serves the same schedule as the device's own scheduling job.

    For a sequential schedule, the returned id is that of the job wrapping up the chain, which computes no schedule itself.
    The scheduler info may differ, as it comes from the job of the sensor's own device, rather than from the chain's first job.
    Given that device's job id, the whole response should match the one for that id.
    """
    response_for_returned_job_id = client.get(
        url_for("SensorAPI:get_schedule", id=sensor_id, uuid=job_id),
        query_string={"duration": "PT48H"},
    )
    print("Server responded with:\n%s" % response_for_returned_job_id.json)
    assert response_for_returned_job_id.status_code == 200
    assert {
        k: v
        for k, v in response_for_returned_job_id.json.items()
        if k != "scheduler_info"
    } == {k: v for k, v in response.json.items() if k != "scheduler_info"}
    if device_job_id is not None:
        response_for_device_job_id = client.get(
            url_for("SensorAPI:get_schedule", id=sensor_id, uuid=device_job_id),
            query_string={"duration": "PT48H"},
        )
        assert response_for_returned_job_id.json == response_for_device_job_id.json


def assert_unknown_schedule_once_device_jobs_expired(
    app,
    client,
    job_id: str,
    sensor_id: int,
    device_job_ids: list[str],
    sequential: bool,
):
    """Once the device jobs have expired, the job wrapping up a sequential schedule's chain has no schedule to point to."""
    if not sequential:
        return
    for device_job_id in device_job_ids:
        Job.fetch(
            device_job_id, connection=app.queues["scheduling"].connection
        ).delete()
    get_schedule_response = client.get(
        url_for("SensorAPI:get_schedule", id=sensor_id, uuid=job_id),
        query_string={"duration": "PT48H"},
    )
    print("Server responded with:\n%s" % get_schedule_response.json)
    assert get_schedule_response.status_code == 400
    assert get_schedule_response.json["status"] == "UNKNOWN_SCHEDULE"
    assert "no longer available" in get_schedule_response.json["message"]


@pytest.mark.parametrize("define_production_sensor", [True, False])
@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_asset_trigger_and_get_aggregate_schedule(
    app,
    fresh_db,
    add_market_prices_fresh_db,
    setup_roles_users_fresh_db,
    add_charging_station_assets_fresh_db,
    keep_scheduling_queue_empty,
    requesting_user,
    define_production_sensor,
):
    """Test that aggregate-consumption and aggregate-production flex-context fields get filled with data.

    This test verifies:
    1. Aggregate-consumption sensor receives the aggregate consumption schedule with correct sign.
    2. Aggregate-production sensor, when one is defined, receives the aggregate production schedule with correct sign.
    3. The data source is correctly set to the scheduler.
    4. The sign convention is the one implied by each field name, and is recorded on the sensor through its ``consumption_is_positive`` attribute.

    The two parametrizations cover both documented cases:
    with an aggregate-production sensor defined, the aggregate-consumption sensor only records the non-negative part of the aggregate schedule;
    without one, it records the full aggregate schedule.
    """
    # Set up charging hub with aggregate sensors
    bidirectional_charging_station = add_charging_station_assets_fresh_db[
        "Test charging station (bidirectional)"
    ]
    charging_hub = bidirectional_charging_station.parent_asset

    # Create aggregate consumption and production sensors on the hub
    aggregate_consumption_sensor = Sensor(
        name="aggregate-consumption",
        generic_asset=charging_hub,
        unit="MW",
        event_resolution=pd.Timedelta(minutes=15),
    )
    fresh_db.session.add(aggregate_consumption_sensor)
    if define_production_sensor:
        aggregate_production_sensor = Sensor(
            name="aggregate-production",
            generic_asset=charging_hub,
            unit="MW",
            event_resolution=pd.Timedelta(minutes=15),
        )
        fresh_db.session.add(aggregate_production_sensor)
    fresh_db.session.flush()

    # Set up price sensor
    price_sensor_id = add_market_prices_fresh_db["epex_da"].id

    # Create flex-model with both charging stations
    bidirectional_charging_station = add_charging_station_assets_fresh_db[
        "Test charging station (bidirectional)"
    ]
    charging_station = add_charging_station_assets_fresh_db["Test charging station"]

    sensor_1 = bidirectional_charging_station.sensors[0]
    sensor_2 = charging_station.sensors[0]
    bi_soc_sensor = add_charging_station_assets_fresh_db["bi-soc"]
    uni_soc_sensor = add_charging_station_assets_fresh_db["uni-soc"]

    # Build the message with aggregate sensors in flex-context
    message = message_for_trigger_schedule(resolution="PT30M")
    message["flex-context"] = {
        "consumption-price": {"sensor": price_sensor_id},
        "production-price": {"sensor": price_sensor_id},
        "site-power-capacity": "1 TW",
        "aggregate-consumption": {"sensor": aggregate_consumption_sensor.id},
    }
    if define_production_sensor:
        message["flex-context"]["aggregate-production"] = {
            "sensor": aggregate_production_sensor.id
        }

    # Set up flex-models for both charging stations
    CP_1_flex_model = message["flex-model"].copy()
    CP_1_flex_model["state-of-charge"] = {"sensor": bi_soc_sensor.id}
    CP_1_flex_model["sensor"] = sensor_1.id

    CP_2_flex_model = message["flex-model"].copy()
    CP_2_flex_model["state-of-charge"] = {"sensor": uni_soc_sensor.id}
    CP_2_flex_model["sensor"] = sensor_2.id

    message["flex-model"] = [CP_1_flex_model, CP_2_flex_model]

    # Trigger the schedule
    assert len(app.queues["scheduling"]) == 0
    with app.test_client() as client:
        trigger_response = client.post(
            url_for("AssetAPI:trigger_schedule", id=charging_hub.id),
            json=message,
        )
        assert trigger_response.status_code == 202
        job_id = trigger_response.json["schedule"]

    # Process the scheduling queue
    scheduled_jobs = app.queues["scheduling"].jobs
    scheduling_job = scheduled_jobs[0]
    work_on_rq(app.queues["scheduling"], exc_handler=handle_scheduling_exception)
    assert (
        Job.fetch(job_id, connection=app.queues["scheduling"].connection).is_finished
        is True
    )

    # Verify scheduler data source was created
    scheduling_job.refresh()
    scheduler_source = get_data_source_for_job(scheduling_job)
    assert scheduler_source is not None

    # The sign convention implied by each field name is recorded on the sensor itself,
    # so that the aggregate schedule is saved (and read back) with that convention.
    assert (
        aggregate_consumption_sensor.get_attribute("consumption_is_positive") is True
    ), "the aggregate-consumption sensor should be marked as recording consumption as positive values"
    if define_production_sensor:
        assert (
            aggregate_production_sensor.get_attribute("consumption_is_positive")
            is False
        ), "the aggregate-production sensor should be marked as recording production as positive values"

    # Verify aggregate-consumption sensor got filled with data
    consumption_beliefs = (
        TimedBelief.query.filter(
            TimedBelief.sensor_id == aggregate_consumption_sensor.id
        )
        .filter(TimedBelief.source_id == scheduler_source.id)
        .all()
    )
    assert len(consumption_beliefs) > 0, "aggregate-consumption sensor should have data"

    # The aggregate-consumption sensor stores consumption as positive values
    consumption_schedule = pd.Series(
        [v.event_value for v in consumption_beliefs],
        index=pd.DatetimeIndex([v.event_start for v in consumption_beliefs]),
    )

    # Verify sign conventions: charging the stations shows up as positive consumption
    assert (
        consumption_schedule > 0
    ).any(), "consumption schedule should have some positive values"

    if not define_production_sensor:
        # Without an aggregate-production sensor, the consumption sensor records the full aggregate schedule,
        # so it should match the sum of the scheduled device power flows.
        # Those are stored on the device power sensors in the default production-positive convention,
        # hence the sign flip.
        device_schedule = None
        for device_sensor in (sensor_1, sensor_2):
            device_beliefs = (
                TimedBelief.query.filter(TimedBelief.sensor_id == device_sensor.id)
                .filter(TimedBelief.source_id == scheduler_source.id)
                .all()
            )
            series = -pd.Series(
                [v.event_value for v in device_beliefs],
                index=pd.DatetimeIndex([v.event_start for v in device_beliefs]),
            ).sort_index()
            device_schedule = (
                series if device_schedule is None else device_schedule + series
            )
        # Each schedule is rounded to its own sensor's precision before being saved,
        # so the aggregate and the sum of the device schedules can differ in the last decimal.
        assert_almost_equal(
            consumption_schedule.sort_index().values, device_schedule.values, decimal=5
        )
        assert (
            consumption_schedule < 0
        ).any(), "the full aggregate schedule should go negative while the site is net-producing"

    if define_production_sensor:
        # Only the non-negative part of the aggregate schedule lands on the consumption sensor
        assert (
            consumption_schedule >= 0
        ).all(), "consumption schedule should have non-negative values when an aggregate-production sensor takes the production part"

        # Verify aggregate-production sensor got filled with data
        production_beliefs = (
            TimedBelief.query.filter(
                TimedBelief.sensor_id == aggregate_production_sensor.id
            )
            .filter(TimedBelief.source_id == scheduler_source.id)
            .all()
        )
        assert (
            len(production_beliefs) > 0
        ), "aggregate-production sensor should have data"

        # The aggregate-production sensor stores production as positive values
        production_schedule = pd.Series(
            [v.event_value for v in production_beliefs],
            index=pd.DatetimeIndex([v.event_start for v in production_beliefs]),
        )

        # For a test with charging, we might not have discharge, so production could be all zeros
        # But we still verify the schedule structure is correct
        assert (
            production_schedule >= 0
        ).all(), "production schedule should have non-negative values (production flows are positive)"


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_asset_trigger_with_multi_commodity_flex_context(
    app,
    fresh_db,
    add_market_prices_fresh_db,
    setup_roles_users_fresh_db,
    add_charging_station_assets_fresh_db,
    keep_scheduling_queue_empty,
    requesting_user,
):
    """Test aggregate sensors with multi-commodity flex-context (electricity and heat).

    This test verifies that:
    1. Multi-commodity flex-context (list format) works correctly
    2. Each commodity has its own aggregate sensors
    3. Devices with different commodities are scheduled together
    4. Aggregate sensors correctly sum their respective commodity's power flows
    """
    from flexmeasures.data.models.generic_assets import GenericAssetType

    # Set up charging hub
    bidirectional_cs = add_charging_station_assets_fresh_db[
        "Test charging station (bidirectional)"
    ]
    charging_hub = bidirectional_cs.parent_asset

    # Create a heat device (boiler) as a sibling to the charging stations
    boiler_asset_type = GenericAssetType(name="boiler")
    fresh_db.session.add(boiler_asset_type)
    fresh_db.session.flush()

    boiler = GenericAsset(
        name="Test boiler",
        owner=charging_hub.owner,
        generic_asset_type=boiler_asset_type,
        parent_asset=charging_hub,
        latitude=10,
        longitude=100,
        attributes=dict(
            is_consumer=True,
            is_producer=False,
            can_shift=True,
        ),
    )
    boiler_power_sensor = Sensor(
        name="power",
        generic_asset=boiler,
        unit="MW",
        event_resolution=pd.Timedelta(minutes=15),
    )
    boiler_soc_sensor = Sensor(
        name="heat-soc",
        generic_asset=boiler,
        unit="MWh",
        event_resolution=pd.Timedelta(minutes=0),
    )
    fresh_db.session.add(boiler)
    fresh_db.session.add(boiler_power_sensor)
    fresh_db.session.add(boiler_soc_sensor)
    fresh_db.session.flush()

    # Create aggregate sensors for each commodity
    agg_consumption_electricity = Sensor(
        name="aggregate-consumption-electricity",
        generic_asset=charging_hub,
        unit="MW",
        event_resolution=pd.Timedelta(minutes=15),
    )
    agg_production_electricity = Sensor(
        name="aggregate-production-electricity",
        generic_asset=charging_hub,
        unit="MW",
        event_resolution=pd.Timedelta(minutes=15),
    )
    agg_consumption_heat = Sensor(
        name="aggregate-consumption-heat",
        generic_asset=charging_hub,
        unit="MW",
        event_resolution=pd.Timedelta(minutes=15),
    )
    fresh_db.session.add(agg_consumption_electricity)
    fresh_db.session.add(agg_production_electricity)
    fresh_db.session.add(agg_consumption_heat)
    fresh_db.session.flush()

    # Set up price sensors
    price_sensor_id = add_market_prices_fresh_db["epex_da"].id

    # Get the charging station
    charging_station_uni = add_charging_station_assets_fresh_db["Test charging station"]
    sensor_uni = charging_station_uni.sensors[0]
    soc_uni_sensor = add_charging_station_assets_fresh_db["uni-soc"]

    # Build the message with multi-commodity flex-context as a LIST
    message = message_for_trigger_schedule(resolution="PT30M")

    # Multi-commodity flex-context as a LIST of commodity contexts
    message["flex-context"] = [
        {
            "commodity": "electricity",
            "consumption-price": {"sensor": price_sensor_id},
            "production-price": {"sensor": price_sensor_id},
            "site-power-capacity": "1 TW",
            "aggregate-consumption": {"sensor": agg_consumption_electricity.id},
            "aggregate-production": {"sensor": agg_production_electricity.id},
        },
        {
            "commodity": "heat",
            "consumption-price": {"sensor": price_sensor_id},
            "site-consumption-capacity": "100 kW",
            "site-production-capacity": "0 kW",
            "aggregate-consumption": {"sensor": agg_consumption_heat.id},
        },
    ]

    # Set up flex-models for electricity (charging station) and heat (boiler)
    flex_model_electricity = message["flex-model"].copy()
    flex_model_electricity["state-of-charge"] = {"sensor": soc_uni_sensor.id}
    flex_model_electricity["sensor"] = sensor_uni.id
    flex_model_electricity["commodity"] = "electricity"

    flex_model_heat = {
        "sensor": boiler_power_sensor.id,
        "commodity": "heat",
        "state-of-charge": {"sensor": boiler_soc_sensor.id},
        "soc-at-start": 10.0,
        "soc-min": 0,
        "soc-max": 20.0,
        "soc-unit": "MWh",
        "power-capacity": "1 MW",
        "roundtrip-efficiency": "98%",
        "storage-efficiency": "99.99%",
    }

    message["flex-model"] = [flex_model_electricity, flex_model_heat]

    # Trigger the schedule
    assert len(app.queues["scheduling"]) == 0
    with app.test_client() as client:
        trigger_response = client.post(
            url_for("AssetAPI:trigger_schedule", id=charging_hub.id),
            json=message,
        )
        if trigger_response.status_code != 202:
            print(f"Error response: {trigger_response.json}")
        assert trigger_response.status_code == 202
        job_id = trigger_response.json["schedule"]

    # Process the scheduling queue
    scheduled_jobs = app.queues["scheduling"].jobs
    scheduling_job = scheduled_jobs[0]
    work_on_rq(app.queues["scheduling"], exc_handler=handle_scheduling_exception)
    assert (
        Job.fetch(job_id, connection=app.queues["scheduling"].connection).is_finished
        is True
    )

    # Verify scheduler data source
    scheduling_job.refresh()
    scheduler_source = get_data_source_for_job(scheduling_job)
    assert scheduler_source is not None

    # Verify electricity aggregate-consumption sensor got filled
    consumption_beliefs_elec = (
        TimedBelief.query.filter(
            TimedBelief.sensor_id == agg_consumption_electricity.id
        )
        .filter(TimedBelief.source_id == scheduler_source.id)
        .all()
    )
    assert (
        len(consumption_beliefs_elec) > 0
    ), "electricity aggregate-consumption should have data"

    # Verify electricity aggregate-production sensor got filled
    production_beliefs_elec = (
        TimedBelief.query.filter(TimedBelief.sensor_id == agg_production_electricity.id)
        .filter(TimedBelief.source_id == scheduler_source.id)
        .all()
    )
    assert (
        len(production_beliefs_elec) > 0
    ), "electricity aggregate-production should have data"

    # Verify heat aggregate-consumption sensor got filled
    consumption_beliefs_heat = (
        TimedBelief.query.filter(TimedBelief.sensor_id == agg_consumption_heat.id)
        .filter(TimedBelief.source_id == scheduler_source.id)
        .all()
    )
    assert (
        len(consumption_beliefs_heat) > 0
    ), "heat aggregate-consumption should have data"

    # Verify data types are correct
    assert all(
        isinstance(v.event_value, (int, float)) or v.event_value is None
        for v in consumption_beliefs_elec
    ), "electricity consumption values should be numeric"
    assert all(
        isinstance(v.event_value, (int, float)) or v.event_value is None
        for v in consumption_beliefs_heat
    ), "heat consumption values should be numeric"


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_asset_trigger_with_flex_context_commodity_not_used(
    app,
    fresh_db,
    add_market_prices_fresh_db,
    setup_roles_users_fresh_db,
    add_charging_station_assets_fresh_db,
    keep_scheduling_queue_empty,
    requesting_user,
):
    """Test multi-commodity flex-context where one commodity is not used by any device.

    This test verifies that:
    1. Commodities in flex-context but not used in flex-model don't cause errors
    2. Aggregate sensors for unused commodities receive no data (which is expected)
    3. Devices for other commodities are scheduled normally
    """
    # Set up charging hub
    bidirectional_cs = add_charging_station_assets_fresh_db[
        "Test charging station (bidirectional)"
    ]
    charging_hub = bidirectional_cs.parent_asset

    # Create aggregate sensors for electricity and heat
    agg_consumption_electricity = Sensor(
        name="aggregate-consumption-elec-unused",
        generic_asset=charging_hub,
        unit="MW",
        event_resolution=pd.Timedelta(minutes=15),
    )
    agg_consumption_heat = Sensor(
        name="aggregate-consumption-heat-unused",
        generic_asset=charging_hub,
        unit="MW",
        event_resolution=pd.Timedelta(minutes=15),
    )
    fresh_db.session.add(agg_consumption_electricity)
    fresh_db.session.add(agg_consumption_heat)
    fresh_db.session.flush()

    # Set up price sensors
    price_sensor_id = add_market_prices_fresh_db["epex_da"].id

    # Get the charging station
    charging_station_uni = add_charging_station_assets_fresh_db["Test charging station"]
    sensor_uni = charging_station_uni.sensors[0]
    soc_uni_sensor = add_charging_station_assets_fresh_db["uni-soc"]

    # Build the message with multi-commodity flex-context
    message = message_for_trigger_schedule(resolution="PT30M")

    # Multi-commodity flex-context with both electricity and heat commodities
    # But only electricity devices in flex-model
    message["flex-context"] = [
        {
            "commodity": "electricity",
            "consumption-price": {"sensor": price_sensor_id},
            "production-price": {"sensor": price_sensor_id},
            "site-power-capacity": "1 TW",
            "aggregate-consumption": {"sensor": agg_consumption_electricity.id},
        },
        {
            "commodity": "heat",
            "consumption-price": {"sensor": price_sensor_id},
            "site-consumption-capacity": "100 kW",
            "site-production-capacity": "0 kW",
            "aggregate-consumption": {"sensor": agg_consumption_heat.id},
        },
    ]

    # Only electricity flex-model (no heat device)
    flex_model_electricity = message["flex-model"].copy()
    flex_model_electricity["state-of-charge"] = {"sensor": soc_uni_sensor.id}
    flex_model_electricity["sensor"] = sensor_uni.id
    flex_model_electricity["commodity"] = "electricity"

    message["flex-model"] = [flex_model_electricity]

    # Trigger the schedule
    assert len(app.queues["scheduling"]) == 0
    with app.test_client() as client:
        trigger_response = client.post(
            url_for("AssetAPI:trigger_schedule", id=charging_hub.id),
            json=message,
        )
        if trigger_response.status_code != 202:
            print(f"Error response: {trigger_response.json}")
        assert trigger_response.status_code == 202
        job_id = trigger_response.json["schedule"]

    # Process the scheduling queue
    scheduled_jobs = app.queues["scheduling"].jobs
    scheduling_job = scheduled_jobs[0]
    work_on_rq(app.queues["scheduling"], exc_handler=handle_scheduling_exception)
    assert (
        Job.fetch(job_id, connection=app.queues["scheduling"].connection).is_finished
        is True
    )

    # Verify scheduler data source
    scheduling_job.refresh()
    scheduler_source = get_data_source_for_job(scheduling_job)
    assert scheduler_source is not None

    # Verify electricity aggregate-consumption sensor got filled
    consumption_beliefs_elec = (
        TimedBelief.query.filter(
            TimedBelief.sensor_id == agg_consumption_electricity.id
        )
        .filter(TimedBelief.source_id == scheduler_source.id)
        .all()
    )
    assert (
        len(consumption_beliefs_elec) > 0
    ), "electricity aggregate-consumption should have data"

    # Verify heat aggregate-consumption sensor is empty (no heat device)
    consumption_beliefs_heat = (
        TimedBelief.query.filter(TimedBelief.sensor_id == agg_consumption_heat.id)
        .filter(TimedBelief.source_id == scheduler_source.id)
        .all()
    )
    assert (
        len(consumption_beliefs_heat) == 0
    ), "heat aggregate-consumption should be empty since no heat device was scheduled"


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_asset_trigger_with_group_power_constraint(
    app,
    fresh_db,
    add_market_prices_fresh_db,
    setup_roles_users_fresh_db,
    add_charging_station_assets_fresh_db,
    keep_scheduling_queue_empty,
    requesting_user,
):
    """Test that a `group` flex-model entry bounds the aggregate power of its members.

    Two power sensors (fresh storage devices, siblings under the same charging hub)
    declare membership of a group (referencing a power sensor also on the hub). A
    third flex-model entry, for the group sensor itself, declares a hard
    `power-capacity` that is lower than the sum of the members' individual
    power-capacities, so it should actually bind (each device has ample state-of-charge
    room and a cheap-price incentive to charge at full power simultaneously). We verify
    that:
    1. the schedule is computed successfully (200 + job success)
    2. the beliefs saved on the group sensor equal the sum of the members' beliefs
    3. the group's aggregate power never exceeds the group's power-capacity
    4. (control run) without the group constraint, the same devices do jointly exceed
       the group's power-capacity, so the test setup actually exercises the constraint
    """
    bidirectional_charging_station = add_charging_station_assets_fresh_db[
        "Test charging station (bidirectional)"
    ]
    charging_hub = bidirectional_charging_station.parent_asset

    # Two fresh storage devices (power + SoC sensor each), with plenty of SoC room
    # relative to their power-capacity, so each wants to charge at full power
    # whenever prices are cheap.
    def make_device(name: str) -> tuple[Sensor, Sensor]:
        power_sensor = Sensor(
            name=f"{name} power",
            generic_asset=charging_hub,
            unit="MW",
            event_resolution=pd.Timedelta(minutes=30),
        )
        soc_sensor = Sensor(
            name=f"{name} soc",
            generic_asset=charging_hub,
            unit="MWh",
            event_resolution=pd.Timedelta(minutes=0),
        )
        fresh_db.session.add(power_sensor)
        fresh_db.session.add(soc_sensor)
        return power_sensor, soc_sensor

    sensor_1, soc_sensor_1 = make_device("device 1")
    sensor_2, soc_sensor_2 = make_device("device 2")

    # Group sensor: a power sensor on the (parent) charging hub
    group_sensor = Sensor(
        name="group aggregate power",
        generic_asset=charging_hub,
        unit="MW",
        event_resolution=pd.Timedelta(minutes=30),
    )
    fresh_db.session.add(group_sensor)
    fresh_db.session.flush()

    price_sensor_id = add_market_prices_fresh_db["epex_da"].id

    message = message_for_trigger_schedule(resolution="PT30M")
    message["flex-context"] = {
        "consumption-price": {"sensor": price_sensor_id},
        "production-price": {"sensor": price_sensor_id},
        "site-power-capacity": "1 TW",  # avoid infeasibilities from the site cap
    }

    def make_flex_model(sensor: Sensor, soc_sensor: Sensor, group_sensor: Sensor):
        return {
            "sensor": sensor.id,
            "state-of-charge": {"sensor": soc_sensor.id},
            "soc-at-start": 0,
            "soc-min": 0,
            "soc-max": 10,  # MWh: plenty of room relative to the 2 MW power-capacity
            "soc-unit": "MWh",
            "roundtrip-efficiency": "100%",
            "storage-efficiency": "100%",
            "power-capacity": "2 MW",
            "group": {"sensor": group_sensor.id},
        }

    CP_1_flex_model = make_flex_model(sensor_1, soc_sensor_1, group_sensor)
    CP_2_flex_model = make_flex_model(sensor_2, soc_sensor_2, group_sensor)

    # The group's own entry: a hard power-capacity lower than the sum of the members'
    # individual power-capacities (2 MW + 2 MW = 4 MW), so it should actually bind.
    group_power_capacity = "3 MW"
    group_flex_model = {
        "sensor": group_sensor.id,
        "power-capacity": group_power_capacity,
    }

    message["flex-model"] = [CP_1_flex_model, CP_2_flex_model, group_flex_model]

    # Trigger the schedule
    assert len(app.queues["scheduling"]) == 0
    with app.test_client() as client:
        trigger_response = client.post(
            url_for("AssetAPI:trigger_schedule", id=charging_hub.id),
            json=message,
        )
        if trigger_response.status_code != 202:
            print(f"Error response: {trigger_response.json}")
        assert trigger_response.status_code == 202
        job_id = trigger_response.json["schedule"]

    # Process the scheduling queue
    scheduled_jobs = app.queues["scheduling"].jobs
    scheduling_job = scheduled_jobs[0]
    work_on_rq(app.queues["scheduling"], exc_handler=handle_scheduling_exception)
    assert (
        Job.fetch(job_id, connection=app.queues["scheduling"].connection).is_finished
        is True
    )

    # Verify scheduler data source
    scheduling_job.refresh()
    scheduler_source = get_data_source_for_job(scheduling_job)
    assert scheduler_source is not None

    def get_beliefs_as_series(sensor: Sensor) -> pd.Series:
        beliefs = (
            TimedBelief.query.filter(TimedBelief.sensor_id == sensor.id)
            .filter(TimedBelief.source_id == scheduler_source.id)
            .all()
        )
        assert len(beliefs) > 0, f"sensor {sensor.id} should have scheduled data"
        return pd.Series(
            [b.event_value for b in beliefs],
            index=pd.DatetimeIndex([b.event_start for b in beliefs]),
        ).sort_index()

    sensor_1_schedule = get_beliefs_as_series(sensor_1)
    sensor_2_schedule = get_beliefs_as_series(sensor_2)
    group_schedule = get_beliefs_as_series(group_sensor)

    # The group's aggregate should equal the sum of its members (same unit: MW)
    aggregate_of_members = sensor_1_schedule.add(sensor_2_schedule, fill_value=0)
    pd.testing.assert_series_equal(
        aggregate_of_members.sort_index(),
        group_schedule.sort_index(),
        check_names=False,
        atol=1e-6,
    )

    # The group's aggregate power should respect the (hard) power-capacity
    group_power_capacity_mw = ur.Quantity(group_power_capacity).to("MW").magnitude
    assert (
        group_schedule.abs() <= group_power_capacity_mw + 1e-6
    ).all(), "the group's aggregate power should never exceed its power-capacity"

    # Sanity check (control run): without the group constraint, the same two devices
    # should be able to jointly exceed the group's power-capacity (each member alone is
    # allowed up to 2 MW), confirming that the group constraint actually did something
    # above rather than being vacuously satisfied.
    control_message = message.copy()
    control_CP_1_flex_model = dict(CP_1_flex_model)
    control_CP_1_flex_model.pop("group")
    control_CP_2_flex_model = dict(CP_2_flex_model)
    control_CP_2_flex_model.pop("group")
    control_message["flex-model"] = [control_CP_1_flex_model, control_CP_2_flex_model]
    control_message["force-new-job-creation"] = True

    assert len(app.queues["scheduling"]) == 0
    with app.test_client() as client:
        control_response = client.post(
            url_for("AssetAPI:trigger_schedule", id=charging_hub.id),
            json=control_message,
        )
        assert control_response.status_code == 202
        control_job_id = control_response.json["schedule"]

    work_on_rq(app.queues["scheduling"], exc_handler=handle_scheduling_exception)
    control_job = Job.fetch(
        control_job_id, connection=app.queues["scheduling"].connection
    )
    assert control_job.is_finished is True, (
        f"control job ended as '{control_job.get_status()}': "
        f"{control_job.latest_result().exc_string if control_job.latest_result() else None}"
    )
    control_scheduler_source = get_data_source_for_job(
        Job.fetch(control_job_id, connection=app.queues["scheduling"].connection)
    )
    assert control_scheduler_source is not None

    def get_control_beliefs_as_series(sensor: Sensor) -> pd.Series:
        beliefs = (
            TimedBelief.query.filter(TimedBelief.sensor_id == sensor.id)
            .filter(TimedBelief.source_id == control_scheduler_source.id)
            .all()
        )
        assert len(beliefs) > 0, f"sensor {sensor.id} should have scheduled data"
        return pd.Series(
            [b.event_value for b in beliefs],
            index=pd.DatetimeIndex([b.event_start for b in beliefs]),
        ).sort_index()

    control_sensor_1_schedule = get_control_beliefs_as_series(sensor_1)
    control_sensor_2_schedule = get_control_beliefs_as_series(sensor_2)
    control_aggregate = control_sensor_1_schedule.add(
        control_sensor_2_schedule, fill_value=0
    )
    assert control_aggregate.abs().max() > group_power_capacity_mw, (
        "test setup should actually exercise the group constraint "
        "(members should be able to jointly exceed the cap without it)"
    )


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_asset_trigger_with_group_referencing_sensor_outside_asset_tree(
    app,
    fresh_db,
    add_market_prices_fresh_db,
    setup_roles_users_fresh_db,
    add_charging_station_assets_fresh_db,
    keep_scheduling_queue_empty,
    requesting_user,
):
    """A `group` entry referencing a sensor outside the triggered asset's tree should 422.

    This is enforced by `AssetTriggerSchema.check_flex_model_sensors`, which requires
    every sensor named in the flex-model (including group entries, since they are
    ordinary flex-model list items) to belong to the triggered asset or one of its
    offspring.
    """
    bidirectional_charging_station = add_charging_station_assets_fresh_db[
        "Test charging station (bidirectional)"
    ]
    charging_station = add_charging_station_assets_fresh_db["Test charging station"]
    charging_hub = bidirectional_charging_station.parent_asset

    sensor_1 = bidirectional_charging_station.sensors[0]
    sensor_2 = charging_station.sensors[0]
    bi_soc_sensor = add_charging_station_assets_fresh_db["bi-soc"]
    uni_soc_sensor = add_charging_station_assets_fresh_db["uni-soc"]

    # Create a standalone asset outside of the charging hub's tree to host a sensor
    # that does NOT belong to the charging hub's asset tree
    from flexmeasures.data.models.generic_assets import GenericAssetType

    standalone_type = GenericAssetType(name="standalone group test type")
    fresh_db.session.add(standalone_type)
    fresh_db.session.flush()
    standalone_asset = GenericAsset(
        name="Standalone asset outside hub",
        owner=charging_hub.owner,
        generic_asset_type=standalone_type,
        latitude=10,
        longitude=100,
    )
    fresh_db.session.add(standalone_asset)
    fresh_db.session.flush()
    outside_group_sensor = Sensor(
        name="outside group sensor",
        generic_asset=standalone_asset,
        unit="MW",
        event_resolution=pd.Timedelta(minutes=15),
    )
    fresh_db.session.add(outside_group_sensor)
    fresh_db.session.flush()

    price_sensor_id = add_market_prices_fresh_db["epex_da"].id

    message = message_for_trigger_schedule(resolution="PT30M")
    message["flex-context"] = {
        "consumption-price": {"sensor": price_sensor_id},
        "production-price": {"sensor": price_sensor_id},
        "site-power-capacity": "1 TW",
    }

    CP_1_flex_model = message["flex-model"].copy()
    CP_1_flex_model["state-of-charge"] = {"sensor": bi_soc_sensor.id}
    CP_1_flex_model["sensor"] = sensor_1.id
    CP_1_flex_model["group"] = {"sensor": outside_group_sensor.id}

    CP_2_flex_model = message["flex-model"].copy()
    CP_2_flex_model["state-of-charge"] = {"sensor": uni_soc_sensor.id}
    CP_2_flex_model["sensor"] = sensor_2.id
    CP_2_flex_model["group"] = {"sensor": outside_group_sensor.id}

    group_flex_model = {
        "sensor": outside_group_sensor.id,
        "power-capacity": "3 MW",
    }

    message["flex-model"] = [CP_1_flex_model, CP_2_flex_model, group_flex_model]

    assert len(app.queues["scheduling"]) == 0
    with app.test_client() as client:
        trigger_response = client.post(
            url_for("AssetAPI:trigger_schedule", id=charging_hub.id),
            json=message,
        )
        assert trigger_response.status_code == 422
        error_json = trigger_response.json
        print(f"Error response: {error_json}")
        errors = error_json.get("errors", error_json)
        error_message = str(errors)
        assert str(outside_group_sensor.id) in error_message
        assert (
            "does not belong to asset" in error_message
            or "does not belong to" in error_message
        )

    # No scheduling job should have been queued
    assert len(app.queues["scheduling"]) == 0


@pytest.mark.parametrize("same_organisation", [True, False])
@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_stock_values_of_another_organisation_are_left_out(
    app,
    fresh_db,
    add_market_prices_fresh_db,
    setup_accounts_fresh_db,
    setup_roles_users_fresh_db,
    add_charging_station_assets_fresh_db,
    keep_scheduling_queue_empty,
    requesting_user,
    same_organisation,
):
    """The schedule of a site says what the energy in each storage is worth, but only for storages that the user may read."""
    assets = add_charging_station_assets_fresh_db
    stations = [
        assets["Test charging station (bidirectional)"],
        assets["Test charging station"],
    ]
    soc_sensors = [assets["bi-soc"], assets["uni-soc"]]
    hub = stations[0].parent_asset
    price = {"sensor": add_market_prices_fresh_db["epex_da"].id}
    message = message_for_trigger_schedule(resolution="PT30M")
    message["flex-context"] = {
        "consumption-price": price,
        "production-price": price,
        "site-power-capacity": "1 TW",
    }
    message["flex-model"] = [
        {
            **message["flex-model"],
            "sensor": station.sensors[0].id,
            "state-of-charge": {"sensor": soc_sensor.id},
        }
        for station, soc_sensor in zip(stations, soc_sensors)
    ]
    message["force-new-job-creation"] = True
    with app.test_client() as client:
        response = client.post(
            url_for("AssetAPI:trigger_schedule", id=hub.id), json=message
        )
        assert response.status_code == 202, response.json
        work_on_rq(app.queues["scheduling"], exc_handler=handle_scheduling_exception)
        if not same_organisation:
            stations[1].owner = setup_accounts_fresh_db["Dummy"]
            fresh_db.session.commit()
        response = client.get(
            url_for(
                "SensorAPI:get_schedule",
                id=stations[0].sensors[0].id,
                uuid=response.json["schedule"],
            )
        )
    assert response.status_code == 200, response.json
    stocks = response.json["scheduler_info"]["stock-values"]
    n_readable = 2 if same_organisation else 1
    assert [(stock["asset"], stock["state-of-charge"]) for stock in stocks] == [
        (station.id, {"sensor": soc_sensor.id})
        for station, soc_sensor in zip(stations[:n_readable], soc_sensors)
    ]
    assert all(stock["values"] for stock in stocks)


@pytest.mark.parametrize("infeasible_device", [0, 1])
@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_returned_job_id_serves_schedules_of_a_chain_with_a_fallback(
    app,
    add_market_prices_fresh_db,
    setup_roles_users_fresh_db,
    add_charging_station_assets_fresh_db,
    keep_scheduling_queue_empty,
    requesting_user,
    infeasible_device,
):
    """The job id returned for a sequential schedule also serves each device's state of charge if one device needed its fallback.

    The fallback job records its schedule under a data source of its own, so the chain's first job cannot stand in for the other device's job.
    No scheduler ships with a fallback since PR #2252, so the storage scheduler stands in as its own, as for a custom scheduler that defines one.
    """
    assets = add_charging_station_assets_fresh_db
    price_sensor_id = add_market_prices_fresh_db["epex_da"].id
    message = message_for_trigger_schedule(resolution="PT30M")
    message["flex-context"] = {
        "consumption-price": {"sensor": price_sensor_id},
        "production-price": {"sensor": price_sensor_id},
        "site-power-capacity": "1 TW",
    }
    power_sensors = [
        assets["Test charging station (bidirectional)"].sensors[0],
        assets["Test charging station"].sensors[0],
    ]
    soc_sensors = [assets["bi-soc"], assets["uni-soc"]]
    message["flex-model"] = [
        {
            **message["flex-model"],
            "sensor": power_sensor.id,
            "state-of-charge": {"sensor": soc_sensor.id},
        }
        for power_sensor, soc_sensor in zip(power_sensors, soc_sensors)
    ]
    message["sequential"] = True
    message["force-new-job-creation"] = True

    compute = StorageScheduler.compute
    n_calls = 0

    def compute_unless_infeasible(self, *args, **kwargs):
        nonlocal n_calls
        n_calls += 1
        if n_calls == infeasible_device + 1:
            raise InfeasibleProblemException()
        return compute(self, *args, **kwargs)

    with app.test_client() as client:
        trigger_schedule_response = client.post(
            url_for(
                "AssetAPI:trigger_schedule",
                id=power_sensors[0].generic_asset.parent_asset.id,
            ),
            json=message,
        )
        assert trigger_schedule_response.status_code == 202
        job_id = trigger_schedule_response.json["job"]
        with (
            patch.object(
                StorageScheduler, "fallback_scheduler_class", StorageScheduler
            ),
            patch.object(StorageScheduler, "compute", compute_unless_infeasible),
        ):
            work_on_rq(
                app.queues["scheduling"], exc_handler=handle_scheduling_exception
            )

        connection = app.queues["scheduling"].connection
        device_job_ids = Job.fetch(job_id, connection=connection).args[0]
        assert [
            "fallback_job_id" in Job.fetch(device_job_id, connection=connection).meta
            for device_job_id in device_job_ids
        ] == [d == infeasible_device for d in range(2)]

        for sensor, device_job_id in zip(
            [*power_sensors, *soc_sensors], [*device_job_ids, *device_job_ids]
        ):
            responses = [
                client.get(url_for("SensorAPI:get_schedule", id=sensor.id, uuid=uuid))
                for uuid in (job_id, device_job_id)
            ]
            print("Server responded with:\n%s" % responses[0].json)
            assert responses[0].status_code == 200
            assert responses[0].json == responses[1].json


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_asset_sequential_schedule_without_fallback_fails_terminally(
    app,
    add_market_prices_fresh_db,
    setup_roles_users_fresh_db,
    add_charging_station_assets_fresh_db,
    keep_scheduling_queue_empty,
    requesting_user,
):
    """Trigger a sequential schedule whose first device is infeasible, using a scheduler without a fallback.

    No scheduler defines a fallback since PR #2252, so the storage scheduler is used as it comes.
    The job id handed to the client is the one of the wrap-up job. Polling it should yield a terminal failure,
    with a reason naming the device that could not be scheduled, rather than a job that stays deferred forever.
    Re-triggering the same request should not hand back a job that is still waiting on that chain, either.
    """
    price_sensor_id = add_market_prices_fresh_db["epex_da"].id

    # The uni-directional charging station cannot discharge, and cannot charge faster than its power capacity,
    # so a usage above that capacity cannot be met. SoC bounds and targets are relaxed by default since PR #2252,
    # and the usage itself since PR #2920, so SoC relaxation is switched off below, to keep this a genuine infeasibility.
    charging_station = add_charging_station_assets_fresh_db["Test charging station"]
    infeasible_sensor = charging_station.sensors[0]
    bidirectional_charging_station = add_charging_station_assets_fresh_db[
        "Test charging station (bidirectional)"
    ]
    feasible_sensor = bidirectional_charging_station.sensors[0]

    message = {
        "start": "2015-01-02T00:00:00+01:00",
        "duration": "PT24H",
        "resolution": "PT15M",
        "sequential": True,
        "flex-context": {
            "consumption-price": {"sensor": price_sensor_id},
            "production-price": {"sensor": price_sensor_id},
            "site-power-capacity": "1 TW",
            # Since PR #2920, a soc-usage beyond what the device can deliver is left out at a price, while SoC relaxation is on,
            # so it is switched off here, to keep this device unschedulable.
            "relax-soc-constraints": False,
        },
        "flex-model": [
            {
                "sensor": infeasible_sensor.id,
                "soc-at-start": 10,
                "soc-min": 0,
                "soc-max": 40,
                "power-capacity": "1 MW",
                "soc-usage": ["10 MW"],
            },
            {
                "sensor": feasible_sensor.id,
                "soc-at-start": 10,
                "soc-min": 0,
                "soc-max": 40,
            },
        ],
    }
    site_id = charging_station.parent_asset.id

    deferred_registry = app.queues["scheduling"].deferred_job_registry
    jobs_deferred_by_other_tests = set(deferred_registry.get_job_ids())

    assert (
        StorageScheduler.fallback_scheduler_class is None
    ), "This test needs a scheduler without a fallback."

    with app.test_client() as client:
        trigger_schedule_response = client.post(
            url_for("AssetAPI:trigger_schedule", id=site_id),
            json=message,
        )
        assert trigger_schedule_response.status_code == 202
        job_id = trigger_schedule_response.json["job"]

        # The subjob for the second device, and the wrap-up job, wait for the first device to be scheduled
        deferred_jobs_of_this_chain = (
            set(deferred_registry.get_job_ids()) - jobs_deferred_by_other_tests
        )
        assert len(deferred_jobs_of_this_chain) == 2

        work_on_rq(app.queues["scheduling"], exc_handler=handle_scheduling_exception)

        # Polling the job we were handed gives a terminal failure, naming the device that could not be scheduled
        job_status_response = client.get(url_for("JobAPI:get_job_status", uuid=job_id))
        print("Server responded with:\n%s" % job_status_response.json)
        assert job_status_response.status_code == 422
        assert job_status_response.json["status"] == "FAILED"
        message_to_client = job_status_response.json["message"]
        assert (
            f"sensor {infeasible_sensor.id} ({charging_station.name} - {infeasible_sensor.name})"
            in message_to_client
        )
        assert "InfeasibleProblemException" in message_to_client

        # Asking for the schedule of the device that was never scheduled gives the same reason,
        # without naming a scheduler, as none ran for it
        wrapup_job = Job.fetch(job_id, connection=app.queues["scheduling"].connection)
        never_scheduled_job_id = wrapup_job.args[0][1]
        get_schedule_response = client.get(
            url_for(
                "SensorAPI:get_schedule",
                id=feasible_sensor.id,
                uuid=never_scheduled_job_id,
            )
        )
        print("Server responded with:\n%s" % get_schedule_response.json)
        assert get_schedule_response.json["status"] == "UNKNOWN_SCHEDULE"
        schedule_message = get_schedule_response.json["message"]
        assert f"sensor {infeasible_sensor.id}" in schedule_message
        assert "was used" not in schedule_message

        # No job is left waiting on a chain that will never complete
        assert deferred_jobs_of_this_chain.isdisjoint(deferred_registry.get_job_ids())

        # Re-triggering the same request does not hand back a job that is still waiting on that chain
        retrigger_response = client.post(
            url_for("AssetAPI:trigger_schedule", id=site_id),
            json=message,
        )
        assert retrigger_response.status_code == 202
        retriggered_job = Job.fetch(
            retrigger_response.json["job"],
            connection=app.queues["scheduling"].connection,
        )
        assert retriggered_job.get_status(refresh=True) not in (
            JobStatus.DEFERRED,
            JobStatus.SCHEDULED,
        )


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_reaction_served_only_for_devices_that_opted_in(
    app,
    add_market_prices_fresh_db,
    setup_roles_users_fresh_db,
    add_charging_station_assets_fresh_db,
    keep_scheduling_queue_empty,
    requesting_user,
):
    """In a two-device schedule, only the device whose flex-model set ``react`` gets a ``reaction`` array."""
    price_sensor_id = add_market_prices_fresh_db["epex_da"].id
    message = message_for_trigger_schedule(resolution="PT30M")
    message["flex-context"] = {
        "consumption-price": {"sensor": price_sensor_id},
        "production-price": {"sensor": price_sensor_id},
        "site-power-capacity": "1 TW",
    }
    bidirectional_charging_station = add_charging_station_assets_fresh_db[
        "Test charging station (bidirectional)"
    ]
    charging_station = add_charging_station_assets_fresh_db["Test charging station"]
    sensor_1, sensor_2 = (
        bidirectional_charging_station.sensors[0],
        charging_station.sensors[0],
    )
    reacting_flex_model = {
        **message["flex-model"],
        "sensor": sensor_1.id,
        "state-of-charge": {
            "sensor": add_charging_station_assets_fresh_db["bi-soc"].id
        },
        "react": True,
    }
    plain_flex_model = {
        **message["flex-model"],
        "sensor": sensor_2.id,
        "state-of-charge": {
            "sensor": add_charging_station_assets_fresh_db["uni-soc"].id
        },
    }
    message["flex-model"] = [reacting_flex_model, plain_flex_model]
    message["sequential"] = False

    with app.test_client() as client:
        trigger_schedule_response = client.post(
            url_for(
                "AssetAPI:trigger_schedule", id=sensor_1.generic_asset.parent_asset.id
            ),
            json=message,
        )
        assert (
            trigger_schedule_response.status_code == 202
        ), trigger_schedule_response.json
        job_id = trigger_schedule_response.json["schedule"]
    work_on_rq(app.queues["scheduling"], exc_handler=handle_scheduling_exception)
    job = Job.fetch(job_id, connection=app.queues["scheduling"].connection)
    assert job.is_finished, job.latest_result()

    schedules = {}
    with app.test_client() as client:
        for sensor in (sensor_1, sensor_2):
            response = client.get(
                url_for("SensorAPI:get_schedule", id=sensor.id, uuid=job_id)
            )
            assert response.status_code == 200, response.json
            schedules[sensor.id] = response.json
    assert len(schedules[sensor_1.id]["reaction"]) == len(
        schedules[sensor_1.id]["values"]
    )
    assert "reaction" not in schedules[sensor_2.id]


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_reaction_on_a_sensor_coarser_than_the_scheduling_resolution(
    app,
    fresh_db,
    setup_accounts_fresh_db,
    setup_sources_fresh_db,
    setup_generic_asset_types_fresh_db,
    setup_roles_users_fresh_db,
    keep_scheduling_queue_empty,
    requesting_user,
):
    """A 5-minute schedule served on a 15-minute sensor keeps every value on its curve.

    The 5-minute resolution is set by a 5-minute device;
    every served curve gives the served value at zero deviation, and the slots whose sub-slots agree keep their reaction.

    A site with 6 kW of surplus sun all day and a feed-in price below the import price holds its connection at zero
    by charging a 15-minute battery, which reacts; a second, 5-minute battery is full and idles.
    """
    start = pd.Timestamp("2026-01-01T00:00:00+01:00")
    end = start + timedelta(hours=6)
    site = GenericAsset(
        name="Reaction test site (two resolutions)",
        owner=setup_accounts_fresh_db["Prosumer"],
        generic_asset_type=setup_generic_asset_types_fresh_db["battery"],
    )
    coarse_sensor = Sensor(
        name="coarse battery power",
        generic_asset=site,
        unit="MW",
        event_resolution=timedelta(minutes=15),
    )
    fine_sensor = Sensor(
        name="fine battery power",
        generic_asset=site,
        unit="MW",
        event_resolution=timedelta(minutes=5),
    )
    sun = Sensor(
        name="sun", generic_asset=site, unit="MW", event_resolution=timedelta(minutes=5)
    )
    import_price = Sensor(
        name="import price",
        generic_asset=site,
        unit="EUR/MWh",
        event_resolution=timedelta(hours=1),
    )
    fresh_db.session.add_all([site, coarse_sensor, fine_sensor, sun, import_price])
    fresh_db.session.flush()
    source = setup_sources_fresh_db["Seita"]
    fresh_db.session.add_all(
        TimedBelief(
            sensor=sun,
            source=source,
            event_start=dt,
            belief_time=start,
            event_value=0.006,
        )
        for dt in pd.date_range(start, end, freq="5min", inclusive="left")
    )
    fresh_db.session.add_all(
        TimedBelief(
            sensor=import_price,
            source=source,
            event_start=dt,
            belief_time=start,
            event_value=50,
        )
        for dt in pd.date_range(start, end, freq="1h", inclusive="left")
    )
    fresh_db.session.commit()

    def battery(sensor: Sensor, soc_at_start: str, react: bool) -> dict:
        return {
            "sensor": sensor.id,
            "power-capacity": "10 kW",
            "soc-at-start": soc_at_start,
            "soc-min": "0 kWh",
            "soc-max": "40 kWh",
            "react": react,
        }

    message = {
        "start": start.isoformat(),
        "duration": "PT6H",
        "resolution": "PT5M",
        "sequential": False,
        "flex-model": [
            battery(coarse_sensor, "0 kWh", react=True),
            battery(fine_sensor, "40 kWh", react=False),
        ],
        "flex-context": {
            "consumption-price": {"sensor": import_price.id},
            "production-price": "5 EUR/MWh",
            "site-power-capacity": "100 kW",
            "inflexible-production": [{"sensor": sun.id}],
        },
    }
    with app.test_client() as client:
        trigger_schedule_response = client.post(
            url_for("AssetAPI:trigger_schedule", id=site.id), json=message
        )
        assert (
            trigger_schedule_response.status_code == 202
        ), trigger_schedule_response.json
        job_id = trigger_schedule_response.json["schedule"]
    work_on_rq(app.queues["scheduling"], exc_handler=handle_scheduling_exception)
    job = Job.fetch(job_id, connection=app.queues["scheduling"].connection)
    assert job.is_finished, job.latest_result()

    with app.test_client() as client:
        schedule = client.get(
            url_for("SensorAPI:get_schedule", id=coarse_sensor.id, uuid=job_id)
        ).json
    assert len(schedule["reaction"]) == len(schedule["values"]) == 24
    for value, reaction in zip(schedule["values"], schedule["reaction"]):
        assert set(reaction) == {"reference", "curve"}, reaction
        assert evaluate_curve(reaction["curve"], 0.0, plan=value) == pytest.approx(
            value, abs=1e-6
        ), (value, reaction)
    assert any(
        len({setpoint for _, setpoint in reaction["curve"]}) > 1
        for reaction in schedule["reaction"]
    ), "agreeing slots keep their reaction"


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_older_clients_keep_devices_with_group_shares_at_their_plan(
    app,
    fresh_db,
    setup_accounts_fresh_db,
    setup_sources_fresh_db,
    setup_generic_asset_types_fresh_db,
    setup_roles_users_fresh_db,
    keep_scheduling_queue_empty,
    requesting_user,
    caplog,
):
    """A client that says it is too old to know shares gets flat curves for the devices in a group with a share, and the reactions of the others as usual.

    A battery with half its power on a feeder shares that feeder with a second battery, which counts in full. A third battery is behind a feeder of its own.
    A surplus of sun in the first three hours is stored to cover the load in the last three. Each battery has its own efficiency, so that no two of them are equally good.
    """
    site = GenericAsset(
        name="Reaction test site (shares)",
        owner=setup_accounts_fresh_db["Prosumer"],
        generic_asset_type=setup_generic_asset_types_fresh_db["battery"],
    )
    partial, neighbour, other, feeder, other_feeder = sensors = [
        Sensor(
            name=name,
            generic_asset=site,
            unit="kW",
            event_resolution=timedelta(minutes=15),
        )
        for name in (
            "battery on two feeders",
            "neighbour",
            "other battery",
            "feeder",
            "other feeder",
        )
    ]
    sun = Sensor(
        name="sun", generic_asset=site, unit="kW", event_resolution=timedelta(hours=1)
    )
    fresh_db.session.add_all([site, *sensors, sun])
    fresh_db.session.flush()
    start = pd.Timestamp("2026-01-01T00:00:00+01:00")
    fresh_db.session.add_all(
        TimedBelief(
            sensor=sun,
            source=setup_sources_fresh_db["Seita"],
            event_start=start + timedelta(hours=hour),
            belief_time=start,
            event_value=power,
        )
        for hour, power in enumerate([24, 24, 24, -8, -8, -8])
    )
    fresh_db.session.commit()

    def battery(sensor: Sensor, efficiency: str, group: dict) -> dict:
        return {
            "sensor": sensor.id,
            "power-capacity": "10 kW",
            "soc-at-start": "0 kWh",
            "soc-min": "0 kWh",
            "soc-max": "40 kWh",
            "roundtrip-efficiency": efficiency,
            "react": True,
            "group": group,
        }

    message = {
        "start": start.isoformat(),
        "duration": "PT6H",
        "sequential": False,
        "flex-model": [
            battery(partial, "90%", {"sensor": feeder.id, "share": "50%"}),
            battery(neighbour, "85%", {"sensor": feeder.id}),
            battery(other, "80%", {"sensor": other_feeder.id}),
            {"sensor": feeder.id, "power-capacity": "8 kW"},
            {"sensor": other_feeder.id, "power-capacity": "8 kW"},
        ],
        "flex-context": {
            "consumption-price": [
                {
                    "start": (start + timedelta(hours=hour)).isoformat(),
                    "duration": "PT1H",
                    "value": f"{price} EUR/MWh",
                }
                for hour, price in enumerate([50, 60, 90, 120, 70, 40])
            ],
            "production-price": "5 EUR/MWh",
            "site-power-capacity": "100 kW",
            "inflexible-production": [{"sensor": sun.id}],
        },
    }
    with app.test_client() as client:
        trigger_schedule_response = client.post(
            url_for("AssetAPI:trigger_schedule", id=site.id), json=message
        )
        assert (
            trigger_schedule_response.status_code == 202
        ), trigger_schedule_response.json
        job_id = trigger_schedule_response.json["schedule"]
    work_on_rq(app.queues["scheduling"], exc_handler=handle_scheduling_exception)
    job = Job.fetch(job_id, connection=app.queues["scheduling"].connection)
    assert job.is_finished, job.latest_result()

    def get_schedule(sensor: Sensor, client_version: str | None) -> tuple[dict, int]:
        """The schedule, and the number of warnings about the client's version."""
        caplog.clear()
        headers = (
            {}
            if client_version is None
            else {"FlexMeasures-Client-Version": client_version}
        )
        with app.test_client() as client:
            response = client.get(
                url_for("SensorAPI:get_schedule", id=sensor.id, uuid=job_id),
                headers=headers,
            )
        assert response.status_code == 200, response.json
        warnings = [r for r in caplog.records if "ignores the share" in r.getMessage()]
        return response.json, len(warnings)

    as_served = {sensor: get_schedule(sensor, None)[0] for sensor in sensors[:3]}
    assert any(
        as_served[partial]["values"]
    ), "keeping to the plan is not the same as doing nothing"
    for sensor, schedule in as_served.items():
        assert any(len(slot["curve"]) > 1 for slot in schedule["reaction"]), sensor
        assert all(slot["groups"] for slot in schedule["reaction"]), sensor

    # The other battery has no share in its group, so nothing changes for it, and neither does it for clients that know shares, or that do not say what they are.
    for sensor in as_served:
        for client_version in ("0.12.0", "0.12.1.dev3+g1234567", "1.0.0", "unknown"):
            assert get_schedule(sensor, client_version) == (as_served[sensor], 0)
    for client_version in ("0.11.0", "0.11.1.dev8+g1234567", "0.12.0rc1"):
        assert get_schedule(other, client_version) == (as_served[other], 0)
        # The neighbour counts in full itself, but shares its group with a battery that does not.
        for sensor in (partial, neighbour):
            schedule, number_of_warnings = get_schedule(sensor, client_version)
            assert number_of_warnings == 1
            assert schedule == {
                **as_served[sensor],
                "reaction": [
                    {"reference": slot["reference"], "curve": [[0.0, value]]}
                    for slot, value in zip(
                        as_served[sensor]["reaction"], schedule["values"]
                    )
                ],
            }
