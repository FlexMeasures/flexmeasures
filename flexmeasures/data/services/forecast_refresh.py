"""Refresh the forecasts of a schedule's inflexible devices, right before computing the schedule.

A schedule computed from the same forecasts as the one before it is the same schedule.
So a client that retriggers a schedule because the measured load departs from its forecast
only gets a better plan if the forecasts first take the latest measurements into account.
This module queues one forecasting job per inflexible sensor in the schedule's flex-context,
and hands back a dependency for the scheduling job to wait on.

The scheduling job runs whether or not the forecasting jobs succeed,
on whichever forecasts are on record by then, and its result says how each refresh went.
"""

from __future__ import annotations

from copy import copy, deepcopy
from datetime import datetime, timedelta
from typing import Any, Callable, Type

from flask import current_app
from marshmallow import ValidationError
from rq.exceptions import NoSuchJobError
from rq.job import Dependency, Job, JobStatus

from flexmeasures.data.models.forecasting import Forecaster
from flexmeasures.data.models.forecasting.utils import floor_to_resolution
from flexmeasures.data.models.generic_assets import GenericAsset as Asset
from flexmeasures.data.models.planning import Scheduler
from flexmeasures.data.models.planning.devices import INFLEXIBLE_DEVICE_FIELDS
from flexmeasures.data.models.time_series import Sensor
from flexmeasures.data.schemas.scheduling import FlexContextSchema
from flexmeasures.data.schemas.sensors import SensorReference
from flexmeasures.data.services.data_sources import get_data_generator
from flexmeasures.data.services.utils import get_scheduler_instance
from flexmeasures.utils.time_utils import server_now

#: Key under which a scheduling job's result (and meta data) report how its forecast refreshes went.
FORECAST_REFRESH_KEY = "forecast-refresh"

#: Forecaster parameters that set the window and viewpoint of a forecast.
#: A refresh replaces them, so that it covers the schedule from the latest data, in one forecasting job.
WINDOW_PARAMETERS = (
    "start",
    "end",
    "duration",
    "start-offset",
    "end-offset",
    "prior",
    "max-forecast-horizon",
    "forecast-frequency",
)

#: The forecaster used for a sensor without a forecasting automation of its own, as on the forecast trigger endpoint.
DEFAULT_FORECASTER_MODEL = "TrainPredictPipeline"


def find_inflexible_sensors(
    asset_or_sensor: Asset | Sensor,
    scheduler_class: Type[Scheduler],
    start: datetime,
    end: datetime,
    flex_context: dict | None,
) -> list[Sensor]:
    """List the sensors of the inflexible devices in the effective flex-context of a schedule.

    The effective flex-context is the one passed, merged with the one stored on the asset and its ancestors,
    per commodity, as the scheduler itself merges them (see `Scheduler.collect_flex_config`).
    Both top-level inflexible devices and those of each commodity context count, each sensor once.

    :param asset_or_sensor: The asset (or, for the deprecated sensor endpoint, the sensor) to be scheduled.
    :param scheduler_class: The scheduler that is going to compute the schedule.
    :param start:           Start of the schedule.
    :param end:             End of the schedule.
    :param flex_context:    The (serialized) flex-context passed in the trigger message.
    :returns:               The sensors, in the order the flex-context lists them.
    :raises ValidationError: If the effective flex-context is invalid.
    """
    scheduler = get_scheduler_instance(
        scheduler_class=scheduler_class,
        asset_or_sensor=asset_or_sensor,
        scheduler_params=dict(
            start=start,
            end=end,
            flex_context=deepcopy(flex_context or {}),
            # Only the flex-context matters here, so leave the flex-model to what is stored.
            flex_model=[],
        ),
    )
    scheduler.collect_flex_config()
    effective_flex_context = FlexContextSchema().load(scheduler.flex_context)

    sensors: dict[int, Sensor] = {}
    for context in [
        effective_flex_context,
        *effective_flex_context.get("commodity_contexts", []),
    ]:
        for field, _ in INFLEXIBLE_DEVICE_FIELDS:
            for entry in context.get(field) or []:
                sensor = entry.sensor if isinstance(entry, SensorReference) else entry
                sensors.setdefault(sensor.id, sensor)
    return list(sensors.values())


