from datetime import timedelta, datetime
import json
import pytest
import pytz
from rq.job import JobStatus

from marshmallow import ValidationError
import pandas as pd
import timely_beliefs as tb
from types import SimpleNamespace
from unittest import mock

from flexmeasures.api.common.schemas.sensor_data import (
    downsampling_method,
    sums_values,
    SingleValueField,
    PostSensorDataSchema,
    GetSensorDataSchema,
)
from flexmeasures.data.models.forecasting.pipelines import TrainPredictPipeline
from flexmeasures.data.models.time_series import Sensor
from flexmeasures.data.services.scheduling import create_scheduling_job
from flexmeasures.data.services.sensors import (
    get_stalenesses,
    get_statuses,
    build_asset_jobs_data,
    serialize_sensor_status_data,
    get_asset_sensors_metadata,
)
from flexmeasures.data.schemas.reporting import StatusSchema
from flexmeasures.utils.time_utils import as_server_time


@pytest.mark.parametrize(
    "deserialization_input, exp_deserialization_output",
    [
        (
            "PT1H",
            timedelta(hours=1),
        ),
        (
            "PT15M",
            timedelta(minutes=15),
        ),
    ],
)
def test_resolution_field_deserialization(
    deserialization_input,
    exp_deserialization_output,
):
    """Check parsing the resolution field of the GetSensorDataSchema schema.

    These particular ISO durations are expected to be parsed as python timedeltas.
    """
    # todo: extend test cases with some nominal durations when timely-beliefs supports these
    #       see https://github.com/SeitaBV/timely-beliefs/issues/13
    vf = GetSensorDataSchema._declared_fields["resolution"]
    deser = vf.deserialize(deserialization_input)
    assert deser == exp_deserialization_output


@pytest.mark.parametrize(
    "deserialization_input, exp_deserialization_output",
    [
        (
            1,
            [1],
        ),
        (
            2.7,
            [2.7],
        ),
        (
            [1],
            [1],
        ),
        (
            [2.7],
            [2.7],
        ),
        (
            [1, None, 3],  # sending a None/null value as part of a list is allowed
            [1, None, 3],
        ),
        (
            [None],  # sending a None/null value as part of a list is allowed
            [None],
        ),
    ],
)
def test_value_field_deserialization(
    deserialization_input,
    exp_deserialization_output,
):
    """Testing straightforward cases"""
    vf = PostSensorDataSchema._declared_fields["values"]
    deser = vf.deserialize(deserialization_input)
    assert deser == exp_deserialization_output


@pytest.mark.parametrize(
    "serialization_input, exp_serialization_output",
    [
        (
            1,
            [1],
        ),
        (
            2.7,
            [2.7],
        ),
    ],
)
def test_value_field_serialization(
    serialization_input,
    exp_serialization_output,
):
    """Testing straightforward cases"""
    vf = SingleValueField()
    ser = vf.serialize("values", {"values": serialization_input})
    assert ser == exp_serialization_output


@pytest.mark.parametrize(
    "deserialization_input, error_msg",
    [
        (
            ["three", 4],
            "Not a valid number",
        ),
        (
            "3, 4",
            "Not a valid number",
        ),
        (
            None,
            "may not be null",  # sending a single None/null value is not allowed
        ),
    ],
)
def test_value_field_invalid(deserialization_input, error_msg):
    sf = SingleValueField()
    with pytest.raises(ValidationError) as ve:
        sf.deserialize(deserialization_input)
    assert error_msg in str(ve)


