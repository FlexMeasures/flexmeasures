from datetime import timedelta
import math

from flask import url_for
import pytest
from isodate import parse_datetime, parse_duration

import pandas as pd
from timely_beliefs import NominalDuration
from rq.job import Job
from unittest.mock import patch

from flexmeasures.api.v3_0.tests.utils import message_for_trigger_schedule
from flexmeasures.data.models.generic_assets import GenericAsset
from flexmeasures.data.models.planning.utils import evaluate_curve, get_power_values
from flexmeasures.data.models.time_series import Sensor, TimedBelief
from flexmeasures.utils.job_utils import work_on_rq
from flexmeasures.data.services.scheduling import (
    handle_scheduling_exception,
    get_data_source_for_job,
)
from flexmeasures.data.schemas.scheduling import ScheduleSignConvention
from flexmeasures.utils.calculations import integrate_time_series


@pytest.mark.parametrize(
    "message, asset_name",
    [
        (message_for_trigger_schedule(resolution="PT1H"), "Test battery"),
        (
            message_for_trigger_schedule(resolution="PT1H", with_targets=True),
            "Test charging station",
        ),
        (
            message_for_trigger_schedule(
                resolution="PT1H", with_targets=True, use_time_window=True
            ),
            "Test charging station",
        ),
    ],
)
@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_trigger_and_get_schedule(
    app,
    add_market_prices_fresh_db,
    add_battery_assets_fresh_db,
    battery_soc_sensor_fresh_db,
    add_charging_station_assets_fresh_db,
    keep_scheduling_queue_empty,
    message,
    asset_name,
    requesting_user,
):  # noqa: C901
    # Include the price sensor and site-power-capacity in the flex-context explicitly, to test deserialization
    price_sensor_id = add_market_prices_fresh_db["epex_da"].id
    message["flex-context"] = {
        "consumption-price": {"sensor": price_sensor_id},
        "production-price": {"sensor": price_sensor_id},
        "site-power-capacity": "1 TW",  # should be big enough to avoid any infeasibilities
    }

    # trigger a schedule through the /sensors/<id>/schedules/trigger [POST] api endpoint
    assert len(app.queues["scheduling"]) == 0

    sensor = (
        Sensor.query.filter(Sensor.name == "power")
        .join(GenericAsset, GenericAsset.id == Sensor.generic_asset_id)
        .filter(GenericAsset.name == asset_name)
        .one_or_none()
    )
    with app.test_client() as client:
        trigger_schedule_response = client.post(
            url_for("SensorAPI:trigger_schedule", id=sensor.id),
            json=message,
        )
        print("Server responded with:\n%s" % trigger_schedule_response.json)
        assert trigger_schedule_response.status_code == 202
        assert (
            trigger_schedule_response.json["job"]
            == trigger_schedule_response.json["schedule"]
        )
        assert trigger_schedule_response.json["results-url"] == url_for(
            "SensorAPI:get_schedule",
            id=sensor.id,
            uuid=trigger_schedule_response.json["schedule"],
        )
        job_id = trigger_schedule_response.json["schedule"]

    # look for scheduling jobs in queue
    assert (
        len(app.queues["scheduling"]) == 1
    )  # only 1 schedule should be made for 1 asset
    job = app.queues["scheduling"].jobs[0]
    assert job.meta["trigger"] == {"origin": "API"}
    print(job.kwargs)
    assert job.kwargs["asset_or_sensor"]["id"] == sensor.id
    assert job.kwargs["start"] == parse_datetime(message["start"])
    assert job.id == job_id

    # process the scheduling queue
    work_on_rq(app.queues["scheduling"], exc_handler=handle_scheduling_exception)
    assert (
        Job.fetch(job_id, connection=app.queues["scheduling"].connection).is_finished
        is True
    )

    # Derive some expectations from the POSTed message
    if "flex-model" not in message:
        start_soc = message["soc-at-start"] / 1000  # in MWh
        roundtrip_efficiency = (
            float(message["roundtrip-efficiency"].replace("%", "")) / 100.0
        )
        storage_efficiency = (
            float(message["storage-efficiency"].replace("%", "")) / 100.0
        )
        soc_targets = message.get("soc-targets")
    else:
        start_soc = message["flex-model"]["soc-at-start"] / 1000  # in MWh
        roundtrip_efficiency = (
            float(message["flex-model"]["roundtrip-efficiency"].replace("%", ""))
            / 100.0
        )
        storage_efficiency = (
            float(message["flex-model"]["storage-efficiency"].replace("%", "")) / 100.0
        )
        soc_targets = message["flex-model"].get("soc-targets")
    resolution = sensor.event_resolution
    if soc_targets:
        # Schedule length may be extended to accommodate targets that lie beyond the schedule's end
        max_target_datetime = max(
            [
                parse_datetime(soc_target.get("datetime", soc_target.get("end")))
                for soc_target in soc_targets
            ]
        )
        expected_length_of_schedule = (
            max(
                parse_duration(message["duration"]),
                max_target_datetime - parse_datetime(message["start"]),
            )
            / resolution
        )
    else:
        expected_length_of_schedule = parse_duration(message["duration"]) / resolution

    # check results are in the database

    # First, make sure the scheduler data source is now there
    job.refresh()  # catch meta info that was added on this very instance
    scheduler_source = get_data_source_for_job(job)
    assert scheduler_source is not None

    # Then, check if the data was created
    power_values = (
        TimedBelief.query.filter(TimedBelief.sensor_id == sensor.id)
        .filter(TimedBelief.source_id == scheduler_source.id)
        .all()
    )
    consumption_schedule = pd.Series(
        [-v.event_value for v in power_values],
        index=pd.DatetimeIndex([v.event_start for v in power_values], freq=resolution),
    )  # For consumption schedules, positive values denote consumption. For the db, consumption is negative
    assert len(consumption_schedule) == expected_length_of_schedule

    # check targets, if applicable
    if soc_targets:
        soc_schedule = integrate_time_series(
            consumption_schedule,
            start_soc,
            up_efficiency=roundtrip_efficiency**0.5,
            down_efficiency=roundtrip_efficiency**0.5,
            storage_efficiency=storage_efficiency,
            decimal_precision=6,
        )
        print(consumption_schedule)
        print(soc_schedule)
        for target in soc_targets:
            assert (
                soc_schedule[target.get("datetime", target.get("end"))]
                == target["value"] / 1000
            )

    # try to retrieve the schedule through the /sensors/<id>/schedules/<job_id> [GET] api endpoint
    get_schedule_response = client.get(
        url_for("SensorAPI:get_schedule", id=sensor.id, uuid=job_id),
        query_string={"duration": "PT48H"},
    )
    print("Server responded with:\n%s" % get_schedule_response.json)
    assert get_schedule_response.status_code == 200
    # assert get_schedule_response.json["type"] == "GetDeviceMessageResponse"
    assert len(get_schedule_response.json["values"]) == expected_length_of_schedule

    # Test that a shorter planning horizon yields the same result for the shorter planning horizon
    get_schedule_response_short = client.get(
        url_for("SensorAPI:get_schedule", id=sensor.id, uuid=job_id),
        query_string={"duration": "PT6H"},
    )
    assert (
        get_schedule_response_short.json["values"]
        == get_schedule_response.json["values"][0:24]
    )

    # Test that a much longer planning horizon yields the same result (when there are only 2 days of prices)
    get_schedule_response_long = client.get(
        url_for("SensorAPI:get_schedule", id=sensor.id, uuid=job_id),
        query_string={"duration": "PT1000H"},
    )
    assert (
        get_schedule_response_long.json["values"][0:192]
        == get_schedule_response.json["values"]
    )


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_trigger_schedule_uses_state_of_charge_sensor_for_soc_at_start(
    app,
    fresh_db,
    add_market_prices_fresh_db,
    add_battery_assets_fresh_db,
    battery_soc_sensor_fresh_db,
    setup_sources_fresh_db,
    keep_scheduling_queue_empty,
    requesting_user,
):
    scheduling_resolution = "PT1H"
    message = message_for_trigger_schedule(resolution=scheduling_resolution)
    message["flex-context"] = {
        "consumption-price": {"sensor": add_market_prices_fresh_db["epex_da"].id},
        "production-price": {"sensor": add_market_prices_fresh_db["epex_da"].id},
        "site-power-capacity": "1 TW",
    }
    message["flex-model"]["state-of-charge"] = {
        "sensor": battery_soc_sensor_fresh_db.id
    }
    message["flex-model"].pop("soc-at-start")

    fresh_db.session.add(
        TimedBelief(
            sensor=battery_soc_sensor_fresh_db,
            source=setup_sources_fresh_db["Seita"],
            event_start=parse_datetime(message["start"]),
            belief_horizon=timedelta(0),
            event_value=50,
        )
    )

    # Also add a production output sensor to verify the production schedule is stored.
    # (Using only a production sensor means the full power profile is stored with sign inverted:
    # production positive, consumption negative.)
    sensor = (
        Sensor.query.filter(Sensor.name == "power")
        .join(GenericAsset, GenericAsset.id == Sensor.generic_asset_id)
        .filter(GenericAsset.name == "Test battery")
        .one_or_none()
    )
    production_output_sensor = Sensor(
        name="production output",
        generic_asset=sensor.generic_asset,
        unit="MW",
        event_resolution=sensor.event_resolution,
    )
    fresh_db.session.add(production_output_sensor)
    fresh_db.session.commit()

    message["flex-model"]["production"] = {"sensor": production_output_sensor.id}

    with app.test_client() as client:
        trigger_schedule_response = client.post(
            url_for("SensorAPI:trigger_schedule", id=sensor.id),
            json=message,
        )
        assert trigger_schedule_response.status_code == 202
        job_id = trigger_schedule_response.json["schedule"]

    work_on_rq(app.queues["scheduling"], exc_handler=handle_scheduling_exception)

    with app.test_client() as client:
        get_soc_schedule_response = client.get(
            url_for(
                "SensorAPI:get_schedule", id=battery_soc_sensor_fresh_db.id, uuid=job_id
            ),
            query_string={"duration": "PT24H"},
        )
        assert get_soc_schedule_response.status_code == 200
        assert get_soc_schedule_response.json["unit"] == "%"
        soc_values = get_soc_schedule_response.json["values"]
        assert soc_values[0] == 50

    # Verify the production output sensor received schedule data.
    # Only the production sensor is defined (no consumption sensor), so the full power profile
    # is stored with inverted sign: production as positive, consumption as negative.
    production_output_sensor = fresh_db.session.get(Sensor, production_output_sensor.id)
    production_beliefs = production_output_sensor.search_beliefs(
        event_starts_after=parse_datetime(message["start"])
    )
    assert len(production_beliefs) == 96  # 24h at 15-min resolution
    assert (
        soc_values[1] - soc_values[0] == -50
    ), "expected SoC to go down in the first hour"
    assert (
        production_beliefs.resample_events(scheduling_resolution).iloc[0].event_value
        > 0
    ), "expected first hour to show positive production"


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_conflicting_consumption_is_positive_attribute_prevents_job_creation(
    app,
    fresh_db,
    add_market_prices_fresh_db,
    add_battery_assets_fresh_db,
    battery_soc_sensor_fresh_db,
    setup_sources_fresh_db,
    keep_scheduling_queue_empty,
    requesting_user,
):
    """Scheduling must be rejected immediately when consumption_is_positive is already set
    to a value that conflicts with the flex-model field used for the sensor.

    Here a sensor that already has ``consumption_is_positive=True`` (consumption sensor) is
    mistakenly referenced under the ``production`` flex-model field. The trigger API should
    raise a ``ValueError`` and return a 422 response, so the job is never created and the
    sensor's belief table remains empty.

    ``force-new-job-creation`` is set to bypass the job-cache, which would otherwise serve the
    cached result of a prior test that ran against the same battery sensor and time window
    (``fresh_db`` resets sensor IDs to the same values each test, producing the same cache key).
    """
    message = message_for_trigger_schedule(resolution="PT1H")
    message["force-new-job-creation"] = True
    message["flex-context"] = {
        "consumption-price": {"sensor": add_market_prices_fresh_db["epex_da"].id},
        "production-price": {"sensor": add_market_prices_fresh_db["epex_da"].id},
        "site-power-capacity": "1 TW",
    }
    message["flex-model"].pop("soc-at-start")
    message["flex-model"]["state-of-charge"] = {
        "sensor": battery_soc_sensor_fresh_db.id
    }

    # Find the main power sensor for the battery.
    power_sensor = (
        Sensor.query.filter(Sensor.name == "power")
        .join(GenericAsset, GenericAsset.id == Sensor.generic_asset_id)
        .filter(GenericAsset.name == "Test battery")
        .one_or_none()
    )

    # Create an output sensor that is pre-marked as a *consumption* sensor.
    # We will then (wrongly) pass it as the `production` field in the flex-model.
    mismatched_sensor = Sensor(
        name="consumption output (misused as production)",
        generic_asset=power_sensor.generic_asset,
        unit="MW",
        event_resolution=power_sensor.event_resolution,
        attributes={"consumption_is_positive": True},  # consumption sensor
    )
    fresh_db.session.add(mismatched_sensor)
    fresh_db.session.add(
        TimedBelief(
            sensor=battery_soc_sensor_fresh_db,
            source=setup_sources_fresh_db["Seita"],
            event_start=parse_datetime(message["start"]),
            belief_horizon=timedelta(0),
            event_value=50,
        )
    )
    fresh_db.session.commit()

    # Reference the consumption-marked sensor under the `production` field — a mismatch.
    message["flex-model"]["production"] = {"sensor": mismatched_sensor.id}

    with app.test_client() as client:
        trigger_response = client.post(
            url_for("SensorAPI:trigger_schedule", id=power_sensor.id),
            json=message,
        )
        # The conflict is detected at trigger time: the API returns 422 immediately,
        # without creating a job.
        assert trigger_response.status_code == 422
        assert "consumption_is_positive" in str(
            trigger_response.json.get("message", "")
        )

    # No beliefs should have been written for the mismatched sensor.
    mismatched_sensor = fresh_db.session.get(Sensor, mismatched_sensor.id)
    saved_beliefs = mismatched_sensor.search_beliefs(
        event_starts_after=parse_datetime(message["start"])
    )
    assert (
        len(saved_beliefs) == 0
    ), "No data should be saved when the attribute conflict is detected at job-creation time"


