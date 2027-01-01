"""Refresh the forecasts of a schedule's inflexible devices with nowcasts, right before computing a schedule that reacts.

A schedule computed from the same forecasts as the one before it is the same schedule.
So a client that retriggers a schedule because the measured load departs from its forecast
only gets a better plan if the near term of the forecasts first takes the latest measurements into account.
When a device in the flex-model of an asset's schedule has ``react`` set,
the trigger queues a nowcast job (see `PersistenceNowcaster`) on the scheduling queue, which the scheduling job depends on;
the scheduling job then reports on it, and lets the scheduler read the nowcasts, also through sensor references with source filters.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any, Type

from flask import current_app
from rq import get_current_job
from rq.exceptions import NoSuchJobError
from rq.job import Dependency, Job, JobStatus

from flexmeasures.data import db
from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.forecasting.nowcasting import PersistenceNowcaster
from flexmeasures.data.models.generic_assets import GenericAsset as Asset
from flexmeasures.data.models.planning import Scheduler
from flexmeasures.data.models.time_series import Sensor
from flexmeasures.data.schemas.scheduling import MultiSensorFlexModelSchema
from flexmeasures.data.services.generator_results import (
    outputs_of_job_result,
    save_generator_results,
)
from flexmeasures.data.services.utils import failed_job_reason, get_scheduler_instance
from flexmeasures.utils.time_utils import server_now

#: Key under which a scheduling job's result (and meta data), the nowcast job's result, and the trigger's response report on the nowcasts.
FORECAST_REFRESH_KEY = "forecast-refresh"

#: Meta data key marking a job as a nowcast job, listing the sensors it nowcasts.
NOWCAST_SENSORS_KEY = "nowcast_sensor_ids"

#: Meta data key on a scheduling job that read nowcasts: per sensor, the nowcaster's source id and the nowcast's belief time,
#: by which the next device's job in a sequential schedule reads them, too.
NOWCASTS_READ_KEY = "nowcasts_read"

#: The serialized flex-context fields listing inflexible devices.
INFLEXIBLE_DEVICE_KEYS = (
    "inflexible-device-sensors",
    "inflexible-consumption",
    "inflexible-production",
)


def flex_model_reacts(flex_model: list | dict | None) -> bool:
    """Tell whether any device in a (serialized) flex-model reacts, that is, has its ``react`` field set."""
    entries = flex_model if isinstance(flex_model, list) else [flex_model or {}]
    return any(
        isinstance(entry, dict) and entry.get("react") is True for entry in entries
    )


def _inflexible_entries(flex_context: dict | list | None) -> dict[int, dict]:
    """List the inflexible devices of a serialized flex-context, top-level and per commodity, each sensor once.

    :returns: Per sensor id, the first (serialized) reference to it, as a dict.
    """
    if isinstance(flex_context, list):
        contexts = list(flex_context)
    else:
        contexts = [flex_context or {}]
        contexts += (flex_context or {}).get("commodities") or []
    entries: dict[int, dict] = {}
    for context in contexts:
        for key in INFLEXIBLE_DEVICE_KEYS:
            for entry in context.get(key) or []:
                entry = entry if isinstance(entry, dict) else {"sensor": entry}
                if entry.get("sensor") is not None:
                    entries.setdefault(entry["sensor"], deepcopy(entry))
    return entries


def _asset_tree(asset: Asset) -> set[int]:
    """The ids of an asset, its ancestors and its descendants."""
    tree = {asset.id} | {offspring.id for offspring in asset.offspring}
    parent = asset.parent_asset
    while parent is not None:
        tree.add(parent.id)
        parent = parent.parent_asset
    return tree


def out_of_scope_reason(
    sensor: Sensor | None, asset: Asset, tree: set[int]
) -> str | None:
    """Say why a sensor may not be nowcast for a schedule of the asset, if it may not.

    A sensor is in scope if its asset lies in the scheduled asset's tree (the asset itself, its ancestors and its descendants),
    and belongs to the same organisation as the scheduled asset.
    Triggering schedules on an asset and recording data on its organisation's sensors are granted to the same principals
    (the organisation's members and its consultants), so no further permission check is needed.
    The organisation is checked as well, as a descendant may belong to another organisation, and public assets belong to none.
    """
    if sensor is None:
        return "This sensor does not exist."
    if sensor.generic_asset_id not in tree:
        return "This sensor's asset lies outside the tree of the scheduled asset (the asset, its ancestors and its descendants)."
    if asset.account_id is None or sensor.generic_asset.account_id != asset.account_id:
        return "This sensor's asset does not belong to the organisation of the scheduled asset."
    return None


def plan_nowcasts(
    asset: Asset,
    scheduler_class: Type[Scheduler],
    scheduler_kwargs: dict,
) -> tuple[list[dict], list[dict[str, Any]] | None]:
    """Decide, when a schedule is triggered, which inflexible devices to nowcast first.

    A schedule gets nowcasts only if a device in its effective flex-model (passed, and stored on the asset tree) reacts.
    Of the inflexible devices in its effective flex-context, only those in scope are nowcast (see `out_of_scope_reason`).

    :param asset:               The asset to be scheduled.
    :param scheduler_class:     The scheduler that is going to compute the schedule.
    :param scheduler_kwargs:    The start, end, flex-context (serialized) and flex-model (partially deserialized) of the trigger.
    :returns:                   The (serialized) references to the sensors to nowcast, as the scheduler reads them, and what is planned per sensor;
                                or no references and None, if no device reacts.
    """
    flex_model = scheduler_kwargs.get("flex_model") or []
    if isinstance(flex_model, list):
        flex_model = MultiSensorFlexModelSchema(many=True).dump(flex_model)
    scheduler = get_scheduler_instance(
        scheduler_class=scheduler_class,
        asset_or_sensor=asset,
        scheduler_params=dict(
            start=scheduler_kwargs["start"],
            end=scheduler_kwargs["end"],
            flex_context=deepcopy(scheduler_kwargs.get("flex_context") or {}),
            flex_model=deepcopy(flex_model),
        ),
    )
    scheduler.collect_flex_config()
    if not flex_model_reacts(scheduler.flex_model):
        return [], None
    tree = _asset_tree(asset)
    references, report = [], []
    for sensor_id, reference in _inflexible_entries(scheduler.flex_context).items():
        reason = out_of_scope_reason(db.session.get(Sensor, sensor_id), asset, tree)
        if reason is not None:
            report.append({"sensor": sensor_id, "status": "skipped", "message": reason})
            continue
        report.append({"sensor": sensor_id, "status": "pending"})
        references.append(reference)
    return references, report


def queue_nowcast_job(
    asset: Asset,
    references: list[dict],
    start: datetime,
    prior: datetime | None = None,
) -> Job:
    """Queue a job that nowcasts the given sensors, on the scheduling queue, so that it waits for no forecasting job, and needs no forecasting worker.

    The nowcaster's data source belongs to the organisation of the scheduled asset, which every nowcast sensor belongs to as well.
    It is committed before the job is queued, as the worker runs in another process.

    :param asset:       The scheduled asset.
    :param references:  The sensors to nowcast, as (serialized) references through which the scheduler reads them.
    :param start:       Start of the schedule.
    :param prior:       The belief time of the schedule (by default, the moment the nowcast job runs).
    :returns:           The queued job.
    """
    nowcaster = PersistenceNowcaster()
    nowcaster.set_source_account(asset.owner)
    data_source = db.session.merge(nowcaster.data_source)
    db.session.commit()
    parameters = {"sensors": references, "start": start.isoformat()}
    if prior is not None:
        parameters["prior"] = prior.isoformat()
    queue = current_app.queues["scheduling"]
    job = Job.create(
        run_nowcast_job,
        kwargs={"data_source_id": data_source.id, "parameters": parameters},
        connection=queue.connection,
        ttl=int(
            current_app.config.get(
                "FLEXMEASURES_JOB_TTL", timedelta(-1)
            ).total_seconds()
        ),
        result_ttl=int(
            current_app.config.get(
                "FLEXMEASURES_PLANNING_TTL", timedelta(-1)
            ).total_seconds()
        ),
        meta={
            NOWCAST_SENSORS_KEY: [reference["sensor"] for reference in references],
            "data_source_info": {"id": data_source.id},
            "trigger": {"origin": "API"},
        },
    )
    queue.enqueue_job(job)
    return job


def dependency_on_nowcast_job(job: Job) -> Dependency:
    """Have a scheduling job wait for the nowcast job, run also if it fails, and be queued at the front once it ends."""
    return Dependency(jobs=[job], allow_failure=True, enqueue_at_front=True)


def run_nowcast_job(data_source_id: int, parameters: dict) -> dict:
    """Compute and record nowcasts in a scheduling worker.

    :returns: Per sensor, under ``forecast-refresh``, whether a nowcast was recorded, or why not, under ``outputs``, what was saved,
              and, under ``belief-time``, the moment of the nowcast.
    """
    # Fix the moment of the nowcast here, so that the scheduling job can tell the nowcasts just made from earlier ones.
    parameters = {
        **parameters,
        "prior": parameters.get("prior") or server_now().isoformat(),
    }
    source = db.session.get(DataSource, data_source_id)
    if source is None:
        raise ValueError(f"Data source {data_source_id} no longer exists.")
    nowcaster = PersistenceNowcaster(
        config=(source.attributes or {}).get("data_generator", {}).get("config")
    )
    nowcaster._data_source = source
    results = nowcaster.compute(parameters=parameters)
    saved = save_generator_results(results)
    db.session.commit()
    return {
        FORECAST_REFRESH_KEY: nowcaster.report,
        "outputs": outputs_of_job_result(saved),
        "belief-time": parameters["prior"],
    }


def _nowcasts_read_by(job: Job) -> dict[int, tuple[DataSource, datetime]]:
    """The nowcasts a scheduling job read, as recorded on it: per sensor, the nowcaster's data source and the nowcast's belief time."""
    nowcasts = {}
    for sensor_id, (source_id, belief_time) in job.meta.get(
        NOWCASTS_READ_KEY, {}
    ).items():
        source = db.session.get(DataSource, source_id)
        if source is not None:
            nowcasts[int(sensor_id)] = (source, datetime.fromisoformat(belief_time))
    return nowcasts


def _nowcasts_recorded_by(result: dict) -> dict[int, tuple[DataSource, datetime]]:
    """The nowcasts a nowcast job recorded, from its result: per sensor, the nowcaster's data source and the nowcast's belief time."""
    belief_time = datetime.fromisoformat(result["belief-time"])
    nowcasts = {}
    for entry in result[FORECAST_REFRESH_KEY]:
        if entry.get("source") is not None:
            source = db.session.get(DataSource, entry["source"])
            if source is not None:
                nowcasts[entry["sensor"]] = (source, belief_time)
    return nowcasts


def settle_nowcasts(
    rq_job: Job | None = None,
) -> tuple[list[dict[str, Any]] | None, dict[int, tuple[DataSource, datetime]]]:
    """Say how the nowcast job a scheduling job depends on went, and record that on the scheduling job.

    The nowcast job is recognised among the job's dependencies by its meta data,
    so that a job without one reports nothing.
    A nowcast job that failed is reported for each of its sensors, and the schedule is computed on the forecasts on record.
    In a sequential schedule, only the first device's job depends on the nowcast job;
    each next device's job reads the nowcasts its predecessor read (as recorded on that job), and reports nothing.

    :param rq_job:  The scheduling job (by default, the current job).
    :returns:       One entry per sensor (or None, without a nowcast job),
                    and per sensor with a nowcast recorded, the nowcaster's data source and the belief time of the nowcast.
    """
    if rq_job is None:
        rq_job = get_current_job()
    if not isinstance(rq_job, Job):
        return None, {}
    entries: list[dict[str, Any]] | None = None
    sources: dict[int, tuple[DataSource, datetime]] = {}
    for dependency_id in rq_job.dependency_ids:
        try:
            dependency = Job.fetch(dependency_id, connection=rq_job.connection)
        except NoSuchJobError:
            continue
        sensor_ids = dependency.meta.get(NOWCAST_SENSORS_KEY)
        if sensor_ids is None:
            # The previous device's job in a sequential schedule: read the nowcasts it read.
            sources.update(_nowcasts_read_by(dependency))
            continue
        entries = entries or []
        if dependency.get_status(refresh=True) == JobStatus.FINISHED:
            result = dependency.return_value()
            entries.extend(result[FORECAST_REFRESH_KEY])
            sources.update(_nowcasts_recorded_by(result))
            continue
        reason = failed_job_reason(dependency) or (
            f"The nowcast job ended with status {dependency.get_status()}."
        )
        current_app.logger.warning(
            f"Scheduling job {rq_job.id} computes without nowcasts, as nowcast job {dependency.id} failed: {reason}"
        )
        entries.extend(
            {
                "sensor": sensor_id,
                "status": "failed",
                "message": f"{reason.rstrip('.')}. The schedule was computed on the forecasts on record.",
            }
            for sensor_id in sensor_ids
        )
    if entries is not None:
        rq_job.meta[FORECAST_REFRESH_KEY] = entries
    if sources:
        rq_job.meta[NOWCASTS_READ_KEY] = {
            str(sensor_id): [source.id, belief_time.isoformat()]
            for sensor_id, (source, belief_time) in sources.items()
        }
    if entries is not None or sources:
        rq_job.save_meta()
    return entries, sources


def let_scheduler_read_nowcasts(
    scheduler: Scheduler, nowcast_sources: dict[int, tuple[DataSource, datetime]]
) -> bool:
    """Have the scheduler read the nowcasts on its inflexible devices, whatever source filters their references use.

    A nowcast refines the very forecast that the reference selects, so it takes precedence over it for the events it covers.
    Without source filters, it would anyway, being the most recent belief;
    with them, it might not pass the filters (for instance, a ``sources`` filter listing only the sources of posted forecasts).
    Each inflexible device with a nowcast therefore reads through a copy of its reference that names the nowcaster's source as overriding,
    for the beliefs formed at the nowcast's belief time or later: an earlier nowcast still on record does not override.

    :returns: Whether the scheduler lists its inflexible devices in a way this can work with (a device inventory, see `StorageScheduler`).
    """
    from flexmeasures.data.schemas.sensors import SensorReference

    if not scheduler.config_deserialized:
        scheduler.deserialize_config()
    inventory = getattr(scheduler, "device_inventory", None)
    if inventory is None:
        return False
    for device in inventory.inflexible_devices:
        if device.sensor_id not in nowcast_sources:
            continue
        source, belief_time = nowcast_sources[device.sensor_id]
        reference = device.sensor_reference or SensorReference(
            sensor=device.power_sensor
        )
        device.sensor_reference = replace(
            reference,
            overriding_sources=[source],
            overriding_beliefs_after=belief_time,
        )
    return True