def find_forecasting_automation(sensor: Sensor):
    """Find the active forecasting automation that records forecasts on this sensor, if there is one.

    With several, the oldest one wins, so that the choice is stable.
    """
    from flexmeasures.data.services.automations import get_automations_feeding_sensor

    automations = [
        automation
        for automation in get_automations_feeding_sensor(sensor)
        if automation.type == "forecasting"
        and automation.active
        and automation.generator is not None
    ]
    return min(automations, key=lambda a: a.id) if automations else None


def _ceil(dt: datetime, resolution: timedelta) -> datetime:
    """Ceil a timezone-aware datetime to a multiple of the resolution, counted from the epoch (as `floor_to_resolution` floors)."""
    floored = floor_to_resolution(dt, resolution)
    return floored if floored == dt else floored + resolution


def _prepare_forecaster(
    sensor: Sensor,
    start: datetime,
    end: datetime,
    prior: datetime,
) -> tuple[Forecaster, dict[str, Any], int | None]:
    """Set up the forecaster and its parameters for refreshing the forecasts on one sensor.

    The sensor's own forecasting automation, if it has one, decides the forecaster and its config,
    so that refreshed forecasts are recorded under the same data source as the regular ones,
    and rank as more recent beliefs of that same forecaster.
    Its parameters are kept, too (such as which sensor to train on), except those setting the window and viewpoint.
    Without such an automation, the default forecaster is used, as on the forecast trigger endpoint.

    :returns: The forecaster, its parameters, and the ID of the automation it was taken from (if any).
    """
    resolution = sensor.event_resolution
    window = {
        "start": floor_to_resolution(start, resolution).isoformat(),
        "end": _ceil(end, resolution).isoformat(),
        "prior": prior.isoformat(),
    }
    automation = find_forecasting_automation(sensor)
    if automation is not None:
        forecaster = copy(automation.generator.data_generator)
        if isinstance(forecaster, Forecaster):
            # Wipe any parameter state the copy inherited, as the automation runner does.
            forecaster._parameters = None
            parameters = {
                key: value
                for key, value in (automation.parameters or {}).items()
                if key not in WINDOW_PARAMETERS
            }
            parameters.setdefault("sensor", sensor.id)
            return forecaster, {**parameters, **window}, automation.id
        current_app.logger.warning(
            f"Data source {automation.generator.id} of automation {automation.id} does not store a Forecaster,"
            f" so the forecasts on sensor {sensor.id} are refreshed with the default forecaster instead."
        )
    forecaster = get_data_generator(
        source=None,
        model=DEFAULT_FORECASTER_MODEL,
        config={},
        save_config=True,
        data_generator_type=Forecaster,
    )
    return forecaster, {"sensor": sensor.id, **window}, None