# knowledge time 2016-01-01T12:00+01
@pytest.mark.parametrize(
    "now, expected_staleness, expected_stale",
    [
        (
            # Knowledge time 12 hours from now
            "2016-01-01T00:00+01",
            None,  # Not known yet
            True,
        ),
        (
            # Knowledge time 12 hours and 18 minutes ago
            "2016-01-02T00:18+01",
            timedelta(hours=12, minutes=18),
            True,
        ),
        (
            # Knowledge time 1 day and 12 hours ago
            "2016-01-03T00:00+01",
            timedelta(days=1, hours=12),
            True,
        ),
        (
            # Knowledge time 1 min ago
            "2016-01-01T12:01+01",
            timedelta(minutes=1),
            False,
        ),
    ],
)
def test_get_status_single_source(
    add_market_prices,
    now,
    expected_staleness,
    expected_stale,
):
    sensor = add_market_prices["epex_da"]
    staleness_search = dict()

    now = pd.Timestamp(now)
    stalenesses = get_stalenesses(
        sensor=sensor, staleness_search=staleness_search, now=now
    )
    if stalenesses is not None:
        stalenesses.pop("forecaster", None)

    source_type_of_interest = "reporter"

    if expected_staleness is None:
        assert stalenesses is None
    else:
        assert stalenesses[source_type_of_interest] == (mock.ANY, expected_staleness)

    status_specs = {
        "staleness_search": staleness_search,
        "max_staleness": "PT1H",
        "max_future_staleness": "-PT12H",
    }
    assert StatusSchema().load(status_specs)

    sensor_statuses = get_statuses(
        sensor=sensor,
        status_specs=status_specs,
        now=now,
    )

    if not expected_staleness:
        return  # the following

    sensor_statuses = [
        status
        for status in sensor_statuses
        if status["source_type"] == source_type_of_interest
    ]
    sensor_status = sensor_statuses[0]

    assert sensor_status["staleness"] == expected_staleness
    assert sensor_status["stale"] == expected_stale
    if stalenesses is None:
        assert sensor_status["source_type"] is None
    else:
        assert sensor_status["source_type"] == source_type_of_interest


# both sources have the same data
# max_staleness for forecaster is 12 hours
# max_staleness for reporter is 1 day
@pytest.mark.parametrize(
    "now, expected_forecaster_staleness, expected_forecaster_stale, expect_forecaster_reason, expected_reporter_staleness, expected_reporter_stale, expect_reporter_reason",
    [
        (
            # Both stale
            # Last event start at 2016-01-02T23:00+01 10 hours from now,
            # with knowledge time 2016-01-01T12:00+01, 1 day 1 hour ago
            "2016-01-02T13:00+01",
            timedelta(hours=10),
            True,
            "most recent data is 10 hours in the future, but should be more than 12 hours in the future",
            timedelta(days=1, hours=1),
            True,
            "most recent data is 1 day and 1 hour old, but should not be more than 1 day old",
        ),
        (
            # Both not stale
            # Last event start at 2016-01-02T23:00+01 13 hours from now,
            # with knowledge time 2016-01-01T12:00+01, 22 hours ago
            "2016-01-02T10:00+01",
            timedelta(hours=13),
            False,
            "most recent data is 13 hours in the future, which is not less than 12 hours in the future",
            timedelta(hours=22),
            False,
            "most recent data is 22 hours old, which is not more than 1 day old",
        ),
        (
            # Reporter not stale, forecaster stale
            # Last event start at 2016-01-02T23:00+01,
            # with knowledge time 2016-01-01T12:00+01, 1 day ago
            "2016-01-02T12:00+01",
            timedelta(hours=11),
            True,
            "most recent data is 11 hours in the future, but should be more than 12 hours in the future",
            timedelta(days=1),
            False,
            "most recent data is 1 day old, which is not more than 1 day old",
        ),
        (
            # Both stale, no data in the future
            # Last event start at 2016-01-02T23:00+01,
            # with knowledge time 2016-01-01T12:00+01, 2 days ago
            "2016-01-03T12:00+01",
            None,
            True,
            "Found no future data which this source should have",
            timedelta(days=2),
            True,
            "most recent data is 2 days old, but should not be more than 1 day old",
        ),
    ],
)
def test_get_status_multi_source(
    add_market_prices,
    now,
    expected_forecaster_staleness,
    expected_forecaster_stale,
    expect_forecaster_reason,
    expected_reporter_staleness,
    expected_reporter_stale,
    expect_reporter_reason,
):
    sensor = add_market_prices["epex_da"]
    now = pd.Timestamp(now)

    sensor_statuses = get_statuses(
        sensor=sensor,
        now=now,
    )
    for sensor_status in sensor_statuses:
        if sensor_status["source_type"] == "reporter":
            assert sensor_status["staleness"] == expected_reporter_staleness
            assert sensor_status["stale"] == expected_reporter_stale
            assert sensor_status["reason"] == expect_reporter_reason
        if sensor_status["source_type"] == "forecaster":
            assert sensor_status["staleness"] == expected_forecaster_staleness
            assert sensor_status["stale"] == expected_forecaster_stale
            assert sensor_status["reason"] == expect_forecaster_reason


