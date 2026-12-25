from datetime import timedelta

from flask import url_for
import pytest
from isodate import parse_datetime
import pandas as pd

from rq.job import Job
from sqlalchemy import select

from flexmeasures.api.common.responses import (
    unknown_schedule,
    unrecognized_event,
)
from flexmeasures.api.v3_0.utils import use_legacy_job_responses
from flexmeasures.api.tests.utils import check_deprecation
from flexmeasures.api.v3_0.tests.utils import (
    get_sensor_by_name,
    message_for_trigger_schedule,
)
from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.generic_assets import GenericAsset
from flexmeasures.data.models.time_series import Sensor
from flexmeasures.data.services.scheduling import handle_scheduling_exception
from flexmeasures.tests.utils import get_test_sensor
from flexmeasures.utils.job_utils import work_on_rq
from flexmeasures.utils.unit_utils import ur


@pytest.fixture(scope="module")
def setup_capacity_sensor_on_asset_in_supplier_account(db, setup_generic_assets):
    sensor = Sensor(
        name="supplier account capacity sensor",
        unit="MW",
        event_resolution=timedelta(minutes=15),
        generic_asset=setup_generic_assets["test_wind_turbine"],
    )
    db.session.add(sensor)
    db.session.commit()
    return sensor


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_get_schedule_wrong_job_id(
    app,
    add_market_prices,
    add_battery_assets,
    battery_soc_sensor,
    add_charging_station_assets,
    keep_scheduling_queue_empty,
    requesting_user,
):
    wrong_job_id = 9999
    sensor = add_battery_assets["Test battery"].sensors[0]
    with app.test_client() as client:
        get_schedule_response = client.get(
            url_for("SensorAPI:get_schedule", id=sensor.id, uuid=wrong_job_id),
        )
    print("Server responded with:\n%s" % get_schedule_response.json)
    check_deprecation(get_schedule_response, deprecation=None, sunset=None)
    assert get_schedule_response.status_code == 400
    assert get_schedule_response.json == unrecognized_event(wrong_job_id, "job")[0]


@pytest.mark.parametrize(
    "message, field, sent_value, err_msg",
    [
        (message_for_trigger_schedule(), "soc-minn", 3, "Unknown field"),
        (
            message_for_trigger_schedule(),
            "soc-min",
            "not-a-float",
            "Cannot convert value 'not-a-float' to a valid quantity.",
        ),
        (message_for_trigger_schedule(), "soc-unit", "MWH", "Must be one of"),
        # todo: add back test in case we stop grandfathering ignoring too-far-into-the-future targets, or amend otherwise
        # (
        #     message_for_trigger_schedule(
        #         with_targets=True, too_far_into_the_future_targets=True
        #     ),
        #     "soc-targets",
        #     None,
        #     "Target datetime exceeds",
        # ),
    ],
)
@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_trigger_schedule_with_invalid_flexmodel(
    app,
    add_battery_assets,
    keep_scheduling_queue_empty,
    message,
    field,
    sent_value,
    err_msg,
    requesting_user,
):
    sensor = add_battery_assets["Test battery"].sensors[0]
    with app.test_client() as client:
        if sent_value:  # if None, field is a term we expect in the response, not more
            message["flex-model"][field] = sent_value

        trigger_schedule_response = client.post(
            url_for("SensorAPI:trigger_schedule", id=sensor.id),
            json=message,
        )
        print("Server responded with:\n%s" % trigger_schedule_response.json)
        check_deprecation(trigger_schedule_response, deprecation=None, sunset=None)
        assert trigger_schedule_response.status_code == 422
        assert field in trigger_schedule_response.json["message"]["json"]
        if isinstance(trigger_schedule_response.json["message"]["json"], str):
            # ValueError
            assert err_msg in trigger_schedule_response.json["message"]["json"]
        else:
            # ValidationError (marshmallow)
            assert (
                err_msg in trigger_schedule_response.json["message"]["json"][field][0]
            )