@pytest.mark.parametrize(
    "context_sensor, asset_sensor, parent_sensor, expect_sensor",
    [
        # Only context sensor present, use it
        ("epex_da", None, None, "epex_da"),
        # Only asset sensor present, use it
        (None, "epex_da", None, "epex_da"),
        # Have sensors both in context and on asset, use from context
        ("epex_da_production", "epex_da", None, "epex_da_production"),
        # No sensor in context or asset, use from parent asset
        (None, None, "epex_da", "epex_da"),
        # No sensor in context, have sensor on asset and parent asset, use from asset
        (None, "epex_da", "epex_da_production", "epex_da"),
    ],
)
@pytest.mark.parametrize(
    "sensor_type",
    [
        "consumption",
        "production",
    ],
)
@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_price_sensor_priority(
    app,
    fresh_db,
    add_market_prices_fresh_db,
    add_battery_assets_fresh_db,
    battery_soc_sensor_fresh_db,
    add_charging_station_assets_fresh_db,
    keep_scheduling_queue_empty,
    context_sensor,
    asset_sensor,
    parent_sensor,
    expect_sensor,
    sensor_type,
    requesting_user,
):  # noqa: C901
    message, asset_name = message_for_trigger_schedule(), "Test battery"
    message["force_new_job_creation"] = True

    sensor_types = ["consumption", "production"]
    other_sensors = {
        name: other_name
        for name, other_name in zip(sensor_types, reversed(sensor_types))
    }
    used_sensor, unused_sensor = (
        f"{sensor_type}-price",
        f"{other_sensors[sensor_type]}-price",
    )

    sensor_attribute = f"{sensor_type}-price"
    # preparation: ensure the asset actually has the price sensor set in its flex_context
    if asset_sensor:
        price_sensor_id = add_market_prices_fresh_db[asset_sensor].id
        battery_asset = add_battery_assets_fresh_db[asset_name]
        battery_asset.flex_context[sensor_attribute] = {"sensor": price_sensor_id}
        fresh_db.session.add(battery_asset)
    if parent_sensor:
        price_sensor_id = add_market_prices_fresh_db[parent_sensor].id
        building_asset = add_battery_assets_fresh_db["Test building"]
        building_asset.flex_context[sensor_attribute] = {"sensor": price_sensor_id}
        fresh_db.session.add(building_asset)

    # Adding unused sensor to context (e.g. consumption price sensor if we test production sensor)
    message["flex-context"] = {
        unused_sensor: {"sensor": add_market_prices_fresh_db["epex_da"].id},
        "site-power-capacity": "1 TW",  # should be big enough to avoid any infeasibilities
    }
    if context_sensor:
        price_sensor_id = add_market_prices_fresh_db[context_sensor].id
        message["flex-context"][used_sensor] = {"sensor": price_sensor_id}

    # trigger a schedule through the /sensors/<id>/schedules/trigger [POST] api endpoint
    assert len(app.queues["scheduling"]) == 0

    sensor = (
        Sensor.query.filter(Sensor.name == "power")
        .join(GenericAsset, GenericAsset.id == Sensor.generic_asset_id)
        .filter(GenericAsset.name == asset_name)
        .one_or_none()
    )
    with app.test_client() as client:
        trigger_schedule_response = client.post(
            url_for("SensorAPI:trigger_schedule", id=sensor.id),
            json=message,
        )
        print("Server responded with:\n%s" % trigger_schedule_response.json)
        assert trigger_schedule_response.status_code == 202

    # Patch TimedBelief.search method
    with patch.object(
        TimedBelief, "search", side_effect=TimedBelief.search
    ) as patched_search_beliefs:
        work_on_rq(app.queues["scheduling"], exc_handler=handle_scheduling_exception)

        expect_price_sensor_id = add_market_prices_fresh_db[expect_sensor].id
        # TimedBelief.search is called twice for a price sensor: 1st call has consumption price sensor, 2nd call has production price sensor
        call_num = 0 if sensor_type == "consumption" else 1
        call_args = patched_search_beliefs.call_args_list[call_num]
        searched_sensors = call_args[0]
        assert searched_sensors[0].id == expect_price_sensor_id