def queue_forecast_refreshes(
    sensors: list[Sensor],
    start: datetime,
    end: datetime,
    prior: datetime | None = None,
    may_forecast: Callable[[Sensor], bool] | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Queue a forecasting job for each sensor, covering the schedule from its start to its end, from the latest data.

    A sensor is left out, with the reason, if it records instantaneous events (it has no resolution to forecast in),
    if the caller may not trigger forecasts on it, or if its forecaster refuses the request.
    Those are not errors, as the schedule can still be computed on the forecasts already on record.

    :param sensors:         The sensors whose forecasts to refresh.
    :param start:           Start of the schedule, which is where each forecast starts (floored to the sensor's resolution).
    :param end:             End of the schedule, which is where each forecast ends (ceiled to the sensor's resolution).
    :param prior:           Only data recorded before this moment is used, and the forecasts are believed at this moment.
                            Defaults to now, which suits a live schedule; a simulation passes the schedule's own prior.
    :param may_forecast:    Whether forecasts may be triggered on a sensor, by default on all of them.
    :returns:               The IDs of the queued forecasting jobs, and one entry per sensor saying what was done.
    """
    if prior is None:
        prior = server_now()
    job_ids: list[str] = []
    entries: list[dict[str, Any]] = []
    for sensor in sensors:
        entry: dict[str, Any] = {"sensor": sensor.id}
        entries.append(entry)
        if sensor.event_resolution == timedelta(0):
            entry["status"] = "skipped"
            entry["message"] = (
                "This sensor records instantaneous events, which cannot be forecast."
            )
            continue
        if may_forecast is not None and not may_forecast(sensor):
            entry["status"] = "skipped"
            entry["message"] = "You may not trigger forecasts on this sensor."
            continue
        try:
            forecaster, parameters, automation_id = _prepare_forecaster(
                sensor, start, end, prior
            )
            forecaster.set_job_trigger("API")
            returns = forecaster.compute(parameters=parameters, as_job=True)
        except (ValidationError, ValueError) as exc:
            message = exc.messages if isinstance(exc, ValidationError) else str(exc)
            current_app.logger.warning(
                f"Could not queue a forecast refresh for sensor {sensor.id}: {message}"
            )
            entry["status"] = "not-queued"
            entry["message"] = f"The forecaster refused to forecast: {message}"
            continue
        if automation_id is not None:
            entry["automation"] = automation_id
        entry["job"] = returns["job_id"]
        entry["status"] = "queued"
        job_ids.append(returns["job_id"])
    return job_ids, entries


def dependency_on_forecast_refreshes(job_ids: list[str]) -> Dependency | None:
    """Make a scheduling job wait for the forecasting jobs, and still run if any of them fails.

    RQ moves a job to the queue it was created for once its dependencies end,
    so a scheduling job can wait for jobs on the forecasting queue.
    """
    if not job_ids:
        return None
    return Dependency(jobs=job_ids, allow_failure=True)


def settle_forecast_refreshes(rq_job: Job) -> list[dict[str, Any]] | None:
    """Say how the forecast refreshes a scheduling job waited for went, and record that on the job.

    The refreshes are recognised as the job's dependencies on the forecasting queue,
    so that a job without any reports nothing, and every job reports on what it really waited for.

    :returns: One entry per forecasting job, or None if the job did not wait for any.
    """
    connection = rq_job.connection
    entries = []
    for dependency_id in rq_job.dependency_ids:
        try:
            dependency = Job.fetch(dependency_id, connection=connection)
        except NoSuchJobError:
            entries.append(
                {
                    "job": dependency_id,
                    "status": "unknown",
                    "message": "This forecasting job is no longer available.",
                }
            )
            continue
        if dependency.origin != "forecasting":
            continue
        entry: dict[str, Any] = {
            "sensor": dependency.meta.get("sensor_id"),
            "job": dependency_id,
        }
        status = dependency.get_status(refresh=True)
        if status == JobStatus.FINISHED:
            entry["status"] = "refreshed"
            data_source_id = (dependency.meta.get("data_source_info") or {}).get("id")
            if data_source_id is not None:
                entry["source"] = data_source_id
        else:
            entry["status"] = "failed"
            exception = dependency.meta.get("exception")
            reason = (
                exception.get("message")
                if isinstance(exception, dict) and exception.get("message")
                else f"The job ended with status {status}."
            )
            entry["message"] = (
                f"{reason.rstrip('.')}. The schedule was computed on the forecasts already on record."
            )
            current_app.logger.warning(
                f"Scheduling job {rq_job.id} computes without refreshed forecasts for sensor {entry['sensor']}: {reason}"
            )
        entries.append(entry)
    if not entries:
        return None
    # Redis keeps dependencies as a set, so order them by sensor for a stable report.
    entries.sort(key=lambda entry: (entry.get("sensor") or 0, entry["job"]))
    rq_job.meta[FORECAST_REFRESH_KEY] = entries
    rq_job.save_meta()
    return entries