@pytest.mark.parametrize(
    ["flex_model", "field", "err_msg"],
    [
        (
            {
                "operation-modes": [
                    {
                        "production-range": ["0 kW", "1 kW"],
                        "charging-efficiency": "90%",
                    }
                ]
            },
            "charging-efficiency",
            "together with a consumption-range",
        ),
        (
            {
                "react": True,
                "operation-modes": [
                    {
                        "consumption-range": ["0 kW", "1 kW"],
                        "charging-efficiency": "90%",
                    }
                ],
            },
            "react",
            "Reaction rules do not support operation modes",
        ),
    ],
)
@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_trigger_schedule_refuses_mode_efficiencies_it_cannot_use(
    app,
    add_battery_assets,
    keep_scheduling_queue_empty,
    flex_model,
    field,
    err_msg,
    requesting_user,
):
    """A mode's charging efficiency needs a consumption range, and does not go with reaction rules yet."""
    sensor = add_battery_assets["Test battery"].sensors[0]
    message = message_for_trigger_schedule()
    message["flex-model"].update(flex_model)
    with app.test_client() as client:
        trigger_schedule_response = client.post(
            url_for("SensorAPI:trigger_schedule", id=sensor.id),
            json=message,
        )
    print("Server responded with:\n%s" % trigger_schedule_response.json)
    assert trigger_schedule_response.status_code == 422
    errors = str(trigger_schedule_response.json["message"]["json"])
    assert field in errors
    assert err_msg in errors


@pytest.mark.parametrize("config", ["flex-model", "flex-context"])
@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_trigger_schedule_refuses_sensor_reference_without_sensor(
    app,
    add_battery_assets,
    keep_scheduling_queue_empty,
    config,
    requesting_user,
):
    """Only sensor deletion leaves a reference without a sensor behind, in a stored flex-config, so a trigger message cannot pass one."""
    sensor = add_battery_assets["Test battery"].sensors[0]
    message = message_for_trigger_schedule()
    field = "soc-min" if config == "flex-model" else "production-price"
    default = "1 kWh" if config == "flex-model" else "10 EUR/MWh"
    message.setdefault(config, {})[field] = {"sensor": None, "default": default}
    with app.test_client() as client:
        trigger_schedule_response = client.post(
            url_for("SensorAPI:trigger_schedule", id=sensor.id),
            json=message,
        )
    print("Server responded with:\n%s" % trigger_schedule_response.json)
    assert trigger_schedule_response.status_code == 422
    assert "has no sensor" in str(trigger_schedule_response.json)


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_trigger_schedule_preserves_flex_model_datetimes_in_job_kwargs(
    app,
    add_market_prices,
    add_battery_assets,
    battery_soc_sensor,
    add_charging_station_assets,
    keep_scheduling_queue_empty,
    requesting_user,
):
    message = message_for_trigger_schedule(with_targets=True)
    offclock_target = "2015-01-02T23:00:40+01:00"
    for field in ("soc-targets", "soc-minima", "soc-maxima"):
        message["flex-model"][field][0]["datetime"] = offclock_target

    sensor = get_sensor_by_name(
        add_charging_station_assets["Test charging station"], "power"
    )
    with app.test_client() as client:
        trigger_schedule_response = client.post(
            url_for("SensorAPI:trigger_schedule", id=sensor.id),
            json=message,
        )

    assert trigger_schedule_response.status_code == 202
    assert len(app.queues["scheduling"]) == 1

    job = app.queues["scheduling"].jobs[0]
    for field in ("soc-targets", "soc-minima", "soc-maxima"):
        target = job.kwargs["flex_model"][field][0]
        assert target["datetime"] == offclock_target


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_trigger_schedule_preserves_flex_model_datetimes_when_flooring_disabled(
    app,
    add_market_prices,
    add_battery_assets,
    battery_soc_sensor,
    add_charging_station_assets,
    keep_scheduling_queue_empty,
    requesting_user,
):
    message = message_for_trigger_schedule(with_targets=True)
    offclock_target = "2015-01-02T23:00:40+01:00"
    for field in ("soc-targets", "soc-minima", "soc-maxima"):
        message["flex-model"][field][0]["datetime"] = offclock_target

    sensor = get_sensor_by_name(
        add_charging_station_assets["Test charging station"], "power"
    )
    original_attributes = dict(sensor.attributes or {})
    sensor.attributes = {
        **original_attributes,
        "floor_datetimes_to_resolution": False,
    }
    with app.test_client() as client:
        trigger_schedule_response = client.post(
            url_for("SensorAPI:trigger_schedule", id=sensor.id),
            json=message,
        )
    sensor.attributes = original_attributes

    assert trigger_schedule_response.status_code == 202
    assert len(app.queues["scheduling"]) == 1

    job = app.queues["scheduling"].jobs[0]
    for field in ("soc-targets", "soc-minima", "soc-maxima"):
        target = job.kwargs["flex_model"][field][0]
        assert target["datetime"] == offclock_target


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_trigger_schedule_with_invalid_flex_model_datetime(
    app,
    add_battery_assets,
    keep_scheduling_queue_empty,
    requesting_user,
):
    message = message_for_trigger_schedule(with_targets=True)
    message["flex-model"]["soc-minima"][0]["datetime"] = "not-a-datetime"

    sensor = add_battery_assets["Test battery"].sensors[0]
    with app.test_client() as client:
        trigger_schedule_response = client.post(
            url_for("SensorAPI:trigger_schedule", id=sensor.id),
            json=message,
        )

    assert trigger_schedule_response.status_code == 422
    assert "message" in trigger_schedule_response.json
    assert "json" in trigger_schedule_response.json["message"]
    errors = trigger_schedule_response.json["message"]["json"]
    assert "soc-minima" in errors
    minima_errors = errors.get("soc-minima", {})
    assert "0" in minima_errors
    timed_event_errors = minima_errors.get("0", {})
    assert "datetime" in timed_event_errors
    datetime_errors = timed_event_errors.get("datetime", [])
    assert datetime_errors
    assert "Not a valid datetime" in datetime_errors[0]


