from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import isodate
import pytest
from rq.job import Job, JobStatus
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from flexmeasures.api.v3_0.tests.utils import message_for_trigger_schedule
from flexmeasures.data.models.planning.exceptions import UnknownPricesException
from flexmeasures.data.models.automations import Automation, AutomationRun
from flexmeasures.data.services.automations import resolve_schedule_generator
from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType
from flexmeasures.data.models.time_series import Sensor
from flexmeasures.data.services.automation_failure_hooks import (
    register_automation_failure_hook,
)
from flexmeasures.data.services.automations import (
    get_automations_feeding_sensor,
    get_automation_job_stats,
    resolve_automation_sensors,
    run_automation,
)


def build_schedule_automation(asset, **kwargs) -> Automation:
    """Build a schedule automation, with the data generator that its creation and its runs resolve.

    A schedule automation's generator describes the scheduler the asset resolves to, and the flex config it computes under,
    so it is derived from the asset and the parameters rather than chosen.
    """
    automation = Automation(asset=asset, type="scheduling", **kwargs)
    automation.generator_id = resolve_schedule_generator(
        asset.id, automation.parameters, automation.timezone
    ).id
    return automation


@pytest.fixture()
def automation_with_generator(fresh_db):
    asset_type = GenericAssetType(name="automation test asset type")
    asset = GenericAsset(name="automation test asset", generic_asset_type=asset_type)
    generator = DataSource(
        name="automation test generator",
        type="forecaster",
        model="TrainPredictPipeline",
    )
    automation = Automation(
        asset=asset,
        generator=generator,
        type="forecasting",
        name="automation generator lifecycle test",
        cronstr="0 6 * * *",
        parameters={},
    )
    fresh_db.session.add(automation)
    fresh_db.session.commit()
    return automation, generator


def test_referenced_automation_generator_cannot_be_deleted(
    fresh_db, automation_with_generator
):
    automation, generator = automation_with_generator
    automation_id = automation.id
    generator_id = generator.id

    fresh_db.session.delete(generator)
    with pytest.raises(IntegrityError):
        fresh_db.session.commit()
    fresh_db.session.rollback()

    persisted_automation = fresh_db.session.get(Automation, automation_id)
    assert persisted_automation is not None
    assert persisted_automation.generator_id == generator_id
    assert fresh_db.session.get(DataSource, generator_id) is not None

    fresh_db.session.delete(persisted_automation)
    fresh_db.session.commit()
    persisted_generator = fresh_db.session.get(DataSource, generator_id)
    fresh_db.session.delete(persisted_generator)
    fresh_db.session.commit()
    assert fresh_db.session.get(DataSource, generator_id) is None


def test_automation_requires_generator(fresh_db, automation_with_generator):
    automation, _ = automation_with_generator
    automation.generator = None

    with pytest.raises(IntegrityError):
        fresh_db.session.commit()


def test_report_automation_requires_generator(fresh_db, automation_with_generator):
    forecast_automation, _ = automation_with_generator
    report_automation = Automation(
        asset=forecast_automation.asset,
        type="reporting",
        name="generator-free report",
        cronstr="0 1 * * *",
        parameters={},
    )
    fresh_db.session.add(report_automation)

    with pytest.raises(IntegrityError):
        fresh_db.session.commit()


def test_schedule_automation_generator_describes_its_scheduler_and_config(
    fresh_db, automation_with_generator
):
    """A schedule automation's generator names the scheduler, and records the flex config it computes under."""
    forecast_automation, _ = automation_with_generator
    schedule_automation = build_schedule_automation(
        forecast_automation.asset,
        name="scheduling the asset",
        cronstr="0 * * * *",
        parameters={"duration": "PT1H"},
    )
    fresh_db.session.add(schedule_automation)
    fresh_db.session.commit()

    generator = schedule_automation.generator
    assert generator is not None
    assert generator.type == "scheduler"
    assert generator.model == "StorageScheduler"
    config = generator.attributes["data_generator"]["config"]
    assert config["asset"] == forecast_automation.asset.id
    # The flex config is recorded as the asset tree and the trigger message spell it, not as timing.
    assert set(config) == {"asset", "flex-model", "flex-context"}


@pytest.fixture()
def clean_scheduling_redis(app):
    app.redis_connection.flushdb()
    yield
    app.redis_connection.flushdb()


def test_run_schedule_automation(
    fresh_db,
    app,
    add_battery_assets_fresh_db,
    add_market_prices_fresh_db,
    clean_scheduling_redis,
):
    """A schedules automation queues a scheduling job carrying trigger meta data."""
    battery = add_battery_assets_fresh_db["Test battery"]
    message = message_for_trigger_schedule()
    flex_model = message.pop("flex-model")
    flex_model["sensor"] = battery.sensors[0].id

    automation = build_schedule_automation(
        battery,
        name="Nightly schedules",
        cronstr="0 0 * * *",
        parameters={**message, "flex-model": [flex_model]},
    )
    fresh_db.session.add(automation)
    fresh_db.session.flush()

    returns = run_automation(automation)
    assert returns["n_jobs"] == 1

    job = Job.fetch(returns["job_id"], connection=app.queues["scheduling"].connection)
    assert job.meta["trigger"] == {
        "origin": "automation",
        "automation_id": automation.id,
    }


def test_a_durable_run_schedules_what_it_was_planned_with(
    fresh_db,
    app,
    add_battery_assets_fresh_db,
    add_market_prices_fresh_db,
    clean_scheduling_redis,
):
    """A run dispatched from its own record schedules its stored parameters, and names itself on the job.

    The automation's parameters may have moved on since the run was planned,
    so a retry must re-queue the run's plan rather than today's settings.
    """
    battery = add_battery_assets_fresh_db["Test battery"]
    message = message_for_trigger_schedule()
    flex_model = message.pop("flex-model")
    flex_model["sensor"] = battery.sensors[0].id
    planned_parameters = {**message, "flex-model": [flex_model]}

    automation = build_schedule_automation(
        battery,
        name="Nightly schedules",
        cronstr="0 0 * * *",
        parameters=planned_parameters,
    )
    fresh_db.session.add(automation)
    fresh_db.session.flush()
    run = AutomationRun(
        automation=automation,
        scheduled_at=datetime(2026, 8, 5, 1, 0, tzinfo=timezone.utc),
        revision=automation.revision,
        automation_type=automation.type,
        generator_id=automation.generator_id,
        dispatch_state="claimed",
        execution_state="pending",
        parameters=planned_parameters,
        plan={},
    )
    fresh_db.session.add(run)
    fresh_db.session.flush()
    # The automation is edited after the run was planned, to a duration the run must not pick up.
    automation.parameters = {**planned_parameters, "duration": "PT6H"}
    fresh_db.session.flush()

    returns = run_automation(automation, automation_run=run)

    job = Job.fetch(returns["job_id"], connection=app.queues["scheduling"].connection)
    assert job.meta["trigger"] == {
        "origin": "automation",
        "automation_id": automation.id,
        "automation_run_id": run.id,
    }
    assert job.kwargs["end"] - job.kwargs["start"] == isodate.parse_duration(
        planned_parameters["duration"]
    )