@pytest.mark.parametrize(
    "context_sensor_num, asset_sensor_num, parent_sensor_num, expect_sensor_num",
    [
        # Sensors are present in context and parent, use from context
        (1, 0, 2, 1),
        # No sensors in context, have in asset and parent, use asset sensors
        (0, 1, 2, 1),
        # No sensors in context and asset, use from parent asset
        (0, 0, 1, 1),
        # Have sensors everywhere, use from context
        (1, 2, 3, 1),
    ],
)
@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_inflexible_device_sensors_priority(
    app,
    fresh_db,
    add_market_prices_fresh_db,
    add_battery_assets_fresh_db,
    battery_soc_sensor_fresh_db,
    add_charging_station_assets_fresh_db,
    keep_scheduling_queue_empty,
    context_sensor_num,
    asset_sensor_num,
    parent_sensor_num,
    expect_sensor_num,
    requesting_user,
):  # noqa: C901
    message, asset_name = message_for_trigger_schedule(), "Test battery"
    message["force_new_job_creation"] = True

    price_sensor_id = add_market_prices_fresh_db["epex_da"].id
    message["flex-context"] = {
        "consumption-price": {"sensor": price_sensor_id},
        "production-price": {"sensor": price_sensor_id},
        "site-power-capacity": "1 TW",  # should be big enough to avoid any infeasibilities
    }
    if context_sensor_num:
        other_asset = add_battery_assets_fresh_db["Test small battery"]
        context_sensors = setup_inflexible_device_sensors(
            fresh_db, other_asset, "other asset sensors", context_sensor_num
        )
        message["flex-context"]["inflexible-device-sensors"] = [
            sensor.id for sensor in context_sensors
        ]
    if asset_sensor_num:
        battery_asset = add_battery_assets_fresh_db[asset_name]
        battery_sensors = setup_inflexible_device_sensors(
            fresh_db, battery_asset, "battery asset sensors", asset_sensor_num
        )
        link_sensors(fresh_db, battery_asset, battery_sensors)
    if parent_sensor_num:
        building_asset = add_battery_assets_fresh_db["Test building"]
        building_sensors = setup_inflexible_device_sensors(
            fresh_db, building_asset, "building asset sensors", parent_sensor_num
        )
        link_sensors(fresh_db, building_asset, building_sensors)

    # trigger a schedule through the /sensors/<id>/schedules/trigger [POST] api endpoint
    assert len(app.queues["scheduling"]) == 0

    sensor = (
        Sensor.query.filter(Sensor.name == "power")
        .join(GenericAsset, GenericAsset.id == Sensor.generic_asset_id)
        .filter(GenericAsset.name == asset_name)
        .one_or_none()
    )
    with app.test_client() as client:
        trigger_schedule_response = client.post(
            url_for("SensorAPI:trigger_schedule", id=sensor.id),
            json=message,
        )
        print("Server responded with:\n%s" % trigger_schedule_response.json)
        assert trigger_schedule_response.status_code == 202

    with patch(
        "flexmeasures.data.models.planning.storage.get_power_values",
        wraps=get_power_values,
    ) as mock_storage_get_power_values:
        work_on_rq(app.queues["scheduling"], exc_handler=handle_scheduling_exception)

        # Counting how many times power values (for inflexible sensors) were fetched (gives us the number of sensors)
        call_args = mock_storage_get_power_values.call_args_list
        assert len(call_args) == expect_sensor_num