@pytest.mark.parametrize(
    "flex_config, field",
    [
        ("flex-context", "site-consumption-capacity"),
        ("flex-model", "consumption-capacity"),
    ],
)
@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_trigger_schedule_with_unreadable_flex_config_sensor(
    app,
    add_battery_assets,
    setup_capacity_sensor_on_asset_in_supplier_account,
    keep_scheduling_queue_empty,
    flex_config,
    field,
    requesting_user,
):
    sensor = add_battery_assets["Test battery"].sensors[0]
    message = message_for_trigger_schedule()
    message.setdefault(flex_config, {})
    message[flex_config][field] = {
        "sensor": setup_capacity_sensor_on_asset_in_supplier_account.id
    }

    with app.test_client() as client:
        trigger_schedule_response = client.post(
            url_for("SensorAPI:trigger_schedule", id=sensor.id),
            json=message,
        )

    print("Server responded with:\n%s" % trigger_schedule_response.json)
    check_deprecation(trigger_schedule_response, deprecation=None, sunset=None)
    assert trigger_schedule_response.status_code == 403
    # Keep the field path in the error so API users can locate the bad reference.
    assert (
        str({"json": {flex_config: {field: "sensor"}}})
        in trigger_schedule_response.json["message"]
    )
    # Do not leak metadata about a sensor the caller is not allowed to read.
    assert (
        setup_capacity_sensor_on_asset_in_supplier_account.name
        not in trigger_schedule_response.json["message"]
    )


@pytest.mark.parametrize("message", [message_for_trigger_schedule(unknown_prices=True)])
@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_trigger_and_get_schedule_with_unknown_prices(
    app,
    client,
    add_market_prices,
    add_battery_assets,
    battery_soc_sensor,
    add_charging_station_assets,
    keep_scheduling_queue_empty,
    message,
    requesting_user,
    db,
):
    sensor = add_battery_assets["Test battery"].sensors[0]

    # trigger a schedule through the /sensors/<id>/schedules/trigger [POST] api endpoint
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
    job_id = trigger_schedule_response.json["schedule"]

    # look for scheduling jobs in queue
    assert (
        len(app.queues["scheduling"]) == 1
    )  # only 1 schedule should be made for 1 asset
    job = app.queues["scheduling"].jobs[0]
    assert job.kwargs["asset_or_sensor"]["id"] == sensor.id
    assert job.kwargs["start"] == parse_datetime(message["start"])
    assert job.id == job_id

    # process the scheduling queue
    work_on_rq(app.queues["scheduling"], exc_handler=handle_scheduling_exception)
    job = Job.fetch(job_id, connection=app.queues["scheduling"].connection)
    assert job.is_failed

    # Make sure that the db flex_context shows up in the job kwargs
    assert "flex-context" not in message and job.kwargs.get("flex_context")

    # check results are not in the database
    scheduler_source = db.session.execute(
        select(DataSource).filter_by(name="Seita", type="scheduler")
    ).scalar_one_or_none()
    assert (
        scheduler_source is None
    )  # Make sure the scheduler data source is still not there

    # try to retrieve the schedule through the /sensors/<id>/schedules/<job_id> [GET] api endpoint
    get_schedule_response = client.get(
        url_for("SensorAPI:get_schedule", id=sensor.id, uuid=job_id),
    )
    print("Server responded with:\n%s" % get_schedule_response.json)
    check_deprecation(get_schedule_response, deprecation=None, sunset=None)
    assert get_schedule_response.status_code == 400
    assert get_schedule_response.json["status"] == unknown_schedule()[0]["status"]
    assert "prices unknown" in get_schedule_response.json["message"].lower()