def _planned_schedule_run(fresh_db, battery, sequential: bool):
    """Set up a schedule automation on the battery, and the durable run a runner would have claimed for it."""
    message = message_for_trigger_schedule()
    flex_model = message.pop("flex-model")
    flex_model["sensor"] = battery.sensors[0].id
    parameters = {**message, "flex-model": [flex_model], "sequential": sequential}
    automation = build_schedule_automation(
        battery,
        name="Nightly schedules",
        cronstr="0 0 * * *",
        parameters=parameters,
    )
    fresh_db.session.add(automation)
    fresh_db.session.flush()
    run = AutomationRun(
        automation=automation,
        scheduled_at=datetime(2026, 8, 5, 1, 0, tzinfo=timezone.utc),
        revision=automation.revision,
        automation_type=automation.type,
        generator_id=automation.generator_id,
        dispatch_state="claimed",
        execution_state="pending",
        parameters=parameters,
        plan={},
    )
    fresh_db.session.add(run)
    fresh_db.session.commit()
    return automation, run


@pytest.mark.parametrize(
    "sequential, expected_jobs",
    [(False, ["schedule"]), (True, ["device-{sensor_id}", "wrap-up"])],
)
def test_a_schedule_run_records_how_its_jobs_ended(
    fresh_db,
    app,
    add_battery_assets_fresh_db,
    add_market_prices_fresh_db,
    clean_scheduling_redis,
    sequential,
    expected_jobs,
):
    """A schedule run records each job it queued, and succeeds once the workers finished all of them.

    A sequential schedule's device jobs are named after the sensor they schedule.
    """
    from flexmeasures.data.services.scheduling import handle_scheduling_exception
    from flexmeasures.utils.job_utils import work_on_rq

    battery = add_battery_assets_fresh_db["Test battery"]
    automation, run = _planned_schedule_run(fresh_db, battery, sequential)
    run_id = run.id
    run_automation(automation, automation_run=run)
    run = fresh_db.session.get(AutomationRun, run_id)
    assert [intent.logical_job_key for intent in run.job_intents] == sorted(
        key.format(sensor_id=battery.sensors[0].id) for key in expected_jobs
    )
    assert {intent.status for intent in run.job_intents} == {"queued"}

    work_on_rq(app.queues["scheduling"], exc_handler=handle_scheduling_exception)

    fresh_db.session.expire_all()
    run = fresh_db.session.get(AutomationRun, run_id)
    assert {intent.status for intent in run.job_intents} == {"succeeded"}
    assert run.execution_state == "succeeded"
    assert run.execution_completed_at is not None


@pytest.mark.parametrize("sequential", [False, True])
def test_a_schedule_run_records_a_failed_job(
    fresh_db,
    app,
    add_battery_assets_fresh_db,
    add_market_prices_fresh_db,
    clean_scheduling_redis,
    monkeypatch,
    sequential,
):
    """A schedule run whose job fails is failed, with the job's error, and over once nothing of it runs any more.

    A failed device job of a sequential schedule makes its wrap-up job fail, too, reporting on it;
    the run keeps the device job's error rather than that report.
    """
    from flexmeasures.data.services import scheduling
    from flexmeasures.utils.job_utils import work_on_rq

    automation, run = _planned_schedule_run(
        fresh_db, add_battery_assets_fresh_db["Test battery"], sequential
    )
    run_id = run.id
    run_automation(automation, automation_run=run)

    def refuse_to_save(*args, **kwargs):
        raise ValueError("The database is read-only today.")

    monkeypatch.setattr(scheduling, "save_generator_results", refuse_to_save)
    work_on_rq(
        app.queues["scheduling"], exc_handler=scheduling.handle_scheduling_exception
    )

    fresh_db.session.expire_all()
    run = fresh_db.session.get(AutomationRun, run_id)
    assert run.execution_state == "failed"
    assert run.last_error_type == "ValueError"
    assert run.last_error_message == "The database is read-only today."
    assert run.execution_completed_at is not None
    assert {intent.status for intent in run.job_intents} == {"failed"}


def test_a_sequential_schedule_run_records_the_devices_it_could_not_schedule(
    fresh_db,
    app,
    add_charging_station_assets_fresh_db,
    add_market_prices_fresh_db,
    clean_scheduling_redis,
):
    """A sequential schedule run with an infeasible device records every job of its chain as failed, and ends.

    The devices after the infeasible one are never scheduled, so their jobs never run to record their own outcome.
    The run should record them as failed all the same, rather than leave them queued for good,
    and keep the infeasible device's error as its own.
    """
    from flexmeasures.data.services.scheduling import handle_scheduling_exception
    from flexmeasures.utils.job_utils import work_on_rq

    # A usage above the station's power capacity cannot be met, which stays a hard constraint (see PR #2252)
    charging_station = add_charging_station_assets_fresh_db["Test charging station"]
    infeasible_sensor = charging_station.sensors[0]
    next_sensor = add_charging_station_assets_fresh_db[
        "Test charging station (bidirectional)"
    ].sensors[0]
    price_sensor_id = add_market_prices_fresh_db["epex_da"].id
    parameters = {
        "start": "2015-01-02T00:00:00+01:00",
        "duration": "PT24H",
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
                "soc-min": 0,
                "soc-max": 40,
                "power-capacity": "1 MW",
                "soc-usage": ["10 MW"],
            },
            {"sensor": next_sensor.id, "soc-min": 0, "soc-max": 40},
        ],
    }
    automation = build_schedule_automation(
        charging_station.parent_asset,
        name="Nightly charging schedules",
        cronstr="0 0 * * *",
        parameters=parameters,
    )
    fresh_db.session.add(automation)
    fresh_db.session.flush()
    run = AutomationRun(
        automation=automation,
        scheduled_at=datetime(2026, 8, 5, 1, 0, tzinfo=timezone.utc),
        revision=automation.revision,
        automation_type=automation.type,
        generator_id=automation.generator_id,
        dispatch_state="claimed",
        execution_state="pending",
        parameters=parameters,
        plan={},
    )
    fresh_db.session.add(run)
    fresh_db.session.commit()
    run_id = run.id
    run_automation(automation, automation_run=run)

    work_on_rq(app.queues["scheduling"], exc_handler=handle_scheduling_exception)

    fresh_db.session.expire_all()
    run = fresh_db.session.get(AutomationRun, run_id)
    intents = {intent.logical_job_key: intent for intent in run.job_intents}
    assert {key: intent.status for key, intent in intents.items()} == {
        f"device-{infeasible_sensor.id}": "failed",
        f"device-{next_sensor.id}": "failed",
        "wrap-up": "failed",
    }
    assert intents[f"device-{infeasible_sensor.id}"].last_error_type == (
        "InfeasibleProblemException"
    )
    # The next device was never scheduled, because of the infeasible one
    never_scheduled = intents[f"device-{next_sensor.id}"]
    assert never_scheduled.last_error_type == "UpstreamSchedulingFailure"
    assert f"sensor {infeasible_sensor.id}" in never_scheduled.last_error_message
    assert never_scheduled.finished_at is not None

    assert run.execution_state == "failed"
    assert run.execution_completed_at is not None
    assert run.last_error_type == "InfeasibleProblemException"