@pytest.mark.parametrize(
    "source_type, now, expected_staleness, expected_stale, expected_stale_reason",
    [
        # sensor resolution is 15 min
        (
            "demo script",
            # Last event start (in the past) at 2015-01-02T07:45+01, with knowledge time 2015-01-02T08:00+01, 29 minutes ago
            "2015-01-02T08:29+01",
            timedelta(minutes=29),
            False,
            "not more than 30 minutes old",
        ),
        (
            "demo script",
            # Last event start (in the past) at 2015-01-02T07:45+01, with knowledge time 2015-01-02T08:00+01, 31 minutes ago
            "2015-01-02T08:31+01",
            timedelta(minutes=31),
            True,
            "more than 30 minutes old",
        ),
        (
            "scheduler",
            # Last event start (in the future) at 2016-01-02T07:45+01, in 24 hours 45 minutes
            "2016-01-01T07:00+01",
            timedelta(minutes=24 * 60 + 45),
            False,
            "not less than 12 hours in the future",
        ),
    ],
)
def test_get_status_no_status_specs(
    capacity_sensors,
    source_type,
    now,
    expected_staleness,
    expected_stale,
    expected_stale_reason,
):
    sensor = capacity_sensors["production"]
    now = pd.Timestamp(now)
    sensor_statuses = get_statuses(
        sensor=sensor,
        status_specs=None,
        now=now,
    )

    assert source_type in [ss["source_type"] for ss in sensor_statuses]
    for sensor_status in sensor_statuses:
        if sensor_status["source_type"] == source_type:
            assert sensor_status["staleness"] == expected_staleness
            assert sensor_status["stale"] == expected_stale
            assert expected_stale_reason in sensor_status["reason"]


def test_asset_sensors_metadata_old_sensors_to_show_format(db, add_weather_sensors):
    """
    Regression test: asset status page crashed with KeyError 'sensors' when sensors_to_show
    contained the old format with a singular 'sensor' key, e.g. {"title": "Prices", "sensor": 42}.
    """
    asset = add_weather_sensors["asset"]
    wind_sensor = add_weather_sensors["wind"]
    temperature_sensor = add_weather_sensors["temperature"]

    # Flush to ensure sensors have database IDs before using them.
    db.session.flush()

    # Use the old format: one entry with plural "sensors" and one with singular "sensor"
    asset.sensors_to_show = [
        {"title": "Group", "sensors": [wind_sensor.id, temperature_sensor.id]},
        {"title": "Solo", "sensor": wind_sensor.id},
    ]
    db.session.add(asset)

    # Should not raise a KeyError
    status_data = get_asset_sensors_metadata(asset=asset)

    sensor_ids = [s["id"] for s in status_data]
    assert wind_sensor.id in sensor_ids
    assert temperature_sensor.id in sensor_ids

    # Reset module-scoped fixture state so later tests are not affected.
    asset.sensors_to_show = []


def test_asset_sensors_metadata_skips_fixed_value_sensors(db, add_weather_sensors):
    """
    Regression test: the status page listed the fixed-value sensors that stand in for flex-config quantities,
    and then queried the status endpoint for their negative IDs, which cannot resolve to a sensor.
    """
    asset = add_weather_sensors["asset"]
    wind_sensor = add_weather_sensors["wind"]

    # Flush to ensure the asset and its sensors have database IDs before referring to them.
    db.session.flush()

    asset.flex_context = {"site-power-capacity": "1 MW"}
    asset.sensors_to_show = [
        {"title": "Wind", "sensor": wind_sensor.id},
        {
            "title": "Capacity",
            "plots": [{"asset": asset.id, "flex-context": "site-power-capacity"}],
        },
    ]
    db.session.add(asset)

    status_data = get_asset_sensors_metadata(asset=asset)

    sensor_ids = [s["id"] for s in status_data]
    assert wind_sensor.id in sensor_ids
    assert not [sensor_id for sensor_id in sensor_ids if sensor_id < 0]

    # Reset module-scoped fixture state so later tests are not affected.
    asset.sensors_to_show = []
    asset.flex_context = {}