@pytest.mark.parametrize(
    "include_consumption_breach",
    [
        False,
        True,
    ],
)
@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_multiple_contracts(
    app,
    fresh_db,
    add_market_prices_fresh_db,
    add_battery_assets_fresh_db,
    battery_soc_sensor_fresh_db,
    include_consumption_breach,
    requesting_user,
):
    """Check planning against an energy contract, a breach contract and a peak contract."""
    message, asset_name = (
        message_for_trigger_schedule(
            with_targets=True, use_time_window=True, use_perfect_efficiencies=True
        ),
        "Test battery",
    )
    message["force_new_job_creation"] = True

    if include_consumption_breach:
        # Given the soc-model defined in message_for_trigger_schedule,
        # we'll need to breach this site_consumption_capacity to reach the target:
        # target = 25 kWh
        # start = 12.1 kWh
        # delta = 12.9 kWh
        # time to reach target = 46.75 hours ( from 2015-01-01T00:00:00+01:00 to 2015-01-02T22:45:00+01:00)
        # minimum power required = 12.9 / 46.75 ≃ 0.276 kW (assuming 100% efficiencies)
        site_consumption_capacity = 0.25
    else:
        # we won't need to breach this site_consumption_capacity to reach the target
        site_consumption_capacity = 1

    price_sensor_id = add_market_prices_fresh_db["epex_da"].id
    message["flex-context"] = {
        "consumption-price": {"sensor": price_sensor_id},
        "production-price": {"sensor": price_sensor_id},
        "site-power-capacity": "2 MW",  # should be big enough to avoid any infeasibilities
        "site-consumption-capacity": f"{site_consumption_capacity} kW",
        "site-consumption-breach-price": "1000 EUR/kW",
        "site-production-breach-price": "1000 EUR/kW",
        "site-peak-consumption": "20 kW",
        "site-peak-production": "20 kW",
        "site-peak-consumption-price": "260 EUR/MW",
        "site-peak-production-price": "260 EUR/MW",
    }

    sensor = (
        Sensor.query.filter(Sensor.name == "power")
        .join(GenericAsset, GenericAsset.id == Sensor.generic_asset_id)
        .filter(GenericAsset.name == asset_name)
        .one_or_none()
    )

    with app.test_client() as client:
        trigger_schedule_response = client.post(
            url_for("SensorAPI:trigger_schedule", id=sensor.id),
            json=message,
        )
        print("Server responded with:\n%s" % trigger_schedule_response.json)
        assert trigger_schedule_response.status_code == 202
        job_id = trigger_schedule_response.json["schedule"]

    # process the scheduling queue
    work_on_rq(
        app.queues["scheduling"], exc_handler=handle_scheduling_exception, max_jobs=1
    )
    job = Job.fetch(job_id, connection=app.queues["scheduling"].connection)
    assert job.is_finished is True

    # First, make sure the scheduler data source is now there
    job.refresh()  # catch meta info that was added on this very instance
    scheduler_source = get_data_source_for_job(job)
    assert scheduler_source is not None

    # try to retrieve the schedule through the /sensors/<id>/schedules/<job_id> [GET] api endpoint
    get_schedule_response = client.get(
        url_for("SensorAPI:get_schedule", id=sensor.id, uuid=job_id),
        query_string={"duration": "PT48H"},
    )
    print("Server responded with:\n%s" % get_schedule_response.json)
    assert get_schedule_response.status_code == 200
    power_values = get_schedule_response.json["values"]
    start = get_schedule_response.json["start"]
    duration = get_schedule_response.json["duration"]

    consumption_schedule = pd.Series(
        data=power_values,
        index=pd.date_range(
            start=start,
            end=pd.Timestamp(start) + pd.Timedelta(duration),
            freq="15min",
            inclusive="left",
        ),
    )

    start_soc = message["flex-model"]["soc-at-start"] / 1000  # in MWh
    roundtrip_efficiency = (
        float(message["flex-model"]["roundtrip-efficiency"].replace("%", "")) / 100.0
    )
    storage_efficiency_field = message["flex-model"]["storage-efficiency"]
    if isinstance(storage_efficiency_field, str):
        storage_efficiency = float(storage_efficiency_field.replace("%", "")) / 100.0
    else:
        storage_efficiency = storage_efficiency_field
    soc_targets = message["flex-model"].get("soc-targets")

    soc_schedule = integrate_time_series(
        consumption_schedule,
        start_soc,
        up_efficiency=roundtrip_efficiency**0.5,
        down_efficiency=roundtrip_efficiency**0.5,
        storage_efficiency=storage_efficiency,
        decimal_precision=6,
    )
    print(consumption_schedule)
    print(soc_schedule)

    # Check for consumption breaches
    if include_consumption_breach:
        # The minimum power level to reach the target is 0.276 kW; higher breaches cost more and thus are avoided
        assert all(v <= 0.000276 for v in consumption_schedule)
        # Check for consumption breaches over 0.25 kW
        assert any(v > site_consumption_capacity / 1000 for v in consumption_schedule)
    else:
        # Check for absence of consumption breaches over 1 kW, i.e. any breach costs is avoided
        assert all(v <= site_consumption_capacity / 1000 for v in consumption_schedule)

    # Check for absence of extra production peaks over 20 kW, i.e. any peak costs are avoided
    assert all(v >= -0.02 for v in consumption_schedule)

    # Check target is met
    for target in soc_targets:
        assert (
            int(soc_schedule[target.get("datetime", target.get("end"))] * 1000)
            == target["value"]
        )