@pytest.mark.parametrize(
    "error, explanation",
    [
        (ValueError("The database is read-only today."), None),
        (
            UnknownPricesException("Prices unknown for planning window. (sensor 1)"),
            "There are no prices on sensor 1 for the period to plan.",
        ),
    ],
)
def test_a_failed_schedule_run_is_reported_by_monitoring(
    fresh_db,
    app,
    add_battery_assets_fresh_db,
    add_market_prices_fresh_db,
    clean_scheduling_redis,
    monkeypatch,
    error,
    explanation,
):
    """A schedule run whose job failed on the worker shows up in the monitoring digests, with the job's error.

    The host digest lists it with the error itself.
    The account admin of the asset's organisation, who is subscribed to it by default, only hears about an error they can do something about, in plain words.
    """
    from flexmeasures.cli.monitor import monitor_automations
    from flexmeasures.data.services import scheduling
    from flexmeasures.data.services.automations import (
        mark_automation_run_dispatch_queued,
    )
    from flexmeasures.utils.job_utils import work_on_rq

    automation, run = _planned_schedule_run(
        fresh_db, add_battery_assets_fresh_db["Test battery"], sequential=False
    )
    run_automation(automation, automation_run=run)
    # Its dispatch went through, as a runner would record, so only its execution can fail.
    mark_automation_run_dispatch_queued(run.id)

    def refuse_to_save(*args, **kwargs):
        raise error

    monkeypatch.setattr(scheduling, "save_generator_results", refuse_to_save)
    work_on_rq(
        app.queues["scheduling"], exc_handler=scheduling.handle_scheduling_exception
    )

    with app.mail.record_messages() as outbox:
        result = app.test_cli_runner().invoke(
            monitor_automations, ["--recipient", "ops@example.test"]
        )

    assert result.exit_code == 0, result.output
    [host_digest] = [message for message in outbox if message.bcc]
    assert (
        f"Automation {automation.id} 'Nightly schedules' (scheduling)"
        in host_digest.body
    )
    assert "failed once (execution failed: 1)" in host_digest.body
    assert f"last error: {type(error).__name__}: {error}" in host_digest.body
    user_digests = [message for message in outbox if not message.bcc]
    if explanation is None:
        assert user_digests == []
    else:
        [admin_digest] = user_digests
        assert admin_digest.recipients == ["test_prosumer_user_2@seita.nl"]
        assert "did not finish its schedule" in admin_digest.body
        assert explanation in admin_digest.body


def test_a_schedule_job_queued_outside_a_run_is_not_recorded(
    fresh_db,
    app,
    add_battery_assets_fresh_db,
    add_market_prices_fresh_db,
    clean_scheduling_redis,
):
    """Running an automation on demand has no run to record its job on, and its job runs as it always did."""
    from flexmeasures.data.models.automations import AutomationRunJob
    from flexmeasures.data.services.scheduling import handle_scheduling_exception
    from flexmeasures.utils.job_utils import work_on_rq

    automation, _ = _planned_schedule_run(
        fresh_db, add_battery_assets_fresh_db["Test battery"], sequential=False
    )
    returns = run_automation(automation)
    work_on_rq(app.queues["scheduling"], exc_handler=handle_scheduling_exception)

    job = Job.fetch(returns["job_id"], connection=app.queues["scheduling"].connection)
    assert job.is_finished
    assert fresh_db.session.scalars(select(AutomationRunJob)).all() == []


def test_run_day_ahead_schedule_automation(
    fresh_db,
    app,
    add_battery_assets_fresh_db,
    add_market_prices_fresh_db,
    clean_scheduling_redis,
):
    """A schedule automation's offsets place the queued job's window relative to the run it was due for, on its own clock."""
    from datetime import datetime, timezone

    battery = add_battery_assets_fresh_db["Test battery"]
    message = message_for_trigger_schedule()
    message.pop("start")
    message.pop("duration")
    flex_model = message.pop("flex-model")
    flex_model["sensor"] = battery.sensors[0].id

    automation = build_schedule_automation(
        battery,
        name="Day-ahead schedules",
        cronstr="0 12 * * *",
        timezone="Europe/Amsterdam",
        parameters={
            **message,
            "flex-model": [flex_model],
            "start-offset": "1D,DB",
            "duration": "P1D",
        },
    )
    fresh_db.session.add(automation)
    fresh_db.session.flush()

    # due at noon in Amsterdam.
    returns = run_automation(
        automation, scheduled_at=datetime(2026, 3, 27, 11, 0, tzinfo=timezone.utc)
    )
    job = Job.fetch(returns["job_id"], connection=app.queues["scheduling"].connection)
    assert job.meta["scheduler_kwargs"]["start"] == "2026-03-28T00:00:00+01:00"
    assert job.meta["scheduler_kwargs"]["end"] == "2026-03-29T00:00:00+01:00"


def test_a_schedule_automations_generator_is_resolved_on_its_own_clock(
    fresh_db,
    app,
    add_battery_assets_fresh_db,
    add_market_prices_fresh_db,
    clean_scheduling_redis,
    mocker,
):
    """The data source a run records under is resolved for the same window as the run itself.

    The platform clock (Asia/Seoul here) would put "1D,DB" eight hours from where the automation's own clock does,
    and, without the run's own time, a day entirely elsewhere,
    so a generator resolved that way describes a different window than the schedule it belongs to.
    """
    from datetime import datetime, timezone

    import pandas as pd

    from flexmeasures.data.services import scheduling

    battery = add_battery_assets_fresh_db["Test battery"]
    message = message_for_trigger_schedule()
    message.pop("start")
    message.pop("duration")
    flex_model = message.pop("flex-model")
    flex_model["sensor"] = battery.sensors[0].id

    automation = build_schedule_automation(
        battery,
        name="Day-ahead schedules",
        cronstr="0 12 * * *",
        timezone="Europe/Amsterdam",
        parameters={
            **message,
            "flex-model": [flex_model],
            "start-offset": "1D,DB",
            "duration": "P1D",
        },
    )
    fresh_db.session.add(automation)
    fresh_db.session.flush()

    get_scheduler_instance = mocker.spy(scheduling, "get_scheduler_instance")
    run_automation(
        automation, scheduled_at=datetime(2026, 3, 27, 11, 0, tzinfo=timezone.utc)
    )
    # The schedulers are handed a start as a datetime here and as its ISO string there, so compare the moments.
    starts = {
        pd.Timestamp(call.kwargs["scheduler_params"]["start"])
        for call in get_scheduler_instance.call_args_list
    }
    assert starts == {pd.Timestamp("2026-03-28T00:00:00+01:00")}