@pytest.mark.parametrize("version_attribute_level", ["asset", "parent", "grandparent"])
def test_legacy_job_responses_checks_nearby_asset_hierarchy(
    app,
    add_battery_assets,
    monkeypatch,
    version_attribute_level,
):
    battery = add_battery_assets["Test battery"]
    building = add_battery_assets["Test building"]
    version_attribute = "flexmeasures-client-version"
    monkeypatch.setitem(
        app.config,
        "FLEXMEASURES_LEGACY_JOB_RESPONSES_MAX_INCOMPATIBLE_CLIENT_VERSION",
        {"other-client-version": "1.0.0", version_attribute: "0.9.1"},
    )
    battery.attributes = {
        key: value
        for key, value in (battery.attributes or {}).items()
        if key != version_attribute
    }
    building.attributes = {
        key: value
        for key, value in (building.attributes or {}).items()
        if key != version_attribute
    }

    if version_attribute_level == "asset":
        battery.attributes = {**(battery.attributes or {}), version_attribute: "0.7.0"}
    elif version_attribute_level == "parent":
        building.attributes = {
            **(building.attributes or {}),
            version_attribute: "0.7.0",
        }
    else:
        site = GenericAsset(
            name="schedule client version site",
            generic_asset_type=building.generic_asset_type,
            owner=building.owner,
            attributes={version_attribute: "0.7.0"},
        )
        monkeypatch.setattr(building, "parent_asset", site)

    assert use_legacy_job_responses(battery)


def test_legacy_job_responses_assumes_configured_client_version(
    app, add_battery_assets, monkeypatch
):
    version_attribute = "flexmeasures-client-version"
    monkeypatch.setitem(
        app.config,
        "FLEXMEASURES_LEGACY_JOB_RESPONSES_MAX_INCOMPATIBLE_CLIENT_VERSION",
        {version_attribute: "0.9.1"},
    )
    monkeypatch.setitem(
        app.config,
        "FLEXMEASURES_LEGACY_JOB_RESPONSES_ASSUME_THIS_CLIENT_VERSION",
        {version_attribute: "0.8.1"},
    )

    assert use_legacy_job_responses(add_battery_assets["Test battery"])


def test_legacy_job_responses_compares_assumed_client_version(
    app, add_battery_assets, monkeypatch
):
    version_attribute = "flexmeasures-client-version"
    monkeypatch.setitem(
        app.config,
        "FLEXMEASURES_LEGACY_JOB_RESPONSES_MAX_INCOMPATIBLE_CLIENT_VERSION",
        {version_attribute: "0.9.1"},
    )
    monkeypatch.setitem(
        app.config,
        "FLEXMEASURES_LEGACY_JOB_RESPONSES_ASSUME_THIS_CLIENT_VERSION",
        {version_attribute: "0.9.2"},
    )

    assert not use_legacy_job_responses(add_battery_assets["Test battery"])


def test_legacy_job_responses_prefers_asset_version_over_assumed_version(
    app, add_battery_assets, monkeypatch
):
    battery = add_battery_assets["Test battery"]
    version_attribute = "flexmeasures-client-version"
    monkeypatch.setattr(
        battery,
        "attributes",
        {**(battery.attributes or {}), version_attribute: "0.9.2"},
    )
    monkeypatch.setitem(
        app.config,
        "FLEXMEASURES_LEGACY_JOB_RESPONSES_MAX_INCOMPATIBLE_CLIENT_VERSION",
        {version_attribute: "0.9.1"},
    )
    monkeypatch.setitem(
        app.config,
        "FLEXMEASURES_LEGACY_JOB_RESPONSES_ASSUME_THIS_CLIENT_VERSION",
        {version_attribute: "0.8.1"},
    )

    assert not use_legacy_job_responses(battery)