def _assert_schedule_sign_convention(
    output_type: str,
    sign_convention: str,
    main_values: list,
    output_values: list,
) -> None:
    """Assert that *output_values* satisfy the expected sign convention relative to *main_values*.

    *main_values* are always fetched with the default ``consumption-positive`` convention so that
    positive values represent charging and negative values represent discharging.

    The expected sign of *output_values* depends on both ``output_type`` and ``sign_convention``:

    - ``consumption`` output sensor stores consumption as positive (``consumption_is_positive=True``):
      - ``consumption-positive``: same as DB → same sign as main.
      - ``production-positive``: inverts DB → opposite sign from main.
      - ``wysiwyg``: raw DB (consumption positive) → same sign as main.
    - ``production`` output sensor stores production as positive (``consumption_is_positive=False``):
      - ``consumption-positive``: inverts DB → same sign as main.
      - ``production-positive``: raw DB (production positive) → opposite sign from main.
      - ``wysiwyg``: raw DB (production positive) → opposite sign from main.
    """
    same_sign_as_main = (
        sign_convention == ScheduleSignConvention.CONSUMPTION_POSITIVE
        or (
            output_type == "consumption"
            and sign_convention == ScheduleSignConvention.WYSIWYG
        )
    )

    for main_val, out_val in zip(main_values, output_values):
        if main_val > 0:
            if same_sign_as_main:
                assert out_val >= 0, (
                    f"[output_type={output_type}, sign_convention={sign_convention}] "
                    f"Expected output >= 0 for charging (main={main_val}), got {out_val}"
                )
            else:
                assert out_val <= 0, (
                    f"[output_type={output_type}, sign_convention={sign_convention}] "
                    f"Expected output <= 0 for charging (main={main_val}), got {out_val}"
                )
        elif main_val < 0:
            if same_sign_as_main:
                assert out_val <= 0, (
                    f"[output_type={output_type}, sign_convention={sign_convention}] "
                    f"Expected output <= 0 for discharging (main={main_val}), got {out_val}"
                )
            else:
                assert out_val >= 0, (
                    f"[output_type={output_type}, sign_convention={sign_convention}] "
                    f"Expected output >= 0 for discharging (main={main_val}), got {out_val}"
                )


@pytest.mark.parametrize(
    "sign_convention",
    [
        ScheduleSignConvention.CONSUMPTION_POSITIVE,
        ScheduleSignConvention.PRODUCTION_POSITIVE,
        ScheduleSignConvention.WYSIWYG,
    ],
)
@pytest.mark.parametrize(
    "output_type",
    ["consumption", "production"],
)
@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_get_schedule_sign_convention_json_flex_model(
    app,
    fresh_db,
    add_market_prices_fresh_db,
    add_battery_assets_fresh_db,
    battery_soc_sensor_fresh_db,
    keep_scheduling_queue_empty,
    output_type,
    sign_convention,
    requesting_user,
):
    """Test that get_schedule returns correct values for all three sign-convention modes
    when the schedule was triggered with a consumption/production sensor in the JSON flex-model.

    The main power sensor is used as a reference (always fetched with the default
    ``consumption-positive`` convention). The expected sign of the output sensor values
    relative to that reference depends on ``output_type`` × ``sign_convention``;
    see :func:`_assert_schedule_sign_convention` for the full decision table.
    """
    battery_asset = add_battery_assets_fresh_db["Test battery"]

    # Create a dedicated output sensor on the battery asset
    output_sensor = Sensor(
        name=f"{output_type} output",
        generic_asset=battery_asset,
        event_resolution=timedelta(minutes=15),
        unit="MW",
    )
    fresh_db.session.add(output_sensor)
    fresh_db.session.flush()

    # Build the trigger message with the output sensor in the flex-model.
    # force-new-job-creation bypasses the Redis job cache, which would otherwise return a cached
    # job_id from the previous parametrized run (fresh_db resets sensor IDs to the same values
    # each function, producing the same trigger hash).
    message = message_for_trigger_schedule(resolution="PT1H")
    message["force-new-job-creation"] = True
    price_sensor_id = add_market_prices_fresh_db["epex_da"].id
    message["flex-context"] = {
        "consumption-price": {"sensor": price_sensor_id},
        "production-price": {"sensor": price_sensor_id},
        "site-power-capacity": "1 TW",
    }
    message["flex-model"][output_type] = {"sensor": output_sensor.id}

    # Find the main power sensor to trigger the schedule on
    sensor = (
        Sensor.query.filter(Sensor.name == "power")
        .join(GenericAsset, GenericAsset.id == Sensor.generic_asset_id)
        .filter(GenericAsset.name == "Test battery")
        .one_or_none()
    )

    with app.test_client() as client:
        trigger_response = client.post(
            url_for("SensorAPI:trigger_schedule", id=sensor.id),
            json=message,
        )
        assert trigger_response.status_code == 202
        job_id = trigger_response.json["schedule"]

    work_on_rq(app.queues["scheduling"], exc_handler=handle_scheduling_exception)

    job = Job.fetch(job_id, connection=app.queues["scheduling"].connection)
    assert job.is_finished

    # Retrieve the schedule from the output sensor using the requested sign convention
    with app.test_client() as client:
        get_response = client.get(
            url_for("SensorAPI:get_schedule", id=output_sensor.id, uuid=job_id),
            query_string={"duration": "PT24H", "sign-convention": sign_convention},
        )
        assert get_response.status_code == 200
        values = get_response.json["values"]
        # The response states the convention it serves, a wysiwyg request resolved by how the output sensor stores its values.
        expected_convention = (
            sign_convention
            if sign_convention != ScheduleSignConvention.WYSIWYG
            else f"{output_type}-positive"
        )
        assert get_response.json["sign-convention"] == expected_convention

    assert len(values) > 0
    assert any(v != 0 for v in values), "Schedule should have non-zero values"

    # Get the main power sensor schedule using the default convention as reference
    with app.test_client() as client:
        main_response = client.get(
            url_for("SensorAPI:get_schedule", id=sensor.id, uuid=job_id),
            query_string={"duration": "PT24H"},
        )
        assert main_response.status_code == 200
        main_values = main_response.json["values"]
        # Also where the request left it at the default.
        assert main_response.json["sign-convention"] == "consumption-positive"

    _assert_schedule_sign_convention(output_type, sign_convention, main_values, values)