@pytest.mark.parametrize("sequential", (False, True))
def test_run_minimal_schedule_automation_with_stored_flex_config(
    fresh_db,
    app,
    add_battery_assets_fresh_db,
    add_market_prices_fresh_db,
    clean_scheduling_redis,
    sequential,
):
    """A minimal trigger inherits a single device's flex config from the asset tree."""
    battery = add_battery_assets_fresh_db["Test battery"]
    building = battery.parent_asset
    power_sensor = next(sensor for sensor in battery.sensors if sensor.name == "power")
    battery.flex_model = {
        "consumption": {"sensor": power_sensor.id},
        "soc-at-start": "2.5 MWh",
        "soc-min": "0 MWh",
        "soc-max": "5 MWh",
        "power-capacity": "2 MW",
    }
    automation = build_schedule_automation(
        building,
        name="Minimal stored-flex schedule",
        cronstr="0 * * * *",
        parameters={"duration": "PT1H", "sequential": sequential},
    )
    fresh_db.session.add(automation)
    fresh_db.session.commit()

    returns = run_automation(automation)
    job = Job.fetch(returns["job_id"], connection=app.redis_connection)

    if sequential:
        assert returns["n_jobs"] == 2
        device_job = Job.fetch(job.args[0][0], connection=app.redis_connection)
        assert device_job.meta["asset_or_sensor"] == {
            "id": power_sensor.id,
            "class": "Sensor",
        }
    else:
        assert returns["n_jobs"] == 1
        assert job.meta["asset_or_sensor"] == {"id": building.id, "class": "Asset"}


def test_schedule_automation_follows_its_asset_flex_config(
    fresh_db,
    app,
    add_battery_assets_fresh_db,
    add_market_prices_fresh_db,
    clean_scheduling_redis,
):
    """Editing the asset's flex config moves the automation to another data generator.

    A schedule automation's generator describes the flex config the scheduler computes under,
    and that config is the trigger message merged with what the asset tree stores,
    so a change to the asset shows up as a different generator on the automation's next run.
    """
    battery = add_battery_assets_fresh_db["Test battery"]
    building = battery.parent_asset
    power_sensor = next(sensor for sensor in battery.sensors if sensor.name == "power")
    battery.flex_model = {
        "consumption": {"sensor": power_sensor.id},
        "soc-min": "0 MWh",
        "soc-max": "5 MWh",
        "power-capacity": "2 MW",
    }
    automation = build_schedule_automation(
        building,
        name="Schedule following the asset",
        cronstr="0 * * * *",
        parameters={"duration": "PT1H"},
    )
    fresh_db.session.add(automation)
    fresh_db.session.commit()

    run_automation(automation)
    generator_before = automation.generator
    assert "2 MW" in str(
        generator_before.attributes["data_generator"]["config"]["flex-model"]
    )

    # The site can now draw less power, which is a different configuration to schedule under.
    battery.flex_model = {**battery.flex_model, "power-capacity": "1 MW"}
    fresh_db.session.commit()

    run_automation(automation)
    generator_after = automation.generator
    assert generator_after.id != generator_before.id
    assert "1 MW" in str(
        generator_after.attributes["data_generator"]["config"]["flex-model"]
    )
    # Both describe the same scheduler, so only the configuration tells them apart.
    assert generator_after.model == generator_before.model
    assert generator_after.version == generator_before.version


def test_minimal_schedule_automation_reports_stored_flex_sensors(
    fresh_db, add_battery_assets_fresh_db
):
    battery = add_battery_assets_fresh_db["Test battery"]
    building = battery.parent_asset
    power_sensor = next(sensor for sensor in battery.sensors if sensor.name == "power")
    price_sensor = fresh_db.session.get(
        Sensor, battery.flex_context["consumption-price"]["sensor"]
    )
    building.flex_context = {
        **building.flex_context,
        "consumption-price": {"sensor": price_sensor.id},
    }
    battery.flex_model = {
        "consumption": {"sensor": power_sensor.id},
        "soc-at-start": "2.5 MWh",
        "soc-min": "0 MWh",
        "soc-max": "5 MWh",
        "power-capacity": "2 MW",
    }
    automation = build_schedule_automation(
        building,
        name="Minimal stored-flex sensor details",
        cronstr="0 * * * *",
        parameters={"duration": "PT1H"},
    )
    fresh_db.session.add(automation)
    fresh_db.session.commit()

    sensors = resolve_automation_sensors(automation)

    assert sensors["output_sensors"] == [power_sensor]
    assert price_sensor in sensors["input_sensors"]
    assert get_automations_feeding_sensor(power_sensor) == [automation]


def test_schedule_automation_stats_include_descendant_jobs_once(
    fresh_db, app, automation_with_generator, clean_scheduling_redis
):
    forecast_automation, _ = automation_with_generator
    root = forecast_automation.asset
    child = GenericAsset(
        name="automation child",
        generic_asset_type=root.generic_asset_type,
        parent_asset=root,
    )
    child_sensor = Sensor(
        name="child power",
        generic_asset=child,
        event_resolution=timedelta(minutes=15),
        unit="MW",
    )
    schedule_automation = build_schedule_automation(
        root,
        name="descendant schedules",
        cronstr="0 * * * *",
        parameters={"duration": "PT1H"},
    )
    fresh_db.session.add_all([child_sensor, schedule_automation])
    fresh_db.session.flush()

    queue = app.queues["scheduling"]
    job = Job.create(
        "flexmeasures.utils.time_utils.server_now", connection=queue.connection
    )
    job.meta["trigger"] = {
        "origin": "automation",
        "automation_id": schedule_automation.id,
    }
    job.save_meta()
    queue.enqueue_job(job)
    app.job_map.add(root.id, job.id, "scheduling", "asset")
    app.job_map.add(child_sensor.id, job.id, "scheduling", "sensor")

    child_job = Job.create(
        "flexmeasures.utils.time_utils.server_now", connection=queue.connection
    )
    child_job.meta["trigger"] = {
        "origin": "automation",
        "automation_id": schedule_automation.id,
    }
    child_job.save_meta()
    queue.enqueue_job(child_job)
    app.job_map.add(child_sensor.id, child_job.id, "scheduling", "sensor")

    other_job = Job.create(
        "flexmeasures.utils.time_utils.server_now", connection=queue.connection
    )
    other_job.meta["trigger"] = {
        "origin": "automation",
        "automation_id": schedule_automation.id + 1,
    }
    other_job.save_meta()
    queue.enqueue_job(other_job)
    app.job_map.add(child_sensor.id, other_job.id, "scheduling", "sensor")

    assert get_automation_job_stats(schedule_automation) == {"queued": 2}