@pytest.mark.parametrize("shadowing_value", [None, ""])
def test_legacy_job_responses_looks_past_empty_attribute_value(
    app,
    add_battery_assets,
    monkeypatch,
    shadowing_value,
):
    """A null or empty value on the asset should not hide a version set on its parent."""
    battery = add_battery_assets["Test battery"]
    building = add_battery_assets["Test building"]
    version_attribute = "flexmeasures-client-version"
    monkeypatch.setitem(
        app.config,
        "FLEXMEASURES_LEGACY_JOB_RESPONSES_MAX_INCOMPATIBLE_CLIENT_VERSION",
        {version_attribute: "0.9.1"},
    )
    battery.attributes = {
        **(battery.attributes or {}),
        version_attribute: shadowing_value,
    }
    building.attributes = {**(building.attributes or {}), version_attribute: "0.7.0"}

    assert use_legacy_job_responses(battery)


def test_legacy_job_responses_ignores_non_mapping_config(
    app,
    add_battery_assets,
    monkeypatch,
    caplog,
):
    monkeypatch.setitem(
        app.config,
        "FLEXMEASURES_LEGACY_JOB_RESPONSES_MAX_INCOMPATIBLE_CLIENT_VERSION",
        "0.9.1",
    )

    assert not use_legacy_job_responses(add_battery_assets["Test battery"])
    assert "expected a mapping of asset attribute names" in caplog.text


def test_legacy_job_responses_ignores_non_mapping_assumed_version_config(
    app,
    add_battery_assets,
    monkeypatch,
    caplog,
):
    monkeypatch.setitem(
        app.config,
        "FLEXMEASURES_LEGACY_JOB_RESPONSES_MAX_INCOMPATIBLE_CLIENT_VERSION",
        {"qa-client-version": "0.9.1"},
    )
    monkeypatch.setitem(
        app.config,
        "FLEXMEASURES_LEGACY_JOB_RESPONSES_ASSUME_THIS_CLIENT_VERSION",
        "0.8.1",
    )

    assert not use_legacy_job_responses(add_battery_assets["Test battery"])
    assert "expected a mapping of asset attribute names" in caplog.text