@pytest.mark.parametrize(
    "sign_convention",
    [
        ScheduleSignConvention.CONSUMPTION_POSITIVE,
        ScheduleSignConvention.PRODUCTION_POSITIVE,
        ScheduleSignConvention.WYSIWYG,
    ],
)
@pytest.mark.parametrize(
    "output_type",
    ["consumption", "production"],
)
@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_get_schedule_sign_convention_db_flex_model(
    app,
    fresh_db,
    add_market_prices_fresh_db,
    add_battery_assets_fresh_db,
    battery_soc_sensor_fresh_db,
    keep_scheduling_queue_empty,
    output_type,
    sign_convention,
    requesting_user,
):
    """Test that get_schedule returns correct values for all three sign-convention modes
    when the consumption/production sensor is stored in the DB flex-model (asset attributes).

    See :func:`_assert_schedule_sign_convention` for the full decision table.
    """
    battery_asset = add_battery_assets_fresh_db["Test battery"]

    # Create a dedicated output sensor on the battery asset
    output_sensor = Sensor(
        name=f"{output_type} output db",
        generic_asset=battery_asset,
        event_resolution=timedelta(minutes=15),
        unit="MW",
    )
    fresh_db.session.add(output_sensor)
    fresh_db.session.flush()

    # Store the output sensor reference in the asset's flex_model (DB flex-model)
    battery_asset.flex_model = battery_asset.flex_model or {}
    battery_asset.flex_model[output_type] = {"sensor": output_sensor.id}
    fresh_db.session.add(battery_asset)
    fresh_db.session.flush()

    # Build the trigger message without consumption/production in JSON flex-model
    # (it will be read from the asset's DB flex-model)
    message = message_for_trigger_schedule(resolution="PT1H")
    price_sensor_id = add_market_prices_fresh_db["epex_da"].id
    message["flex-context"] = {
        "consumption-price": {"sensor": price_sensor_id},
        "production-price": {"sensor": price_sensor_id},
        "site-power-capacity": "1 TW",
    }

    # Find the main power sensor to trigger the schedule on
    sensor = (
        Sensor.query.filter(Sensor.name == "power")
        .join(GenericAsset, GenericAsset.id == Sensor.generic_asset_id)
        .filter(GenericAsset.name == "Test battery")
        .one_or_none()
    )

    # Flush Redis to clear any job dedup cache from prior parametrized runs
    app.redis_connection.flushdb()

    with app.test_client() as client:
        trigger_response = client.post(
            url_for("SensorAPI:trigger_schedule", id=sensor.id),
            json=message,
        )
        assert trigger_response.status_code == 202
        job_id = trigger_response.json["schedule"]

    work_on_rq(app.queues["scheduling"], exc_handler=handle_scheduling_exception)

    job = Job.fetch(job_id, connection=app.queues["scheduling"].connection)
    assert job.is_finished

    # Retrieve the schedule from the output sensor using the requested sign convention
    with app.test_client() as client:
        get_response = client.get(
            url_for("SensorAPI:get_schedule", id=output_sensor.id, uuid=job_id),
            query_string={"duration": "PT24H", "sign-convention": sign_convention},
        )
        assert (
            get_response.status_code == 200
        ), f"GET schedule failed: {get_response.json}"
        values = get_response.json["values"]

    assert len(values) > 0
    assert any(v != 0 for v in values), "Schedule should have non-zero values"

    # Get the main power sensor schedule using the default convention as reference
    with app.test_client() as client:
        main_response = client.get(
            url_for("SensorAPI:get_schedule", id=sensor.id, uuid=job_id),
            query_string={"duration": "PT24H"},
        )
        assert main_response.status_code == 200
        main_values = main_response.json["values"]

    _assert_schedule_sign_convention(output_type, sign_convention, main_values, values)

    # Clean up: remove the flex_model entry so it doesn't affect other tests
    del battery_asset.flex_model[output_type]
    fresh_db.session.add(battery_asset)
    fresh_db.session.flush()


def setup_inflexible_device_sensors(fresh_db, asset, sensor_name, sensor_num):
    """Test helper function to add sensor_num sensors to an asset"""
    sensors = list()
    for i in range(sensor_num):
        sensor = Sensor(
            name=f"{sensor_name}-{i}",
            generic_asset=asset,
            event_resolution=timedelta(hours=1),
            unit="MW",
            attributes={"capacity_in_mw": 2},
        )
        fresh_db.session.add(sensor)
        sensors.append(sensor)
    fresh_db.session.flush()

    return sensors