def test_sensor_status_tolerates_a_flex_context_sensor_that_is_gone(
    db, mock_get_statuses, add_weather_sensors
):
    """A flex-context can refer to a sensor which no longer exists, and the status page still has to load.

    References to a deleted sensor are cleaned up when the sensor is deleted through the code,
    so a sensor removed directly in the database leaves them behind.
    """
    asset = add_weather_sensors["asset"]
    wind_sensor = add_weather_sensors["wind"]

    # Flush to ensure the asset and its sensors have database IDs before referring to them.
    db.session.flush()

    sensor_that_is_gone = 10**6  # No sensor has this id.
    asset.flex_context = {
        "consumption-price": {"sensor": sensor_that_is_gone},
        "production-price": {"sensor": wind_sensor.id},
    }
    asset.sensors_to_show = [{"title": "Wind", "sensor": wind_sensor.id}]
    db.session.add(asset)

    status_data = get_asset_sensors_metadata(asset=asset)
    sensor_ids = [sensor["id"] for sensor in status_data]
    assert wind_sensor.id in sensor_ids
    assert sensor_that_is_gone not in sensor_ids

    # The relation of each sensor to the asset names the fields that refer to it,
    # which is where a field without a sensor used to bring the page down.
    mock_get_statuses.return_value = [{"staleness": None, "staleness_since": None}]
    statuses = serialize_sensor_status_data(sensor=wind_sensor, asset=asset)
    assert statuses, "the sensor reported no status at all"
    for status in statuses:
        assert "flex context (production-price)" in status["relation"]
        assert "consumption-price" not in status["relation"]

    # Reset module-scoped fixture state so later tests are not affected.
    asset.sensors_to_show = []
    asset.flex_context = {}


def test_asset_sensors_metadata(
    db, mock_get_statuses, add_weather_sensors, add_battery_assets
):
    """
    Test the function to build status metadata structure, using a weather station asset.
    We include the sensor of a different asset (a battery) via the flex context
    (as production price, does not make too much sense actually).
    One sensor which the asset already includes is also set in the context as inflexible device,
    so we can test if the relationship tagging works for that as well.
    """
    asset = add_weather_sensors["asset"]
    battery_asset = add_battery_assets["Test battery"]
    wind_sensor, temperature_sensor = (
        add_weather_sensors["wind"],
        add_weather_sensors["temperature"],
    )

    production_price_sensor = Sensor(
        name="production price",
        generic_asset=battery_asset,
        event_resolution=timedelta(minutes=5),
        unit="EUR/MWh",
    )
    db.session.add(production_price_sensor)
    db.session.flush()

    asset.flex_context["production-price"] = {"sensor": production_price_sensor.id}
    asset.flex_context["inflexible-device-sensors"] = [temperature_sensor.id]
    db.session.add(asset)

    wind_speed_res, temperature_res = {"staleness": True}, {"staleness": False}
    production_price_res = {"staleness": True}
    mock_get_statuses.side_effect = (
        [wind_speed_res],
        [temperature_res],
        [production_price_res],
    )

    status_data = get_asset_sensors_metadata(asset=asset)

    assert status_data != [
        {
            "name": "wind speed",
            "id": wind_sensor.id,
            "asset_name": asset.name,
        },
        {
            "name": "temperature",
            "id": temperature_sensor.id,
            "asset_name": asset.name,
        },
        {
            "name": "production price",
            "id": production_price_sensor.id,
            "asset_name": battery_asset.name,
        },
    ]

    # Make sure the Wind speed is not in the sensor data as it is not in sensors_to_show or flex-context
    assert status_data == [
        {
            "name": "temperature",
            "id": temperature_sensor.id,
            "asset_name": asset.name,
        },
        {
            "name": "production price",
            "id": production_price_sensor.id,
            "asset_name": battery_asset.name,
        },
    ]