@pytest.mark.parametrize("trigger_endpoint", ["sensor", "asset"])
@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_trigger_schedule_returns_200_for_legacy_job_responses(
    app,
    db,
    add_battery_assets,
    keep_scheduling_queue_empty,
    monkeypatch,
    requesting_user,
    trigger_endpoint,
):
    sensor = add_battery_assets["Test battery"].sensors[0]
    version_attribute = "flexmeasures-client-version"
    monkeypatch.setitem(
        app.config,
        "FLEXMEASURES_LEGACY_JOB_RESPONSES_MAX_INCOMPATIBLE_CLIENT_VERSION",
        {version_attribute: "0.9.1"},
    )
    sensor.generic_asset.attributes = {
        **(sensor.generic_asset.attributes or {}),
        version_attribute: "0.7.0",
    }
    db.session.commit()

    message = message_for_trigger_schedule()
    if trigger_endpoint == "asset":
        message["flex-model"] = [{**message["flex-model"], "sensor": sensor.id}]
        url = url_for("AssetAPI:trigger_schedule", id=sensor.generic_asset.id)
    else:
        url = url_for("SensorAPI:trigger_schedule", id=sensor.id)

    with app.test_client() as client:
        trigger_schedule_response = client.post(url, json=message)

    assert trigger_schedule_response.status_code == 200
    assert (
        trigger_schedule_response.json["job"]
        == trigger_schedule_response.json["schedule"]
    )
    assert len(app.queues["scheduling"]) == 1


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_get_schedule_unfinished_job_returns_202_by_default(
    app,
    db,
    add_battery_assets,
    keep_scheduling_queue_empty,
    monkeypatch,
    requesting_user,
):
    sensor = add_battery_assets["Test battery"].sensors[0]
    monkeypatch.setitem(app.config, "FLEXMEASURES_API_SUNSET_ACTIVE", False)

    with app.test_client() as client:
        trigger_schedule_response = client.post(
            url_for("SensorAPI:trigger_schedule", id=sensor.id),
            json=message_for_trigger_schedule(),
        )
        assert trigger_schedule_response.status_code == 202
        job_id = trigger_schedule_response.json["schedule"]

        get_schedule_response = client.get(
            url_for("SensorAPI:get_schedule", id=sensor.id, uuid=job_id),
        )

    assert get_schedule_response.status_code == 202
    assert get_schedule_response.json["status"] in {"QUEUED", "STARTED", "DEFERRED"}
    assert "message" in get_schedule_response.json

    version_attribute = "flexmeasures-client-version"
    monkeypatch.setitem(
        app.config,
        "FLEXMEASURES_LEGACY_JOB_RESPONSES_MAX_INCOMPATIBLE_CLIENT_VERSION",
        {version_attribute: "0.9.1"},
    )
    sensor.generic_asset.attributes = {
        **(sensor.generic_asset.attributes or {}),
        version_attribute: "0.9.1",
    }
    db.session.commit()

    with app.test_client() as client:
        get_schedule_response_legacy_client = client.get(
            url_for("SensorAPI:get_schedule", id=sensor.id, uuid=job_id),
        )

    assert get_schedule_response_legacy_client.status_code == 400
    # Legacy flexmeasures-client releases retry HTTP 400 responses whose
    # message contains this exact, long-standing substring.
    assert (
        "Scheduling job waiting" in get_schedule_response_legacy_client.json["message"]
    )
    assert get_schedule_response_legacy_client.json["status"] in {
        "QUEUED",
        "STARTED",
        "DEFERRED",
    }

    sensor.generic_asset.attributes = {
        **(sensor.generic_asset.attributes or {}),
        version_attribute: "0.9.2",
    }
    db.session.commit()

    with app.test_client() as client:
        get_schedule_response_compatible_client = client.get(
            url_for("SensorAPI:get_schedule", id=sensor.id, uuid=job_id),
        )

    assert get_schedule_response_compatible_client.status_code == 202


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
@pytest.mark.parametrize("fallback_redirect", [True, False])
def test_get_schedule_infeasible_storage_job_without_fallback(
    app,
    add_battery_assets,
    add_market_prices,
    battery_soc_sensor,
    add_charging_station_assets,
    keep_scheduling_queue_empty,
    requesting_user,
    db,
    fallback_redirect,
    monkeypatch,
):
    """
    Test that a failing StorageScheduler call reports the failure without creating a fallback job.

    This test is based on flexmeasures/data/models/planning/tests/test_solver.py.
    """
    monkeypatch.setitem(app.config, "FLEXMEASURES_FALLBACK_REDIRECT", fallback_redirect)

    target_soc = 9
    charging_station_name = "Test charging station"

    start = "2015-01-02T00:00:00+01:00"
    epex_da = get_test_sensor(db)
    charging_station = get_sensor_by_name(
        add_charging_station_assets[charging_station_name], "power"
    )

    capacity = charging_station.get_attribute(
        "capacity_in_mw",
        ur.Quantity(charging_station.get_attribute("site-power-capacity"))
        .to("MW")
        .magnitude,
    )
    assert capacity == 2
    assert charging_station.get_attribute("consumption-price") == {"sensor": epex_da.id}

    # create a scenario that yields an infeasible problem (unreachable target SOC at 2am)
    message = {
        "start": start,
        "duration": "PT24H",
        "resolution": "PT15M",  # just schedule in the original sensor resolution
        "force-new-job-creation": True,
        "flex-model": {
            "soc-at-start": 10,
            "soc-min": charging_station.get_attribute("min_soc_in_mwh", 0),
            "soc-max": charging_station.get_attribute("max-soc-in-mwh", target_soc),
            "roundtrip-efficiency": charging_station.get_attribute(
                "roundtrip-efficiency", 1
            ),
            "storage-efficiency": charging_station.get_attribute(
                "storage-efficiency", 1
            ),
            "soc-targets": [
                {"value": target_soc, "datetime": "2015-01-02T02:00:00+01:00"}
            ],
        },
    }

    with app.test_client() as client:
        # trigger storage scheduler
        trigger_schedule_response = client.post(
            url_for("SensorAPI:trigger_schedule", id=charging_station.id),
            json=message,
        )

        # check that the call is successful
        assert trigger_schedule_response.status_code == 202
        job_id = trigger_schedule_response.json["schedule"]

        # look for scheduling jobs in queue
        assert (
            len(app.queues["scheduling"]) == 1
        )  # only 1 schedule should be made for 1 asset
        job = app.queues["scheduling"].jobs[0]
        assert job.kwargs["asset_or_sensor"]["id"] == charging_station.id
        assert job.kwargs["start"] == parse_datetime(message["start"])
        assert job.id == job_id

        # process only the job that runs the storage scheduler (max_jobs=1)
        work_on_rq(
            app.queues["scheduling"],
            exc_handler=handle_scheduling_exception,
            max_jobs=1,
        )

        # check that the job is failing
        job = Job.fetch(job_id, connection=app.queues["scheduling"].connection)
        assert job.is_failed

        # Make sure that the db flex_context shows up in the job kwargs
        assert "flex-context" not in message and job.kwargs.get("flex_context")

        # Make sure the resolution shows up in the job kwargs
        assert job.kwargs.get("resolution") == pd.Timedelta(message["resolution"])

        # no storage fallback job is created
        assert len(app.queues["scheduling"]) == 0
        assert job.meta.get("fallback_job_id") is None

        get_schedule_response = client.get(
            url_for("SensorAPI:get_schedule", id=charging_station.id, uuid=job_id),
        )
        assert get_schedule_response.status_code == 400
        assert "Scheduling job failed with InfeasibleProblemException: infeasible." in (
            get_schedule_response.json["message"]
        )
        assert "StorageScheduler was used." in get_schedule_response.json["message"]
        assert get_schedule_response.json["status"] == "UNKNOWN_SCHEDULE"
        assert get_schedule_response.json["result"] == "Rejected"


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
@pytest.mark.parametrize("fallback_redirect", [True, False])
def test_get_schedule_custom_scheduler_fallback(
    app,
    add_battery_assets,
    add_market_prices,
    battery_soc_sensor,
    add_charging_station_assets,
    keep_scheduling_queue_empty,
    requesting_user,
    db,
    fallback_redirect,
    monkeypatch,
):
    """
    Test the fallback machinery for a custom (plugin) scheduler that defines a fallback scheduler.

    This covers the API behaviour formerly covered by the retired built-in storage fallback scheduler's tests:
    clients get a 303 redirect to the fallback schedule (``FLEXMEASURES_FALLBACK_REDIRECT = True``),
    or the fallback schedule directly, after FlexMeasures followed the fallback itself (``False``, the default).
    """
    monkeypatch.setitem(app.config, "FLEXMEASURES_FALLBACK_REDIRECT", fallback_redirect)

    charging_station_name = "Test charging station"

    start = "2015-01-02T00:00:00+01:00"
    charging_station = get_sensor_by_name(
        add_charging_station_assets[charging_station_name], "power"
    )

    # Let a failing custom scheduler with a successful fallback scheduler handle this sensor.
    # Attributes may only name a registered scheduler.
    from flexmeasures.data.tests.test_scheduling_jobs import FailingScheduler2

    monkeypatch.setitem(
        app.data_generators["scheduler"], "FailingScheduler2", FailingScheduler2
    )
    charging_station.attributes["custom-scheduler"] = "FailingScheduler2"

    message = {
        "start": start,
        "duration": "PT24H",
        "force-new-job-creation": True,
        "flex-model": {
            "soc-at-start": 10,
        },
    }

    try:
        with app.test_client() as client:
            # trigger the custom scheduler
            trigger_schedule_response = client.post(
                url_for("SensorAPI:trigger_schedule", id=charging_station.id),
                json=message,
            )

            # check that the call is successful
            assert trigger_schedule_response.status_code == 202
            job_id = trigger_schedule_response.json["schedule"]

            # process only the job that runs the failing custom scheduler (max_jobs=1)
            work_on_rq(
                app.queues["scheduling"],
                exc_handler=handle_scheduling_exception,
                max_jobs=1,
            )

            # check that the job is failing
            job = Job.fetch(job_id, connection=app.queues["scheduling"].connection)
            assert job.is_failed

            # the callback creates the fallback job which is still pending
            assert len(app.queues["scheduling"]) == 1
            fallback_job_id = job.meta.get("fallback_job_id")

            # check that the fallback_job_id is stored on the metadata of the original job
            assert app.queues["scheduling"].get_job_ids()[0] == fallback_job_id
            assert fallback_job_id != job_id

            get_schedule_response = client.get(
                url_for("SensorAPI:get_schedule", id=charging_station.id, uuid=job_id),
            )

            if fallback_redirect:
                # requesting the original job redirects to the fallback job
                assert (
                    get_schedule_response.status_code == 303
                )  # Status code for redirect ("See other")
                assert get_schedule_response.json["status"] == "UNKNOWN_SCHEDULE"
                assert get_schedule_response.json["result"] == "Rejected"

                # check that the redirection location points to the fallback job
                assert get_schedule_response.headers["location"].endswith(
                    f"/api/v3_0/sensors/{charging_station.id}/schedules/{fallback_job_id}"
                )

                # run the fallback job
                work_on_rq(
                    app.queues["scheduling"],
                    exc_handler=handle_scheduling_exception,
                    max_jobs=1,
                )

                # check that the queue is empty
                assert len(app.queues["scheduling"]) == 0

                # get the fallback schedule
                fallback_schedule = client.get(
                    get_schedule_response.headers["location"],
                    json={"duration": "PT24H"},
                ).json
            else:
                # run the fallback job
                work_on_rq(
                    app.queues["scheduling"],
                    exc_handler=handle_scheduling_exception,
                    max_jobs=1,
                )

                # requesting the original job returns the fallback schedule directly
                get_schedule_response = client.get(
                    url_for(
                        "SensorAPI:get_schedule",
                        id=charging_station.id,
                        uuid=job_id,
                    ),
                )
                assert get_schedule_response.status_code == 200
                fallback_schedule = get_schedule_response.json

            # check that the fallback schedule has the right status and start dates
            assert fallback_schedule["status"] == "PROCESSED"
            assert parse_datetime(fallback_schedule["start"]) == parse_datetime(start)

            models = [
                source.model
                for source in charging_station.search_beliefs().sources.unique()
            ]
            assert "SuccessfulScheduler" in models
    finally:
        # the trigger endpoint commits, so clean up the module-scoped attribute change explicitly
        charging_station.attributes.pop("custom-scheduler", None)
        db.session.commit()