def link_sensors(fresh_db, asset, sensors):
    asset.flex_context.setdefault("inflexible-device-sensors", list())
    asset.flex_context["inflexible-device-sensors"].extend(
        [sensor.id for sensor in sensors]
    )
    fresh_db.session.add(asset)


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_trigger_schedule_with_sign_explicit_inflexible_fields(
    app,
    fresh_db,
    add_market_prices_fresh_db,
    add_battery_assets_fresh_db,
    battery_soc_sensor_fresh_db,
    keep_scheduling_queue_empty,
    requesting_user,
):
    """Sign-explicit inflexible fields in the request are used by the scheduler,
    shadowing any deprecated-key inflexible devices stored on the asset."""
    message, asset_name = message_for_trigger_schedule(), "Test battery"
    message["force_new_job_creation"] = True

    price_sensor_id = add_market_prices_fresh_db["epex_da"].id
    other_asset = add_battery_assets_fresh_db["Test small battery"]
    request_sensors = setup_inflexible_device_sensors(
        fresh_db, other_asset, "sign-explicit sensors", 2
    )
    # The asset also has deprecated-key inflexible devices stored in the db,
    # which the request's sign-explicit fields should shadow (same field family).
    battery_asset = add_battery_assets_fresh_db[asset_name]
    db_sensors = setup_inflexible_device_sensors(
        fresh_db, battery_asset, "db-stored sensors", 3
    )
    link_sensors(fresh_db, battery_asset, db_sensors)

    message["flex-context"] = {
        "consumption-price": {"sensor": price_sensor_id},
        "production-price": {"sensor": price_sensor_id},
        "site-power-capacity": "1 TW",
        "inflexible-consumption": [{"sensor": request_sensors[0].id}],
        "inflexible-production": [
            {"sensor": request_sensors[1].id, "exclude-source-types": ["scheduler"]}
        ],
    }

    sensor = (
        Sensor.query.filter(Sensor.name == "power")
        .join(GenericAsset, GenericAsset.id == Sensor.generic_asset_id)
        .filter(GenericAsset.name == asset_name)
        .one_or_none()
    )
    with app.test_client() as client:
        trigger_schedule_response = client.post(
            url_for("SensorAPI:trigger_schedule", id=sensor.id),
            json=message,
        )
        print("Server responded with:\n%s" % trigger_schedule_response.json)
        assert trigger_schedule_response.status_code == 202

    with patch(
        "flexmeasures.data.models.planning.storage.get_power_values",
        wraps=get_power_values,
    ) as mock_storage_get_power_values:
        work_on_rq(app.queues["scheduling"], exc_handler=handle_scheduling_exception)

        call_args = mock_storage_get_power_values.call_args_list
        # Only the request's 2 sign-explicit sensors are used (not the 3 db-stored ones)
        assert len(call_args) == 2
        assert [call.kwargs["consumption_is_positive"] for call in call_args] == [
            True,
            False,
        ]


@pytest.mark.parametrize(
    ["flex_context_extra", "expected_error"],
    [
        (
            {
                "inflexible-device-sensors": "PLACEHOLDER_ID_0",
                "inflexible-production": "PLACEHOLDER_REF_1",
            },
            "Must pass either inflexible-device-sensors",
        ),
        (
            {
                "inflexible-consumption": "PLACEHOLDER_REF_0",
                "inflexible-production": "PLACEHOLDER_REF_0",
            },
            "may only be listed once",
        ),
        (
            {"inflexible-production": "PLACEHOLDER_REF_CONSUMPTION_ATTR"},
            "conflicts with the sign convention",
        ),
    ],
)
@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_trigger_schedule_inflexible_conflicts(
    app,
    fresh_db,
    add_market_prices_fresh_db,
    add_battery_assets_fresh_db,
    battery_soc_sensor_fresh_db,
    keep_scheduling_queue_empty,
    flex_context_extra,
    expected_error,
    requesting_user,
):
    """Conflicting inflexible-device definitions are rejected with a 422."""
    message, asset_name = message_for_trigger_schedule(), "Test battery"
    message["force_new_job_creation"] = True

    other_asset = add_battery_assets_fresh_db["Test small battery"]
    plain_sensors = setup_inflexible_device_sensors(
        fresh_db, other_asset, "conflict-test sensors", 2
    )
    consumption_attr_sensor = setup_inflexible_device_sensors(
        fresh_db, other_asset, "consumption-positive sensor", 1
    )[0]
    consumption_attr_sensor.attributes["consumption_is_positive"] = True
    fresh_db.session.commit()

    placeholders = {
        "PLACEHOLDER_ID_0": [plain_sensors[0].id],
        "PLACEHOLDER_REF_0": [{"sensor": plain_sensors[0].id}],
        "PLACEHOLDER_REF_1": [{"sensor": plain_sensors[1].id}],
        "PLACEHOLDER_REF_CONSUMPTION_ATTR": [{"sensor": consumption_attr_sensor.id}],
    }
    price_sensor_id = add_market_prices_fresh_db["epex_da"].id
    message["flex-context"] = {
        "consumption-price": {"sensor": price_sensor_id},
        "production-price": {"sensor": price_sensor_id},
        **{
            field: placeholders[placeholder]
            for field, placeholder in flex_context_extra.items()
        },
    }

    sensor = (
        Sensor.query.filter(Sensor.name == "power")
        .join(GenericAsset, GenericAsset.id == Sensor.generic_asset_id)
        .filter(GenericAsset.name == asset_name)
        .one_or_none()
    )
    with app.test_client() as client:
        trigger_schedule_response = client.post(
            url_for("SensorAPI:trigger_schedule", id=sensor.id),
            json=message,
        )
        print("Server responded with:\n%s" % trigger_schedule_response.json)
        assert trigger_schedule_response.status_code == 422
        assert expected_error in str(trigger_schedule_response.json)