def test_build_asset_jobs_data(db, app, add_battery_assets, clean_redis):
    """Check that we get scheduling, forecasting and reporting jobs."""
    battery_asset = add_battery_assets["Test battery"]
    battery = battery_asset.sensors[0]
    tz = pytz.timezone("Europe/Amsterdam")
    start, end = tz.localize(datetime(2015, 1, 2)), tz.localize(datetime(2015, 1, 3))

    scheduling_job = create_scheduling_job(
        asset_or_sensor=battery,
        start=start,
        end=end,
        belief_time=start,
        resolution=timedelta(minutes=15),
    )
    pipeline = TrainPredictPipeline(
        config={
            "train-start": "2015-01-01T00:00:00+00:00",
            "retrain-frequency": "PT1H",
        }
    )
    pipeline_returns = pipeline.compute(
        as_job=True,
        parameters={
            "sensor": battery.id,
            "start": as_server_time(datetime(2015, 1, 1, 6)).isoformat(),
            "end": as_server_time(datetime(2015, 1, 1, 7)).isoformat(),
            "max-forecast-horizon": "PT1H",
            "forecast-frequency": "PT1H",
        },
    )
    forecasting_job = app.queues["forecasting"].fetch_job(pipeline_returns["job_id"])
    reporting_job = app.queues["reporting"].enqueue(sum, [1, 2])
    reporting_job.meta["exception"] = "report failed"
    reporting_job.save_meta()
    reporting_job.set_status(JobStatus.FAILED)
    app.job_map.add(
        battery.id,
        reporting_job.id,
        queue="reporting",
        asset_or_sensor_type="sensor",
    )

    jobs_data = build_asset_jobs_data(battery_asset)
    forecasting_jobs_data = [j for j in jobs_data if j["queue"] == "forecasting"]
    scheduling_jobs_data = [j for j in jobs_data if j["queue"] == "scheduling"]
    reporting_jobs_data = [j for j in jobs_data if j["queue"] == "reporting"]
    assert len(forecasting_jobs_data) == 1
    assert scheduling_jobs_data
    assert len(reporting_jobs_data) == 1
    # A job that failed before every queue stored a summary holds a bare message, which is shown as is.
    assert reporting_jobs_data[0]["err"] == "Reporting job failed with report failed"
    scheduling_job_ids = set()
    for job_data in jobs_data:
        metadata = json.loads(job_data["metadata"])
        if job_data["queue"] == "forecasting":
            assert metadata["job_id"] == forecasting_job.id
            assert job_data["entity"] == f"sensor: {battery.name} (Id: {battery.id})"
            assert job_data["status"] == "queued"
        elif job_data["queue"] == "scheduling":
            scheduling_job_ids.add(metadata["job_id"])
            assert job_data["status"] == "queued"
        else:
            assert metadata["job_id"] == reporting_job.id
            assert job_data["status"] == JobStatus.FAILED

    assert scheduling_job.id in scheduling_job_ids

    # Clean up queues
    app.queues["scheduling"].empty()
    app.queues["forecasting"].empty()
    app.queues["reporting"].empty()
    assert app.queues["scheduling"].count == 0
    assert app.queues["forecasting"].count == 0
    assert app.queues["reporting"].count == 0


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_build_asset_jobs_data_includes_child_assets(
    db, app, add_battery_assets, clean_redis, requesting_user
):
    """A parent asset reports the jobs of its children too, unless asked not to.

    The jobs of the assets below are listed as far as the current user may read those assets, so this runs as the user owning them.
    """
    battery_asset = add_battery_assets["Test battery"]
    building_asset = battery_asset.parent_asset
    battery = battery_asset.sensors[0]
    tz = pytz.timezone("Europe/Amsterdam")
    start, end = tz.localize(datetime(2015, 1, 2)), tz.localize(datetime(2015, 1, 3))

    scheduling_job = create_scheduling_job(
        asset_or_sensor=battery,
        start=start,
        end=end,
        belief_time=start,
        resolution=timedelta(minutes=15),
    )

    jobs_data = build_asset_jobs_data(building_asset)
    assert scheduling_job.id in {
        json.loads(job_data["metadata"])["job_id"] for job_data in jobs_data
    }, "the building lists the job triggered on the battery below it"
    reported_job = [
        job_data for job_data in jobs_data if job_data["job_id"] == scheduling_job.id
    ][0]
    assert (reported_job["asset_id"], reported_job["asset_name"]) == (
        battery_asset.id,
        battery_asset.name,
    ), "a job on a sensor names the asset that sensor belongs to, which its entity does not say"

    own_jobs_data = build_asset_jobs_data(building_asset, include_child_assets=False)
    assert scheduling_job.id not in {
        json.loads(job_data["metadata"])["job_id"] for job_data in own_jobs_data
    }, "the building lists only its own jobs when the child assets are left out"

    # Clean up queues
    app.queues["scheduling"].empty()
    assert app.queues["scheduling"].count == 0


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_build_asset_jobs_data_reports_current_status(
    db, app, add_battery_assets, clean_redis, requesting_user
):
    """A job's status change shows on the very next listing, paginated or not."""
    asset = add_battery_assets["Test battery"]
    job = app.queues["scheduling"].enqueue(sum, [1, 2])
    app.job_map.add(asset.id, job.id, "scheduling", "asset")

    assert build_asset_jobs_data(asset)[0]["status"] == JobStatus.QUEUED
    page, total_jobs, filtered_jobs = build_asset_jobs_data(asset, page=1)
    assert page[0]["status"] == JobStatus.QUEUED
    assert total_jobs == filtered_jobs == 1

    job.set_status(JobStatus.FAILED)

    assert build_asset_jobs_data(asset)[0]["status"] == JobStatus.FAILED
    page, _, _ = build_asset_jobs_data(asset, page=1)
    assert page[0]["job_id"] == job.id
    assert page[0]["status"] == JobStatus.FAILED

    app.queues["scheduling"].empty()


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
@pytest.mark.parametrize("page", [None, 1])
def test_build_asset_jobs_data_takes_a_fixed_number_of_round_trips(
    db, app, add_battery_assets, clean_redis, requesting_user, page
):
    """Listing the jobs of an asset tree costs as many Redis round trips as listing those of its top asset alone.

    The indexes of every asset and sensor in every queue are read at once, rather than a few round trips each.
    Commands sent in a pipeline share one round trip, so only direct commands and pipelines are counted.
    """
    battery_asset = add_battery_assets["Test battery"]
    building_asset = battery_asset.parent_asset
    assert (
        battery_asset.sensors
    ), "the child asset has sensors whose indexes are read too"
    for asset_with_job in (building_asset, battery_asset):
        job = app.queues["scheduling"].enqueue(sum, [1, 2])
        app.job_map.add(asset_with_job.id, job.id, "scheduling", "asset")

    def count_round_trips(include_child_assets: bool) -> tuple[int, list[str]]:
        connection = app.job_map.connection
        with (
            mock.patch.object(
                connection, "execute_command", wraps=connection.execute_command
            ) as direct_commands,
            mock.patch.object(
                connection, "pipeline", wraps=connection.pipeline
            ) as pipelines,
        ):
            result = build_asset_jobs_data(
                building_asset, include_child_assets=include_child_assets, page=page
            )
        jobs_data = result if page is None else result[0]
        return direct_commands.call_count + pipelines.call_count, sorted(
            job_data["job_id"] for job_data in jobs_data
        )

    own_round_trips, own_jobs = count_round_trips(include_child_assets=False)
    tree_round_trips, tree_jobs = count_round_trips(include_child_assets=True)

    assert len(own_jobs) == 1 and len(tree_jobs) == 2
    assert tree_round_trips == own_round_trips

    app.queues["scheduling"].empty()