@pytest.mark.parametrize(
    "requesting_user", ["test_prosumer_user@seita.nl"], indirect=True
)
def test_get_schedule_with_unit(
    app,
    client,
    add_market_prices,
    add_battery_assets,
    battery_soc_sensor,
    add_charging_station_assets,
    keep_scheduling_queue_empty,
    requesting_user,
    db,
):
    """Test that the get_schedule endpoint accepts a unit parameter and converts values accordingly."""
    sensor = add_battery_assets["Test battery"].sensors[0]
    assert sensor.unit == "MW"

    message = message_for_trigger_schedule()

    # trigger a schedule
    trigger_schedule_response = client.post(
        url_for("SensorAPI:trigger_schedule", id=sensor.id),
        json=message,
    )
    assert trigger_schedule_response.status_code == 202, trigger_schedule_response.json
    job_id = trigger_schedule_response.json["schedule"]

    # process the scheduling queue
    work_on_rq(app.queues["scheduling"], exc_handler=handle_scheduling_exception)
    job = Job.fetch(job_id, connection=app.queues["scheduling"].connection)
    assert job.is_finished

    # retrieve schedule in the sensor's unit (MW)
    get_schedule_mw = client.get(
        url_for("SensorAPI:get_schedule", id=sensor.id, uuid=job_id),
    )
    assert get_schedule_mw.status_code == 200, get_schedule_mw.json
    assert get_schedule_mw.json["unit"] == "MW"
    mw_values = get_schedule_mw.json["values"]

    # retrieve schedule in a compatible unit (kW) - values should be 1000x
    get_schedule_kw = client.get(
        url_for("SensorAPI:get_schedule", id=sensor.id, uuid=job_id),
        query_string={"unit": "kW"},
    )
    assert get_schedule_kw.status_code == 200, get_schedule_kw.json
    assert get_schedule_kw.json["unit"] == "kW"
    kw_values = get_schedule_kw.json["values"]
    assert len(kw_values) == len(mw_values)
    for mw_val, kw_val in zip(mw_values, kw_values):
        assert abs(kw_val - mw_val * 1000) < 1e-6

    # retrieve schedule in an invalid unit (bananas) - should return 422
    get_schedule_incompatible = client.get(
        url_for("SensorAPI:get_schedule", id=sensor.id, uuid=job_id),
        query_string={"unit": "bananas"},
    )
    assert get_schedule_incompatible.status_code == 422, get_schedule_incompatible.json
    assert "Invalid unit: bananas" in get_schedule_incompatible.json["message"]["unit"]

    # retrieve schedule in an incompatible unit (°C) - should return 422
    get_schedule_incompatible = client.get(
        url_for("SensorAPI:get_schedule", id=sensor.id, uuid=job_id),
        query_string={"unit": "°C"},
    )
    assert get_schedule_incompatible.status_code == 422, get_schedule_incompatible.json
    assert (
        "Incompatible units: MW cannot be converted to °C."
        in get_schedule_incompatible.json["message"]["unit"]
    )