@pytest.mark.parametrize(
    "operation_modes",
    [
        None,
        [
            {
                "consumption-range": ["0 MW", "1 MW"],
                "production-range": ["0 MW", "2 MW"],
                "charging-efficiency": "80%",
            },
            {"consumption-range": ["1 MW", "2 MW"], "charging-efficiency": "95%"},
        ],
    ],
    ids=["no modes", "modes with their own efficiency"],
)
@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_trigger_and_get_schedule_with_reaction(
    app,
    add_market_prices_fresh_db,
    add_battery_assets_fresh_db,
    keep_scheduling_queue_empty,
    requesting_user,
    operation_modes,
):
    """The GET schedule payload gains per-slot "reaction" objects when the flex-model sets ``react``,
    and is exactly today's payload otherwise.

    The reaction objects give the device's setpoint per deviation ``m_uncontrolled - reference``, as a curve of ``[deviation, setpoint]`` pairs,
    in the same unit and sign convention as the schedule values.
    """
    price_sensor_id = add_market_prices_fresh_db["epex_da"].id
    sensor = (
        Sensor.query.filter(Sensor.name == "power")
        .join(GenericAsset, GenericAsset.id == Sensor.generic_asset_id)
        .filter(GenericAsset.name == "Test battery")
        .one_or_none()
    )

    job_ids = {}

    def trigger_and_get_schedule(opt_in: bool) -> dict:
        message = message_for_trigger_schedule(resolution="PT1H")
        message["force_new_job_creation"] = True
        message["flex-context"] = {
            "consumption-price": {"sensor": price_sensor_id},
            "production-price": {"sensor": price_sensor_id},
            "site-power-capacity": "1 TW",  # big enough to avoid infeasibilities
        }
        if operation_modes:
            message["flex-model"]["operation-modes"] = operation_modes
        if opt_in:
            message["flex-model"]["react"] = True
        with app.test_client() as client:
            trigger_schedule_response = client.post(
                url_for("SensorAPI:trigger_schedule", id=sensor.id),
                json=message,
            )
            assert (
                trigger_schedule_response.status_code == 202
            ), trigger_schedule_response.json
            job_id = trigger_schedule_response.json["schedule"]
            job_ids[opt_in] = job_id
        work_on_rq(app.queues["scheduling"], exc_handler=handle_scheduling_exception)
        assert (
            Job.fetch(
                job_id, connection=app.queues["scheduling"].connection
            ).is_finished
            is True
        )
        with app.test_client() as client:
            get_schedule_response = client.get(
                url_for("SensorAPI:get_schedule", id=sensor.id, uuid=job_id),
            )
        assert get_schedule_response.status_code == 200, get_schedule_response.json
        return get_schedule_response.json

    # Without the opt-in, the payload is today's payload.
    schedule_without = trigger_and_get_schedule(opt_in=False)
    assert "reaction" not in schedule_without

    # With the opt-in, one reaction object accompanies each schedule value, and nothing else changes.
    schedule = trigger_and_get_schedule(opt_in=True)
    response_objects = schedule.pop("reaction")
    assert set(schedule.keys()) == set(schedule_without.keys())
    assert schedule["values"] == schedule_without["values"]
    assert len(response_objects) == len(schedule["values"])
    for value, response_object in zip(schedule["values"], response_objects):
        # Only the curve and its reference: the react and band of the release candidates are no longer served.
        assert set(response_object.keys()) == {"reference", "curve"}
        curve = response_object["curve"]
        assert [d for d, _ in curve] == sorted(d for d, _ in curve)
        for deviation, setpoint in curve:
            # The curve is bounded by the device's power capacity, so every point is a pair of finite numbers.
            assert isinstance(deviation, float) and isinstance(setpoint, float)
            assert math.isfinite(deviation) and math.isfinite(setpoint)
        # At zero deviation, the curve gives the plan.
        assert evaluate_curve(curve, 0.0) == pytest.approx(value, abs=1e-6)
        # Nothing uncontrolled is scheduled alongside the battery, so the reference is 0 (not null).
        assert response_object["reference"] == 0

    # The job meta keeps only the curve and its reference too.
    job = Job.fetch(job_ids[True], connection=app.queues["scheduling"].connection)
    stored = job.meta["reaction_rules"][sensor.id]
    assert "curve" in stored
    assert "react" not in stored and "band" not in stored

    # Rules stored without a curve, as by a custom scheduler that computes none, are refused with a clear message, rather than served without a curve.
    del stored["curve"]
    stored["react"] = [0.0] * len(stored["reference"])
    job.save_meta()
    with app.test_client() as client:
        get_schedule_response = client.get(
            url_for("SensorAPI:get_schedule", id=sensor.id, uuid=job_ids[True]),
        )
    assert get_schedule_response.status_code == 400, get_schedule_response.json
    assert get_schedule_response.json["status"] == "UNKNOWN_SCHEDULE"
    assert "Trigger a new schedule" in get_schedule_response.json["message"]
    assert "have no curve" in get_schedule_response.json["message"]


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_trigger_and_get_schedule_for_a_daily_sensor(
    app,
    client,
    add_market_prices_fresh_db,
    add_battery_assets_fresh_db,
    keep_scheduling_queue_empty,
    requesting_user,
):
    """The schedule is computed per hour, and recorded per calendar day of the sensor."""
    sensor = add_battery_assets_fresh_db["Test battery"].sensors[0]
    sensor.event_resolution = NominalDuration(days=1)
    sensor.timezone = "Europe/Amsterdam"

    def trigger(**kwargs):
        message = message_for_trigger_schedule()
        message["duration"] = "PT48H"
        message["flex-context"] = {
            "consumption-price": {"sensor": add_market_prices_fresh_db["epex_da"].id},
            "production-price": {"sensor": add_market_prices_fresh_db["epex_da"].id},
            "site-power-capacity": "1 TW",
        }
        message.update(kwargs)
        return client.post(
            url_for("SensorAPI:trigger_schedule", id=sensor.id), json=message
        )

    response = trigger(resolution="P1D")
    assert response.status_code == 422
    assert "fixed duration, such as PT1H or PT24H" in str(response.json)
    response = trigger(resolution="PT7H")
    assert response.status_code == 422
    assert "PT7H is incompatible with" in str(response.json)

    response = trigger()
    assert response.status_code == 202, response.json
    job_id = response.json["schedule"]
    work_on_rq(app.queues["scheduling"], exc_handler=handle_scheduling_exception)
    job = Job.fetch(job_id, connection=app.queues["scheduling"].connection)
    assert job.is_finished
    assert job.kwargs["resolution"] == timedelta(hours=1)

    response = client.get(
        url_for("SensorAPI:get_schedule", id=sensor.id, uuid=job_id),
        query_string={"duration": "PT48H"},
    )
    assert response.status_code == 200, response.json
    assert response.json["start"] == "2015-01-01T00:00:00+01:00"
    assert response.json["duration"] == "PT48H"
    assert len(response.json["values"]) == 2


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_trigger_and_get_schedule_with_stored_flex_model_below(
    app,
    client,
    fresh_db,
    add_market_prices_fresh_db,
    add_battery_assets_fresh_db,
    keep_scheduling_queue_empty,
    requesting_user,
):
    """A stored flex-model on an asset below the battery, without a sensor to record a schedule on, does not change the battery's schedule."""
    battery = add_battery_assets_fresh_db["Test battery"]
    sensor = battery.sensors[0]
    price_sensor_id = add_market_prices_fresh_db["epex_da"].id

    def trigger_and_get_schedule() -> list[float]:
        message = message_for_trigger_schedule(resolution="PT1H")
        message["force_new_job_creation"] = True
        message["flex-context"] = {
            "consumption-price": {"sensor": price_sensor_id},
            "production-price": {"sensor": price_sensor_id},
            "site-power-capacity": "1 TW",  # big enough to avoid infeasibilities
        }
        response = client.post(
            url_for("SensorAPI:trigger_schedule", id=sensor.id), json=message
        )
        assert response.status_code == 202, response.json
        job_id = response.json["schedule"]
        work_on_rq(app.queues["scheduling"], exc_handler=handle_scheduling_exception)
        response = client.get(
            url_for("SensorAPI:get_schedule", id=sensor.id, uuid=job_id)
        )
        assert response.status_code == 200, response.json
        return response.json["values"]

    values = trigger_and_get_schedule()
    assert any(values)

    fresh_db.session.add(
        GenericAsset(
            name="Test battery module",
            generic_asset_type=battery.generic_asset_type,
            owner=battery.owner,
            parent_asset=battery,
            flex_model={"power-capacity": "11 kW"},
        )
    )
    fresh_db.session.commit()
    assert trigger_and_get_schedule() == pytest.approx(values)