def _sensor(unit: str, resolution: timedelta, cell_method: str | None):
    """A sensor stand-in, with the attribute `cell-method` only if given."""
    return SimpleNamespace(
        id=1,
        unit=unit,
        event_resolution=resolution,
        get_attribute=lambda key, default=None: (
            cell_method if key == "cell-method" and cell_method else default
        ),
    )


@pytest.mark.parametrize(
    "posted_unit, sensor_unit, as_sum, otherwise",
    [
        # kWh to a kW sensor: converted over the posted hour (4 kW), then repeated (or split, if the kW are a ramp)
        ("kWh", "kW", 1, 4),
        # kW to a kWh sensor: repeated, then converted per quarter-hour (1 kWh each), whatever the sensor says
        ("kW", "kWh", 1, 1),
        ("kW", "kW", 1, 4),  # a flow is repeated; a ramp (sum) is split
        # kWh to a kWh sensor: split only if the sensor records changes over the interval (a meter); a level is repeated
        ("kWh", "kWh", 1, 4),
        ("MWh", "kWh", 1000, 4000),  # converted first (4000 kWh)
        (
            "EUR/MWh",
            "EUR/MWh",
            1,
            4,
        ),  # a price is repeated; a price change (sum) is split
    ],
)
@pytest.mark.parametrize("cell_method", ["sum", None])
def test_convert_and_upsample_one_hourly_value(
    posted_unit, sensor_unit, as_sum, otherwise, cell_method
):
    """One value of 4, posted for 1 hour to a sensor with a 15-minute resolution.

    Without `cell-method: sum`, values are taken to be levels, flows or prices (such as state-of-charge targets), as before #2841:
    they are repeated, not split. With it, they are split, in any unit.
    """
    data = dict(
        values=[4.0],
        unit=posted_unit,
        duration=timedelta(hours=1),
        sensor=_sensor(sensor_unit, timedelta(minutes=15), cell_method),
    )
    data = PostSensorDataSchema.possibly_convert_and_upsample_values(data)
    expected = as_sum if cell_method == "sum" else otherwise
    assert list(data["values"]) == pytest.approx([expected] * 4)