def test_automation_stats_take_a_fixed_number_of_redis_round_trips(
    fresh_db, app, automation_with_generator, clean_scheduling_redis
):
    """Counting an automation's jobs costs the same few Redis round trips, however many sensors and jobs it covers.

    The automations page asks for these counts every minute, so a round trip per sensor or per job adds up.
    Commands sent in a pipeline share one round trip, so only direct commands and pipelines are counted.
    """
    forecast_automation, _ = automation_with_generator
    root = forecast_automation.asset
    child = GenericAsset(
        name="automation child",
        generic_asset_type=root.generic_asset_type,
        parent_asset=root,
    )
    child_sensors = [
        Sensor(
            name=f"child power {i}",
            generic_asset=child,
            event_resolution=timedelta(minutes=15),
            unit="MW",
        )
        for i in range(3)
    ]
    schedule_automation = build_schedule_automation(
        root,
        name="schedules over many sensors",
        cronstr="0 * * * *",
        parameters={"duration": "PT1H"},
    )
    fresh_db.session.add_all([*child_sensors, schedule_automation])
    fresh_db.session.flush()

    queue = app.queues["scheduling"]
    statuses = [JobStatus.FINISHED] * 4 + [JobStatus.FAILED] * 2 + [None] * 3
    for i, status in enumerate(statuses):
        job = Job.create(
            "flexmeasures.utils.time_utils.server_now", connection=queue.connection
        )
        job.meta["trigger"] = {
            "origin": "automation",
            "automation_id": schedule_automation.id,
        }
        job.save_meta()
        queue.enqueue_job(job)
        if status is not None:
            job.set_status(status)
        sensor = child_sensors[i % len(child_sensors)]
        app.job_cache.add(sensor.id, job.id, "scheduling", "sensor")

    connection = app.redis_connection
    with (
        patch.object(
            connection, "execute_command", wraps=connection.execute_command
        ) as direct_commands,
        patch.object(connection, "pipeline", wraps=connection.pipeline) as pipelines,
    ):
        stats = get_automation_job_stats(schedule_automation)

    assert stats == {"finished": 4, "failed": 2, "queued": 3}
    # One ping, then one pipeline for the job IDs of all sensors and one for all jobs.
    assert direct_commands.call_count == 1
    assert pipelines.call_count == 2


def test_automation_has_valid_timezone_and_aware_cursor(automation_with_generator):
    automation, _ = automation_with_generator

    assert automation.timezone == "Asia/Seoul"
    assert automation.cursor.tzinfo is not None
    assert automation.cursor.utcoffset() == timezone.utc.utcoffset(None)


def test_automation_rejects_invalid_timezone(automation_with_generator):
    automation, _ = automation_with_generator

    with pytest.raises(ValueError, match="does not exist"):
        automation.timezone = "Europe/NotAmsterdam"


def test_a_scheduler_that_cannot_work_out_its_config_says_the_sensors_are_unknown(
    fresh_db, app, add_battery_assets_fresh_db, add_market_prices_fresh_db, mocker
):
    """A failure while collecting the flex config is reported as unknown sensors, not raised raw.

    Callers handle `AutomationSensorsUnknown`,
    so letting a scheduler's own `ValueError` through would reach the API as an unexpected failure instead.
    A `ValidationError` is deliberately not wrapped: it says the parameters are wrong, which the caller reports as such.
    """
    from marshmallow import ValidationError

    from flexmeasures.data.services.automations import (
        AutomationSensorsUnknown,
        resolve_schedule_automation_sensors,
    )

    battery = add_battery_assets_fresh_db["Test battery"]
    message = message_for_trigger_schedule()
    flex_model = message.pop("flex-model")
    flex_model["sensor"] = battery.sensors[0].id
    parameters = {**message, "flex-model": [flex_model]}

    mocker.patch(
        "flexmeasures.data.models.planning.Scheduler.collect_flex_config",
        side_effect=ValueError("no flex config to be had"),
    )
    with pytest.raises(AutomationSensorsUnknown, match="no flex config to be had"):
        resolve_schedule_automation_sensors(parameters, battery.id)

    # Parameters that do not form a schedule trigger at all stay a ValidationError.
    with pytest.raises(ValidationError):
        resolve_schedule_automation_sensors({"duration": "not a duration"}, battery.id)


def test_an_automations_schedule_refuses_a_sensor_nobody_checked(
    fresh_db, app, add_battery_assets_fresh_db, add_market_prices_fresh_db, mocker
):
    """A scheduler returning results for an undeclared sensor is refused, rather than recording on it.

    An automation's output sensors are checked against its creator's permissions when it is created,
    and those are predicted from the fields that name them.
    A sensor the prediction misses is read as an input instead,
    so it is checked for read access where recording data calls for create-children access.
    """
    import pandas as pd

    from flexmeasures.data.models.planning.storage import StorageScheduler
    from flexmeasures.data.services.generator_results import (
        GeneratorWritesUncheckedSensor,
    )
    from flexmeasures.data.services.scheduling import make_schedule

    battery = add_battery_assets_fresh_db["Test battery"]
    scheduled_sensor = battery.sensors[0]
    # A sensor of another asset, which the automation never declared and nobody was checked against.
    other_sensor = add_battery_assets_fresh_db["Test small battery"].sensors[0]

    message = message_for_trigger_schedule()
    flex_model = message.pop("flex-model")
    flex_model["sensor"] = scheduled_sensor.id
    automation = build_schedule_automation(
        battery,
        name="Nightly schedules",
        cronstr="0 0 * * *",
        parameters={**message, "flex-model": [flex_model]},
    )
    fresh_db.session.add(automation)
    fresh_db.session.commit()

    job = mocker.Mock()
    job.meta = {"trigger": {"origin": "automation", "automation_id": automation.id}}
    mocker.patch(
        "flexmeasures.data.services.scheduling.get_current_job", return_value=job
    )
    mocker.patch.object(
        StorageScheduler,
        "compute",
        return_value=[
            {
                "name": "unchecked_schedule",
                "sensor": other_sensor,
                "data": pd.Series(
                    [1.0],
                    index=pd.date_range(
                        "2015-01-01T00:00:00+01:00", periods=1, freq="15min"
                    ),
                ),
            }
        ],
    )

    with pytest.raises(GeneratorWritesUncheckedSensor, match=str(other_sensor.id)):
        make_schedule(
            asset_or_sensor={"class": "Asset", "id": battery.id},
            start=pd.Timestamp("2015-01-01T00:00:00+01:00").to_pydatetime(),
            end=pd.Timestamp("2015-01-02T00:00:00+01:00").to_pydatetime(),
            resolution=timedelta(minutes=15),
            flex_model=[flex_model],
            flex_context={},
        )