def _quarter_hourly_bdf(
    values: list[float], horizon: bool = False
) -> tb.BeliefsDataFrame:
    """Four values for the quarter-hours of one hour, recorded by one source.

    At one belief time, as a POST with a prior (or neither prior nor horizon) gives, or with a belief horizon of 0.
    """
    timing = (
        dict(belief_horizon=timedelta(0))
        if horizon
        else dict(belief_time=pd.Timestamp("2026-01-02 00:00", tz="UTC"))
    )
    return tb.BeliefsDataFrame(
        pd.DataFrame(
            dict(
                event_start=pd.date_range(
                    "2026-01-01 00:00", periods=len(values), freq="15min", tz="UTC"
                ),
                source=tb.BeliefSource(name="test source"),
                cumulative_probability=0.5,
                event_value=values,
                **timing,
            )
        ),
        sensor=tb.Sensor(name="posted", event_resolution=timedelta(minutes=15)),
    )


def _post_finer(values, posted_unit, sensor, horizon=False):
    """Run the conversion and downsampling steps of a POST of quarter-hourly values to an hourly sensor."""
    data = dict(
        values=list(values),
        unit=posted_unit,
        duration=timedelta(hours=1),
        sensor=sensor,
    )
    method = downsampling_method(sensor, posted_unit)
    data = PostSensorDataSchema.possibly_convert_and_upsample_values(data)
    return PostSensorDataSchema.possibly_downsample_bdf(
        _quarter_hourly_bdf(list(data["values"]), horizon=horizon),
        timedelta(hours=1),
        method=method,
    )


@pytest.mark.parametrize(
    "posted_unit, sensor_unit, as_sum, otherwise",
    [
        # kWh to a kWh sensor: summed only if the sensor records changes over the interval (a meter); a level is averaged
        ("kWh", "kWh", 4, 1),
        # kW to a kWh sensor: converted per quarter-hour (1 kW for 15 minutes is 0.25 kWh), then summed, whatever the sensor says
        ("kW", "kWh", 1, 1),
        ("MWh", "kWh", 4000, 1000),  # converted first (1000 kWh each)
        ("kW", "kW", 4, 1),  # a flow is averaged; a ramp (sum) is summed
        (
            "EUR/MWh",
            "EUR/MWh",
            4,
            1,
        ),  # a price is averaged; a price change (sum) is summed
    ],
)
@pytest.mark.parametrize("cell_method", ["sum", None])
def test_convert_and_downsample_four_quarter_hourly_values(
    posted_unit, sensor_unit, as_sum, otherwise, cell_method
):
    """Four values of 1, posted for the quarter-hours of one hour to a sensor with an hourly resolution."""
    bdf = _post_finer(
        [1.0] * 4, posted_unit, _sensor(sensor_unit, timedelta(hours=1), cell_method)
    )
    expected = as_sum if cell_method == "sum" else otherwise
    assert list(bdf["event_value"]) == pytest.approx([expected])


@pytest.mark.parametrize("cell_method, expected", [("sum", 4), ("mean", 1), (None, 1)])
def test_values_posted_with_a_horizon_are_aggregated(cell_method, expected):
    """Posted with a horizon, each value has its own belief time; they are still aggregated into one value per hour.

    Summing them raised NotImplementedError, and averaging them left four quarter-hourly values on the hourly sensor.
    """
    bdf = _post_finer(
        [1.0] * 4, "kWh", _sensor("kWh", timedelta(hours=1), cell_method), horizon=True
    )
    assert list(bdf["event_value"]) == pytest.approx([expected])