def test_a_refused_schedule_job_keeps_its_meta(
    fresh_db, app, add_battery_assets_fresh_db, add_market_prices_fresh_db, mocker
):
    """A schedule job refused for an unchecked sensor keeps its meta readable, and records the refusal in it.

    The scheduling queue's exception handler stores the refusal itself in the job's meta, which RQ pickles.
    A refusal that cannot be unpickled makes RQ replace the whole meta on the next fetch,
    losing the trigger, the scheduler info and everything else the API and failure attribution read from it.
    Calling make_schedule directly, as the test above does, never pickles anything, so this one runs a worker.
    """
    import pandas as pd
    from rq.job import Job

    from flexmeasures.data.models.planning.storage import StorageScheduler
    from flexmeasures.data.services.generator_results import (
        GeneratorWritesUncheckedSensor,
    )
    from flexmeasures.data.services.scheduling import (
        handle_scheduling_exception,
        make_schedule,
    )
    from flexmeasures.utils.job_utils import work_on_rq

    battery = add_battery_assets_fresh_db["Test battery"]
    scheduled_sensor = battery.sensors[0]
    other_sensor = add_battery_assets_fresh_db["Test small battery"].sensors[0]

    message = message_for_trigger_schedule()
    flex_model = message.pop("flex-model")
    flex_model["sensor"] = scheduled_sensor.id
    automation = build_schedule_automation(
        battery,
        name="Nightly schedules",
        cronstr="0 0 * * *",
        parameters={**message, "flex-model": [flex_model]},
    )
    fresh_db.session.add(automation)
    fresh_db.session.commit()

    mocker.patch.object(
        StorageScheduler,
        "compute",
        return_value=[
            {
                "name": "unchecked_schedule",
                "sensor": other_sensor,
                "data": pd.Series(
                    [1.0],
                    index=pd.date_range(
                        "2015-01-01T00:00:00+01:00", periods=1, freq="15min"
                    ),
                ),
            }
        ],
    )
    queue = app.queues["scheduling"]
    job = Job.create(
        make_schedule,
        kwargs=dict(
            asset_or_sensor={"class": "Asset", "id": battery.id},
            start=pd.Timestamp("2015-01-01T00:00:00+01:00").to_pydatetime(),
            end=pd.Timestamp("2015-01-02T00:00:00+01:00").to_pydatetime(),
            resolution=timedelta(minutes=15),
            flex_model=[flex_model],
            flex_context={},
        ),
        connection=queue.connection,
        meta={"trigger": {"origin": "automation", "automation_id": automation.id}},
    )
    queue.enqueue_job(job)
    work_on_rq(queue, exc_handler=handle_scheduling_exception, job=job)

    fetched = Job.fetch(job.id, connection=queue.connection)
    assert fetched.is_failed
    assert "unserialized" not in fetched.meta, "RQ could not read the meta back"
    assert fetched.meta["trigger"]["automation_id"] == automation.id
    # The refusal is stored as a summary that keeps its facts, so that a reader need not parse the message.
    refusal = fetched.meta["exception"]
    assert refusal["type"] == GeneratorWritesUncheckedSensor.__name__
    assert refusal["refused_sensor_ids"] == [other_sensor.id]
    assert refusal["automation_id"] == automation.id
    assert str(other_sensor.id) in refusal["message"]


def test_a_job_that_is_not_an_automations_is_held_to_nothing(app, fresh_db, mocker):
    """Only an automation's jobs are held to a declared set; everything else keeps its existing freedom.

    A schedule triggered through the API or the CLI has its sensors checked against the requester
    at trigger time, so there is nothing for this guard to add there.
    """
    from flexmeasures.data.services.automations import (
        sensors_automation_job_may_record_on,
    )

    assert sensors_automation_job_may_record_on(None) is None

    api_job = mocker.Mock()
    api_job.meta = {"trigger": {"origin": "API"}}
    assert sensors_automation_job_may_record_on(api_job) is None

    # An automation deleted since its job was queued leaves nothing to hold the job to.
    gone = mocker.Mock()
    gone.meta = {"trigger": {"origin": "automation", "automation_id": 999999}}
    assert sensors_automation_job_may_record_on(gone) is None


def test_an_automation_whose_sensors_are_unknown_records_nothing(
    fresh_db, app, add_battery_assets_fresh_db, add_market_prices_fresh_db, mocker
):
    """A guard that cannot work out what is permitted permits nothing, rather than everything.

    The alternative, proceeding unchecked, is what the run-time check exists to stop.
    """
    from flexmeasures.data.services.automations import AutomationSensorsUnknown
    from flexmeasures.data.services.automations import (
        sensors_automation_job_may_record_on,
    )

    battery = add_battery_assets_fresh_db["Test battery"]
    message = message_for_trigger_schedule()
    flex_model = message.pop("flex-model")
    flex_model["sensor"] = battery.sensors[0].id
    automation = build_schedule_automation(
        battery,
        name="Unknowable sensors",
        cronstr="0 0 * * *",
        parameters={**message, "flex-model": [flex_model]},
    )
    fresh_db.session.add(automation)
    fresh_db.session.commit()

    mocker.patch(
        "flexmeasures.data.services.automations.resolve_automation_sensors",
        side_effect=AutomationSensorsUnknown("cannot tell"),
    )
    job = mocker.Mock()
    job.meta = {"trigger": {"origin": "automation", "automation_id": automation.id}}

    assert sensors_automation_job_may_record_on(job) == set()


def _schedule_run(db, automation, parameters) -> AutomationRun:
    run = AutomationRun(
        automation=automation,
        scheduled_at=datetime(2026, 8, 5, 1, 0, tzinfo=timezone.utc),
        revision=automation.revision,
        automation_type=automation.type,
        generator_id=automation.generator_id,
        dispatch_state="claimed",
        execution_state="pending",
        parameters=parameters,
        plan={},
    )
    db.session.add(run)
    db.session.flush()
    return run


@pytest.mark.parametrize("sequential", (False, True))
def test_a_schedule_run_names_its_jobs_after_the_run(
    fresh_db,
    app,
    add_battery_assets_fresh_db,
    add_market_prices_fresh_db,
    clean_scheduling_redis,
    sequential,
):
    """A schedule run's jobs carry IDs derived from the run, which is what lets a second attempt recognise them."""
    battery = add_battery_assets_fresh_db["Test battery"]
    building = battery.parent_asset
    power_sensor = next(sensor for sensor in battery.sensors if sensor.name == "power")
    battery.flex_model = {
        "consumption": {"sensor": power_sensor.id},
        "soc-at-start": "2.5 MWh",
        "soc-min": "0 MWh",
        "soc-max": "5 MWh",
        "power-capacity": "2 MW",
    }
    parameters = {"duration": "PT1H", "sequential": sequential}
    automation = build_schedule_automation(
        building,
        name="Stored-flex schedule",
        cronstr="0 * * * *",
        parameters=parameters,
    )
    fresh_db.session.add(automation)
    fresh_db.session.commit()
    run = _schedule_run(fresh_db, automation, parameters)

    returns = run_automation(automation, automation_run=run)

    if sequential:
        assert returns["job_id"] == f"automation-run-{run.id}-wrap-up"
        job = Job.fetch(returns["job_id"], connection=app.redis_connection)
        assert job.args[0] == [f"automation-run-{run.id}-device-{power_sensor.id}"]
    else:
        assert returns["job_id"] == f"automation-run-{run.id}-schedule"
    assert {intent.logical_job_key for intent in run.job_intents} == (
        {f"device-{power_sensor.id}", "wrap-up"} if sequential else {"schedule"}
    )
    assert all(intent.status == "queued" for intent in run.job_intents)
    assert all(intent.queue == "scheduling" for intent in run.job_intents)


def test_a_sequential_schedule_run_records_its_device_chain():
    """Each device job of a sequential schedule run waits on the one before it, and its intent says so, as the automation's details show."""
    from types import SimpleNamespace

    from flexmeasures.data.services.automations import _plan_schedule_jobs

    specs = _plan_schedule_jobs(
        7, [SimpleNamespace(id=sensor_id) for sensor_id in (3, 1, 2)], sequential=True
    )
    assert {spec["logical_job_key"]: spec["depends_on"] for spec in specs} == {
        "device-3": [],
        "device-1": ["device-3"],
        "device-2": ["device-1"],
        "wrap-up": ["device-3", "device-1", "device-2"],
    }


@pytest.mark.parametrize("sequential", (False, True))
def test_dispatching_a_schedule_run_again_queues_no_second_schedule(
    fresh_db,
    app,
    add_battery_assets_fresh_db,
    add_market_prices_fresh_db,
    clean_scheduling_redis,
    sequential,
):
    """A run dispatched twice leaves the jobs of the first attempt alone, rather than scheduling a device again."""
    battery = add_battery_assets_fresh_db["Test battery"]
    building = battery.parent_asset
    power_sensor = next(sensor for sensor in battery.sensors if sensor.name == "power")
    battery.flex_model = {
        "consumption": {"sensor": power_sensor.id},
        "soc-at-start": "2.5 MWh",
        "soc-min": "0 MWh",
        "soc-max": "5 MWh",
        "power-capacity": "2 MW",
    }
    parameters = {"duration": "PT1H", "sequential": sequential}
    automation = build_schedule_automation(
        building,
        name="Stored-flex schedule",
        cronstr="0 * * * *",
        parameters=parameters,
    )
    fresh_db.session.add(automation)
    fresh_db.session.commit()
    run = _schedule_run(fresh_db, automation, parameters)
    queue = app.queues["scheduling"]

    first = run_automation(automation, automation_run=run)
    queued_after_first = set(queue.job_ids) | set(
        queue.deferred_job_registry.get_job_ids()
    )

    second = run_automation(automation, automation_run=run)
    queued_after_second = set(queue.job_ids) | set(
        queue.deferred_job_registry.get_job_ids()
    )

    assert second["job_id"] == first["job_id"]
    assert (
        queued_after_second == queued_after_first
    ), "the second attempt queued a job the first one had already queued"


def _two_device_schedule_run(
    db, batteries, parameters: dict, scheduled_at: datetime
) -> tuple[AutomationRun, list[Sensor]]:
    """Give the building of the test battery a second battery, and a sequential schedule run over both of them."""
    battery = batteries["Test battery"]
    building = battery.parent_asset
    power_sensors = [
        next(sensor for sensor in battery.sensors if sensor.name == "power")
    ]
    second_battery = GenericAsset(
        name="Second battery",
        generic_asset_type=battery.generic_asset_type,
        parent_asset=building,
        owner=battery.owner,
        attributes=dict(battery.attributes),
        flex_context=dict(battery.flex_context or {}),
    )
    db.session.add(second_battery)
    db.session.flush()
    power_sensors.append(
        Sensor(
            name="power",
            generic_asset=second_battery,
            event_resolution=power_sensors[0].event_resolution,
            unit=power_sensors[0].unit,
        )
    )
    db.session.add(power_sensors[1])
    db.session.flush()
    for asset, sensor, soc_at_start in zip(
        (battery, second_battery), power_sensors, ("2.5 MWh", "1 MWh")
    ):
        asset.flex_model = {
            "consumption": {"sensor": sensor.id},
            "soc-at-start": soc_at_start,
            "soc-min": "0 MWh",
            "soc-max": "5 MWh",
            "power-capacity": "1 MW",
        }
    automation = build_schedule_automation(
        building,
        name="Two batteries",
        cronstr="0 * * * *",
        timezone="UTC",
        parameters=parameters,
    )
    db.session.add(automation)
    db.session.commit()
    run = _schedule_run(db, automation, parameters)
    run.scheduled_at = scheduled_at
    db.session.commit()
    return run, power_sensors


def _dispatch_dying_after_the_first_device(run: AutomationRun):
    """Dispatch a run whose runner loses Redis once it has queued the job of the first device."""
    from flexmeasures.data.services import scheduling
    from flexmeasures.data.services.automations import (
        ClaimedAutomationRun,
        dispatch_automation_run,
    )

    original = scheduling.create_scheduling_job
    calls = []

    def dying(*args, **kwargs):
        calls.append(kwargs.get("job_id"))
        if len(calls) == 2:
            raise ConnectionError("Lost Redis between two devices.")
        return original(*args, **kwargs)

    with patch.object(scheduling, "create_scheduling_job", dying):
        with pytest.raises(ConnectionError):
            dispatch_automation_run(ClaimedAutomationRun(run=run, attempt=None))


def test_resuming_a_schedule_run_leaves_the_jobs_of_its_first_attempt_as_they_were(
    fresh_db,
    app,
    add_battery_assets_fresh_db,
    add_market_prices_fresh_db,
    clean_scheduling_redis,
):
    """A resumed run queues the devices it still owes, without touching the job a worker already finished.

    Creating that job again would overwrite the meta its worker recorded,
    after which its schedule can no longer be looked up by its job.
    """
    from flexmeasures.data.services.automations import (
        ClaimedAutomationRun,
        dispatch_automation_run,
    )
    from flexmeasures.data.services.scheduling import (
        get_data_source_for_job,
        handle_scheduling_exception,
    )
    from flexmeasures.utils.job_utils import work_on_rq

    run, power_sensors = _two_device_schedule_run(
        fresh_db,
        add_battery_assets_fresh_db,
        {"start-offset": "HB", "duration": "PT1H", "sequential": True},
        datetime(2015, 1, 1, 10, 0, tzinfo=timezone.utc),
    )
    queue = app.queues["scheduling"]
    first_job_id = f"automation-run-{run.id}-device-{power_sensors[0].id}"

    _dispatch_dying_after_the_first_device(run)
    work_on_rq(queue, exc_handler=handle_scheduling_exception)
    first_job = Job.fetch(first_job_id, connection=queue.connection)
    assert first_job.is_finished
    meta_before = dict(first_job.meta)
    assert "data_source_info" in meta_before

    returns = dispatch_automation_run(ClaimedAutomationRun(run=run, attempt=None))

    # Two devices and the wrap-up job, of which the first attempt queued one device.
    assert (returns["n_jobs"], returns["n_jobs_already_queued"]) == (3, 1)
    first_job = Job.fetch(first_job_id, connection=queue.connection)
    assert first_job.meta == meta_before
    assert get_data_source_for_job(first_job) is not None
    work_on_rq(queue, exc_handler=handle_scheduling_exception)
    for intent in run.job_intents:
        assert Job.fetch(intent.rq_job_id, connection=queue.connection).is_finished


def test_a_resumed_schedule_run_schedules_the_window_it_started_on(
    fresh_db,
    app,
    add_battery_assets_fresh_db,
    add_market_prices_fresh_db,
    clean_scheduling_redis,
    freeze_server_now,
):
    """A schedule without offsets starts when it is dispatched, so a resumed run keeps the start of its first attempt.

    Otherwise the devices it still owes would be scheduled for a later window than the devices already queued.
    """
    from flexmeasures.data.services.automations import (
        ClaimedAutomationRun,
        dispatch_automation_run,
    )

    first_attempt = datetime(2015, 1, 1, 10, 0, 30, tzinfo=timezone.utc)
    run, power_sensors = _two_device_schedule_run(
        fresh_db,
        add_battery_assets_fresh_db,
        {"duration": "PT1H", "sequential": True},
        first_attempt.replace(second=0),
    )
    connection = app.queues["scheduling"].connection

    freeze_server_now(first_attempt)
    _dispatch_dying_after_the_first_device(run)
    freeze_server_now(first_attempt + timedelta(minutes=7))
    dispatch_automation_run(ClaimedAutomationRun(run=run, attempt=None))

    starts = {
        Job.fetch(
            f"automation-run-{run.id}-device-{sensor.id}", connection=connection
        ).kwargs["start"]
        for sensor in power_sensors
    }
    assert starts == {first_attempt.replace(second=0)}