@pytest.mark.parametrize(
    "values, expected",
    [([1.0, None, 1.0, 1.0], [0.75]), ([None] * 4, []), ([0.0] * 4, [0])],
)
@pytest.mark.parametrize("horizon", [False, True])
def test_missing_flows_are_not_a_total_of_zero(values, expected, horizon):
    """kW posted per quarter-hour to an hourly kWh sensor: an hour without any value gets none, and other hours sum what there is."""
    bdf = _post_finer(
        values, "kW", _sensor("kWh", timedelta(hours=1), None), horizon=horizon
    )
    assert list(bdf["event_value"]) == pytest.approx(expected)
    assert bdf.event_resolution == timedelta(hours=1)


@pytest.mark.parametrize("resolution", [timedelta(minutes=15), timedelta(hours=1)])
@pytest.mark.parametrize("cell_method", ["mean", "point", "maximum"])
def test_a_flow_cannot_be_posted_to_a_level(resolution, cell_method):
    """kW posted to a kWh sensor whose values are not changes over the interval (such as a state of charge) is refused."""
    sensor = _sensor("kWh", resolution, cell_method)
    with pytest.raises(ValidationError, match="cannot be converted"):
        sums_values(sensor, "kW")


def test_an_unknown_cell_method_is_refused():
    """A typo is not taken as the default: posting to the sensor is refused, naming the attribute and its values."""
    sensor = _sensor("kWh", timedelta(minutes=15), "stock_change")
    with pytest.raises(ValidationError, match="'cell-method'.*sum, mean, maximum"):
        sums_values(sensor, "kWh")


@pytest.mark.parametrize(
    "unit, cell_method, coarser, finer",
    [
        # a change over the interval (sum): split when posted coarser, summed when posted finer, in any unit
        ("kWh", "sum", 1, 12),  # a meter
        ("m³", "sum", 1, 12),
        ("kW", "sum", 1, 12),  # a ramp
        ("EUR/MWh", "sum", 1, 12),  # a price change
        ("°C", "sum", 1, 12),  # a temperature change
        # a level (mean): repeated and averaged
        ("kWh", "mean", 4, 3),  # state-of-charge targets
        ("EUR/MWh", "mean", 4, 3),  # a price
        # a flow (mean): repeated and averaged
        ("kW", "mean", 4, 3),
        ("m³/h", "mean", 4, 3),
        # bounds over the interval: repeated, and the maximum or minimum
        ("m/s", "maximum", 4, 6),  # wind gusts
        ("°C", "minimum", 4, 1),
        # an instant: repeated, and the last value in each interval
        ("°C", "point", 4, 4),
    ],
)
def test_cell_method_examples(unit, cell_method, coarser, finer):
    """Each example, posted coarser (one value of 4 for an hour, to a 15-minute sensor) and finer (1, 6, 1 and 4 per quarter-hour,
    to an hourly sensor), in the same unit as the sensor's."""
    data = dict(
        values=[4.0],
        unit=unit,
        duration=timedelta(hours=1),
        sensor=_sensor(unit, timedelta(minutes=15), cell_method),
    )
    data = PostSensorDataSchema.possibly_convert_and_upsample_values(data)
    assert list(data["values"]) == pytest.approx([coarser] * 4)

    bdf = _post_finer(
        [1.0, 6.0, 1.0, 4.0], unit, _sensor(unit, timedelta(hours=1), cell_method)
    )
    assert list(bdf["event_value"]) == pytest.approx([finer])
    assert bdf.event_resolution == timedelta(hours=1)


def test_bounds_posted_with_a_horizon_are_aggregated():
    bdf = _post_finer(
        [1.0, 6.0, 1.0, 4.0],
        "m/s",
        _sensor("m/s", timedelta(hours=1), "maximum"),
        horizon=True,
    )
    assert list(bdf["event_value"]) == pytest.approx([6.0])


@pytest.mark.parametrize(
    "key, value, error",
    [
        ("cell-method", "sum", None),
        ("cell-method", "point", None),
        ("cell-method", "stock-change", "Unknown value for 'cell-method'"),
        (
            "cell_method",
            "sum",
            "did you mean 'cell-method'",
        ),  # a typo in the key is not silently ignored
        ("Cell-Method", "sum", "did you mean 'cell-method'"),
        ("consumption_is_positive", True, None),
    ],
)
def test_cell_method_is_validated_as_a_sensor_attribute(key, value, error):
    from flexmeasures.data.schemas.attributes import validate_special_attributes

    if error is None:
        validate_special_attributes(key, value)
    else:
        with pytest.raises(ValidationError, match=error):
            validate_special_attributes(key, value)