def test_a_failed_schedule_dispatch_records_the_jobs_it_did_queue(
    fresh_db,
    app,
    add_battery_assets_fresh_db,
    add_market_prices_fresh_db,
    clean_scheduling_redis,
):
    """A dispatch that dies halfway says what it queued, rather than nothing until its next attempt."""
    run, power_sensors = _two_device_schedule_run(
        fresh_db,
        add_battery_assets_fresh_db,
        {"start-offset": "HB", "duration": "PT1H", "sequential": True},
        datetime(2015, 1, 1, 10, 0, tzinfo=timezone.utc),
    )

    _dispatch_dying_after_the_first_device(run)

    fresh_db.session.refresh(run)
    assert run.dispatch_state == "partially_queued"
    assert run.queued_job_count == 1
    assert {intent.logical_job_key: intent.status for intent in run.job_intents} == {
        f"device-{power_sensors[0].id}": "queued",
        f"device-{power_sensors[1].id}": "pending",
        "wrap-up": "pending",
    }


@pytest.mark.parametrize(
    "target, refused",
    [
        ({"sensor": "{id}", "lower": "0 kW"}, True),
        ({"sensor": "{id}", "sources": [1]}, True),
        ("{id}", False),
    ],
)
def test_a_forecast_automation_refuses_a_qualified_sensor_to_forecast(
    setup_fresh_test_forecast_data, fresh_db, target, refused
):
    """Qualifiers on the sensor to forecast are refused when the automation is created, not on every run after.

    An automation runs from the data source its config is recorded on, and a run refuses qualifiers that source does not record,
    so accepting them here would store an automation that can never run.
    """
    from marshmallow import ValidationError

    from flexmeasures.data.services.automations import create_automation

    sensor = setup_fresh_test_forecast_data["solar-sensor"]
    if isinstance(target, dict):
        target = {**target, "sensor": sensor.id}
    else:
        target = sensor.id
    parameters = {
        "sensor": target,
        "max-forecast-horizon": "PT24H",
        "forecast-frequency": "PT24H",
    }

    if not refused:
        automation, _ = create_automation(
            asset=sensor.generic_asset,
            name="Forecasts naming their sensor by ID",
            cronstr="0 6 * * *",
            timezone="Europe/Amsterdam",
            parameters=parameters,
        )
        assert automation.parameters["sensor"] == sensor.id
        return

    with pytest.raises(ValidationError) as refusal:
        create_automation(
            asset=sensor.generic_asset,
            name="Forecasts qualifying their sensor in the parameters",
            cronstr="0 6 * * *",
            timezone="Europe/Amsterdam",
            parameters=parameters,
        )
    assert '"auto"' in str(refusal.value.messages["parameters"]["sensor"])


@pytest.fixture()
def collected_pages(app):
    pages = []
    register_automation_failure_hook(app, pages.append)
    yield pages
    app.automation_failure_hooks.remove(pages.append)


def test_a_critical_sequential_schedule_run_pages_once_with_the_device_error(
    collected_pages,
    fresh_db,
    app,
    add_charging_station_assets_fresh_db,
    add_market_prices_fresh_db,
    clean_scheduling_redis,
):
    """A sequential schedule run with an infeasible device records every job of its chain as failed, and ends.

    The devices after the infeasible one are never scheduled, so their jobs never run to record their own outcome.
    The run should record them as failed all the same, rather than leave them queued for good,
    and keep the infeasible device's error as its own.
    """
    from flexmeasures.data.services.scheduling import handle_scheduling_exception
    from flexmeasures.utils.job_utils import work_on_rq

    # A usage above the station's power capacity cannot be met, with SoC relaxation (and so the soc-usage relaxation of PR #2920) off
    charging_station = add_charging_station_assets_fresh_db["Test charging station"]
    infeasible_sensor = charging_station.sensors[0]
    next_sensor = add_charging_station_assets_fresh_db[
        "Test charging station (bidirectional)"
    ].sensors[0]
    price_sensor_id = add_market_prices_fresh_db["epex_da"].id
    parameters = {
        "start": "2015-01-02T00:00:00+01:00",
        "duration": "PT24H",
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
                "soc-min": 0,
                "soc-max": 40,
                "power-capacity": "1 MW",
                "soc-usage": ["10 MW"],
            },
            {"sensor": next_sensor.id, "soc-min": 0, "soc-max": 40},
        ],
    }
    automation = build_schedule_automation(
        charging_station.parent_asset,
        name="Nightly charging schedules",
        cronstr="0 0 * * *",
        parameters=parameters,
    )
    automation.critical = True
    fresh_db.session.add(automation)
    fresh_db.session.flush()
    run = AutomationRun(
        automation=automation,
        scheduled_at=datetime(2026, 8, 5, 1, 0, tzinfo=timezone.utc),
        revision=automation.revision,
        automation_type=automation.type,
        generator_id=automation.generator_id,
        dispatch_state="claimed",
        execution_state="pending",
        parameters=parameters,
        plan={},
    )
    fresh_db.session.add(run)
    fresh_db.session.commit()
    run_id = run.id
    run_automation(automation, automation_run=run)

    work_on_rq(app.queues["scheduling"], exc_handler=handle_scheduling_exception)

    fresh_db.session.expire_all()
    run = fresh_db.session.get(AutomationRun, run_id)
    intents = {intent.logical_job_key: intent for intent in run.job_intents}
    assert {key: intent.status for key, intent in intents.items()} == {
        f"device-{infeasible_sensor.id}": "failed",
        f"device-{next_sensor.id}": "failed",
        "wrap-up": "failed",
    }
    assert intents[f"device-{infeasible_sensor.id}"].last_error_type == (
        "InfeasibleProblemException"
    )
    # The next device was never scheduled, because of the infeasible one
    never_scheduled = intents[f"device-{next_sensor.id}"]
    assert never_scheduled.last_error_type == "UpstreamSchedulingFailure"
    assert f"sensor {infeasible_sensor.id}" in never_scheduled.last_error_message
    assert never_scheduled.finished_at is not None

    assert run.execution_state == "failed"
    assert run.execution_completed_at is not None
    assert run.last_error_type == "InfeasibleProblemException"

    # The hooks were called once for the run, with the infeasible device's error, not the wrap-up job's report
    assert len(collected_pages) == 1, [p.error_type for p in collected_pages]
    page = collected_pages[0]
    assert page.stage == "execution"
    assert page.error_type == "InfeasibleProblemException"
