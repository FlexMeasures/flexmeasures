"""
Logic around scheduling (jobs)
"""

from __future__ import annotations

from datetime import datetime, timedelta
import math
import os
import sys
import importlib.util
from importlib.abc import Loader
from typing import Callable, Type
import inspect
from copy import deepcopy
from traceback import StackSummary, print_tb
from types import TracebackType


import click
from flask import current_app
from marshmallow import ValidationError
from rq import get_current_job, Callback
from rq.exceptions import InvalidJobOperation, NoSuchJobError
from rq.job import Job, JobStatus
import timely_beliefs as tb
import pandas as pd
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from flexmeasures.data import db
from flexmeasures.data.models.planning import Scheduler, SchedulerOutputType
from flexmeasures.data.models.planning.storage import (
    StorageScheduler,
    SCHEDULING_RESULT_KEY,
)
from flexmeasures.data.models.planning.devices import INFLEXIBLE_DEVICE_KEYS
from flexmeasures.data.models.planning.exceptions import (
    InfeasibleProblemException,
    UpstreamSchedulingFailure,
)
from flexmeasures.data.models.planning.process import ProcessScheduler
from flexmeasures.data.services.scheduling_result import SchedulingJobResult
from flexmeasures.data.services.forecast_refresh import (
    FORECAST_REFRESH_KEY,
    let_scheduler_read_nowcasts,
    settle_nowcasts,
)
from flexmeasures.data.services.automations import (
    record_automation_job_failed_without_running,
    record_outcome_on_automation_run,
)
from flexmeasures.data.models.time_series import Sensor
from flexmeasures.data.models.generic_assets import GenericAsset as Asset
from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.schemas.scheduling import MultiSensorFlexModelSchema
from flexmeasures.data.services.generator_results import (
    check_generator_results,
    describe_generator,
    outputs_of_job_result,
    save_generator_results,
)
from flexmeasures.utils.time_utils import (
    duration_isoformat,
    server_now,
    to_scheduling_resolution,
)
from flexmeasures.data.services.utils import (
    failed_job_reason,
    job_cache,
    get_asset_or_sensor_ref,
    get_asset_or_sensor_from_ref,
    get_scheduler_instance,
    store_job_exception,
)


def _member_references(members: list, shares: list[float]) -> list[dict]:
    """Reference the members of a group by their power sensors, each with the share of its power that counts towards the group.

    A member that counts in full comes without a share, so a client that knows no shares reads it as before.
    A member without a power sensor is left out.
    """
    return [
        {"sensor": sensor.id, **({"share": float(share)} if share != 1 else {})}
        for sensor, share in zip(members, shares)
        if sensor is not None
    ]


def _group_reference(label: str) -> dict:
    """A group's label, such as ``"asset:8"``, as the flex-model's ``group`` field references it: ``{"asset": 8}``."""
    kind, _, group_id = label.partition(":")
    return {kind: int(group_id)} if group_id.isdigit() else {kind: group_id}


def load_custom_scheduler(scheduler_specs: dict | str) -> type:
    """
    Read in custom scheduling spec.
    Attempt to load the Scheduler class to use.

    The scheduler class should be derived from flexmeasures.data.models.planning.Scheduler.
    The scheduler class should have a class method named "compute".

    Example specs:

        {
            "module": "/path/to/module.py",  # or sthg importable, e.g. "package.module"
            "class": "NameOfSchedulerClass",
        }

    or if the scheduler is already subclassing flexmeasures.Scheduler, simply:

        "NameOfSchedulerClass"

    """
    if isinstance(scheduler_specs, dict):
        assert "module" in scheduler_specs, "scheduler specs have no 'module'."
        assert "class" in scheduler_specs, "scheduler specs have no 'class'"
    elif isinstance(scheduler_specs, str):
        scheduler_class = current_app.data_generators["scheduler"].get(scheduler_specs)
        if scheduler_class is None:
            raise ValueError(
                f"Scheduler {scheduler_specs} does not seem to be registered."
            )
        scheduler_specs = {
            "class": scheduler_class.__name__,
            "module": scheduler_class.__module__,
        }
    else:
        raise TypeError(
            f"Scheduler specs is {type(scheduler_specs)}, should be a dict or str"
        )

    scheduler_name = scheduler_specs["class"]

    # import module
    module_descr = scheduler_specs["module"]
    if os.path.exists(module_descr):
        spec = importlib.util.spec_from_file_location(scheduler_name, module_descr)
        assert spec, f"Could not load specs for scheduling module at {module_descr}."
        module = importlib.util.module_from_spec(spec)
        sys.modules[scheduler_name] = module
        assert isinstance(spec.loader, Loader)
        spec.loader.exec_module(module)
    else:  # assume importable module
        try:
            module = importlib.import_module(module_descr)
        except TypeError as te:
            current_app.logger.error(f"Cannot load {module_descr}: {te}.")
            raise
        except ModuleNotFoundError:
            current_app.logger.error(
                f"Attempted to import module {module_descr} (as it is not a valid file path), but it is not installed."
            )
            raise
        assert module, f"Module {module_descr} could not be loaded."

    # get scheduling function
    assert hasattr(
        module, scheduler_specs["class"]
    ), f"Module at {module_descr} has no class {scheduler_specs['class']}"

    scheduler_class = getattr(module, scheduler_specs["class"])
    schedule_function_name = "compute"
    if not hasattr(scheduler_class, schedule_function_name):
        raise NotImplementedError(
            f"No function {schedule_function_name} in {scheduler_class}. Cannot load custom scheduler."
        )
    return scheduler_class


def success_callback(job, connection, result, *args, **kwargs):
    queue = current_app.queues["scheduling"]
    orginal_job = Job.fetch(job.meta["original_job_id"], connection=connection)

    # requeue deferred jobs
    for dependent_job_ids in orginal_job.dependent_ids:
        queue.deferred_job_registry.requeue(dependent_job_ids)


# Meta flag marking a job that should still run when a job it depends on failed,
# so it can report on that failure.
# We deliberately do not use RQ's Dependency(allow_failure=True) for this.
# RQ enqueues such a job the moment its dependency fails,
# which would let a wrap-up job run while the failed subjob's fallback job is still pending,
# and report the chain as failed just before the fallback schedules the device after all.
RUNS_ON_CHAIN_FAILURE = "runs_on_chain_failure"


def _describe_scheduled_device(asset_or_sensor_ref: dict | None) -> str:
    """Describe the device that a scheduling job was scheduling, for use in a failure message.

    Naming the device costs a database look-up, which is not something we can count on while handling a failure:
    a job that failed on a database error leaves the session needing a rollback, and every query on it raises.
    We therefore fall back to naming the device by its bare reference, so that a failure is still reported.

    :param asset_or_sensor_ref: Serialized reference to an Asset or Sensor, as stored in a job's meta data.
    """
    if not asset_or_sensor_ref:
        return "an unknown device"
    kind = asset_or_sensor_ref["class"].lower()
    try:
        asset_or_sensor = get_asset_or_sensor_from_ref(asset_or_sensor_ref)
    except SQLAlchemyError as e:
        current_app.logger.warning(
            f"Could not look up {kind} {asset_or_sensor_ref['id']} to name it in a scheduling failure message: {e}"
        )
        return f"{kind} {asset_or_sensor_ref['id']}"
    if asset_or_sensor is None:
        return f"{kind} {asset_or_sensor_ref['id']}"
    if isinstance(asset_or_sensor, Sensor):
        return f"{kind} {asset_or_sensor.id} ({asset_or_sensor.generic_asset.name} - {asset_or_sensor.name})"
    return f"{kind} {asset_or_sensor.id} ({asset_or_sensor.name})"


def trigger_optional_fallback(job, connection, type, value, traceback):
    """Handle a failed scheduling job.

    A fallback schedule job is created when the error is of type InfeasibleProblemException,
    and the scheduler that failed defines a fallback scheduler.

    Schedulers are not required to define a fallback, though. Without one, the failure is cascaded to the jobs that depend on the failed job,
    so that a client polling one of them reaches a terminal state with a reason, rather than waiting on a job that stays deferred forever.
    One such job is the wrap-up job of a sequential schedule, whose id is what the trigger endpoint returns.
    """

    store_job_exception(job, type, value)

    if type is InfeasibleProblemException and _trigger_fallback_job(job):
        return

    # A failing fallback job leaves the dependents of the original job deferred, so cascade from that job instead.
    job_with_dependents = job
    original_job_id = job.meta.get("original_job_id")
    if original_job_id is not None:
        try:
            job_with_dependents = Job.fetch(original_job_id, connection=connection)
        except NoSuchJobError:
            current_app.logger.error(
                f"Original job with ID={original_job_id} (fallback Job ID={job.id}) not found, so its dependents cannot be failed."
            )
            return

    if not job_with_dependents.dependent_ids:
        return
    device = _describe_scheduled_device(job.meta.get("asset_or_sensor"))
    _cascade_failure_to_dependents(
        job_with_dependents,
        connection,
        reason=f"Scheduling {device} failed with {type.__name__}: {value}, so this schedule could not be computed either.",
    )


def _trigger_fallback_job(job) -> bool:
    """Create and enqueue a fallback schedule job for a failed scheduling job, if its scheduler defines a fallback.

    :param job: The failed scheduling job.
    :returns:   True if a fallback job was created, and False if the scheduler has no fallback.
    """
    asset_or_sensor = get_asset_or_sensor_from_ref(job.meta.get("asset_or_sensor"))

    scheduler_kwargs = job.meta["scheduler_kwargs"]

    # Deserialize start, end, resolution and belief_time
    # Workaround for https://github.com/Parallels/rq-dashboard/issues/510
    timezone = "UTC"
    if hasattr(asset_or_sensor, "timezone"):
        timezone = asset_or_sensor.timezone
    scheduler_kwargs["start"] = pd.Timestamp(scheduler_kwargs["start"]).tz_convert(
        timezone
    )
    scheduler_kwargs["end"] = pd.Timestamp(scheduler_kwargs["end"]).tz_convert(timezone)
    if isinstance(scheduler_kwargs.get("belief_time"), str):
        scheduler_kwargs["belief_time"] = pd.Timestamp(
            scheduler_kwargs["belief_time"]
        ).tz_convert(timezone)
    if isinstance(scheduler_kwargs.get("resolution"), str):
        scheduler_kwargs["resolution"] = pd.Timedelta(scheduler_kwargs["resolution"])

    if ("scheduler_specs" in job.kwargs) and (
        job.kwargs["scheduler_specs"] is not None
    ):
        scheduler_class: Type[Scheduler] = load_custom_scheduler(
            job.kwargs["scheduler_specs"]
        )
    else:
        scheduler_class: Type[Scheduler] = find_scheduler_class(asset_or_sensor)

    # Only schedule a fallback schedule job if the original job has a fallback mechanism
    if scheduler_class.fallback_scheduler_class is None:
        return False

    scheduler_class = scheduler_class.fallback_scheduler_class
    scheduler_specs = {
        "class": scheduler_class.__name__,
        "module": inspect.getmodule(scheduler_class).__name__,
    }

    fallback_job = create_scheduling_job(
        asset_or_sensor,
        force_new_job_creation=True,
        enqueue=False,
        scheduler_specs=scheduler_specs,
        success_callback=Callback(success_callback),
        trigger=job.meta.get("trigger"),
        **scheduler_kwargs,
    )

    # keep track of the id of the original (non-fallback) job
    fallback_job.meta["original_job_id"] = job.meta.get("original_job_id", job.id)
    fallback_job.save_meta()

    job.meta["fallback_job_id"] = fallback_job.id
    job.save_meta()
    current_app.queues["scheduling"].enqueue_job(fallback_job)
    asset_or_sensor_ref = get_asset_or_sensor_ref(asset_or_sensor)
    current_app.job_map.add(
        asset_or_sensor_ref["id"],
        fallback_job.id,
        queue="scheduling",
        asset_or_sensor_type=asset_or_sensor_ref["class"].lower(),
    )
    return True


def _cascade_failure_to_dependents(job: Job, connection, reason: str) -> None:
    """Put the jobs that depend on a failed scheduling job into a terminal state, too.

    RQ only enqueues the dependents of a job that succeeded, so a failed job without a fallback would otherwise leave its dependents deferred forever,
    which leaves a client polling such a job (in particular the wrap-up job of a sequential schedule) without a terminal state or a reason.

    Jobs marked with RUNS_ON_CHAIN_FAILURE are queued rather than failed, so they can run and report on the failure.

    :param job:         The failed job whose dependents should be dealt with.
    :param connection:  Redis connection.
    :param reason:      Why the schedule could not be computed, naming the device that failed to be scheduled.
    """
    queue = current_app.queues["scheduling"]
    dependent_ids = list(job.dependent_ids)
    if not dependent_ids:
        return
    jobs_that_report_on_the_failure = []
    for dependent in Job.fetch_many(dependent_ids, connection=connection):
        if dependent is None:
            continue
        if dependent.get_status(refresh=True) != JobStatus.DEFERRED:
            continue
        if dependent.allow_dependency_failures:
            continue  # RQ enqueues a job that tolerates a failing dependency by itself
        if dependent.meta.get(RUNS_ON_CHAIN_FAILURE):
            jobs_that_report_on_the_failure.append(dependent)
            continue
        _fail_deferred_job(dependent, reason)
        _cascade_failure_to_dependents(dependent, connection, reason)

    # Only once the rest of the chain has reached a terminal state, let the reporting jobs run,
    # so that they see every subjob they report on in its final state.
    for dependent in jobs_that_report_on_the_failure:
        queue.deferred_job_registry.requeue(dependent.id)


def _fail_deferred_job(job: Job, reason: str) -> None:
    """Move a deferred job that will never run to a terminal failed state, recording why.

    :param job:     The deferred job.
    :param reason:  Why the schedule could not be computed, naming the device that failed to be scheduled.
    """
    queue = current_app.queues["scheduling"]
    store_job_exception(
        job, UpstreamSchedulingFailure, UpstreamSchedulingFailure(reason)
    )
    job.set_status(JobStatus.FAILED)
    queue.deferred_job_registry.remove(job)
    queue.failed_job_registry.add(job, ttl=job.failure_ttl, exc_string=reason)
    record_automation_job_failed_without_running(
        job, UpstreamSchedulingFailure.__name__, reason
    )


def _refuse_to_schedule_per_month(
    asset_or_sensor: Asset | Sensor, flex_model: dict | list[dict] | None
):
    """Refuse to save a schedule on a sensor that records per calendar month or year.

    A schedule usually covers a few days, whose average would be recorded as that of the whole month.
    """
    device_models = flex_model if isinstance(flex_model, list) else [flex_model or {}]
    for sensor in [asset_or_sensor, *(model.get("sensor") for model in device_models)]:
        if (
            isinstance(sensor, Sensor)
            and isinstance(sensor.event_resolution, tb.NominalDuration)
            and sensor.event_resolution.months
        ):
            raise ValueError(
                f"Scheduling is not supported for sensors that record values per calendar month or year, such as sensor {sensor.id} with a resolution of {sensor.event_resolution}."
            )


@job_cache("scheduling")
def create_scheduling_job(
    asset_or_sensor: Asset | Sensor | None = None,
    job_id: str | None = None,
    enqueue: bool = True,
    requeue: bool = False,
    force_new_job_creation: bool = False,
    scheduler_specs: dict | None = None,
    depends_on: Job | list[Job] | None = None,
    success_callback: Callable | None = None,
    trigger: dict | None = None,
    data_source_config: dict | None = None,
    **scheduler_kwargs,
) -> Job:
    """
    Create a new Job, which is queued for later execution.

    To support quick retrieval of the scheduling job, the job id is the unique entity address of the UDI event.
    That means one event leads to one job (i.e. actions are event driven).

    As a rule of thumb, keep arguments to the job simple, and deserializable.

    The life cycle of a scheduling job:
    1. A scheduling job is born here (in create_scheduling_job).
    2. It is run in make_schedule which writes results to the db.
    3. If an error occurs (and the worker is configured accordingly), handle_scheduling_exception comes in.

    Arguments:
    :param asset_or_sensor:         Asset or sensor for which the schedule is computed.
    :param job_id:                  Optionally, set a job id explicitly.
                                    A job that already exists under this id is returned as it is, rather than created again.
    :param enqueue:                 If True, enqueues the job in case it is new.
    :param requeue:                 If True, requeues the job in case it is not new and had previously failed
                                    (this argument is used by the @job_cache decorator).
    :param force_new_job_creation:  If True, this attribute forces a new job to be created (skipping cache).
    :param success_callback:        Callback function that runs on success
                                    (this argument is used by the @job_cache decorator).
    :param trigger:                 Optionally, info about how the job got created (e.g. via the CLI,
                                    the API or an automation), stored as job meta data.
    :returns:                       The job.

    """
    connection = current_app.queues["scheduling"].connection
    if job_id is not None and Job.exists(job_id, connection=connection):
        # An earlier attempt at the same work already created this job, so leave it as it is:
        # creating it again would overwrite the meta its worker recorded, such as the data source of its schedule.
        return Job.fetch(job_id, connection=connection)

    # We first create a scheduler and check if deserializing works, so the flex config is checked
    # and errors are raised before the job is enqueued (so users get a meaningful response right away).
    # Note: We should put only serializable scheduler_kwargs into the job!

    if scheduler_specs:
        scheduler_class: Type[Scheduler] = load_custom_scheduler(scheduler_specs)
    else:
        scheduler_class: Type[Scheduler] = find_scheduler_class(asset_or_sensor)

    scheduler = get_scheduler_instance(
        scheduler_class=scheduler_class,
        asset_or_sensor=asset_or_sensor,
        scheduler_params=scheduler_kwargs,
    )
    scheduler.collect_flex_config()
    scheduler_kwargs["flex_context"] = scheduler.flex_context
    scheduler_kwargs["flex_model"] = scheduler.flex_model
    scheduler.deserialize_config()
    _refuse_to_schedule_per_month(asset_or_sensor, scheduler.flex_model)

    # Set consumption_is_positive on output sensors now (at trigger time) so that any
    # attribute conflict raises an error immediately, before the job is enqueued.
    _set_flex_model_output_sensors_consumption_is_positive(scheduler.flex_model)
    _set_flex_context_output_sensors_consumption_is_positive(scheduler.flex_context)

    asset_or_sensor = get_asset_or_sensor_ref(asset_or_sensor)
    job = Job.create(
        make_schedule,
        kwargs=dict(
            asset_or_sensor=asset_or_sensor,
            scheduler_specs=scheduler_specs,
            data_source_config=data_source_config,
            **scheduler_kwargs,
        ),
        id=job_id,
        connection=current_app.queues["scheduling"].connection,
        ttl=int(
            current_app.config.get(
                "FLEXMEASURES_JOB_TTL", timedelta(-1)
            ).total_seconds()
        ),
        result_ttl=int(
            current_app.config.get(
                "FLEXMEASURES_PLANNING_TTL", timedelta(-1)
            ).total_seconds()
        ),  # NB job.cleanup docs says a negative number of seconds means persisting forever
        on_failure=Callback(trigger_optional_fallback),
        on_success=success_callback,
        depends_on=depends_on,
    )

    job.meta["asset_or_sensor"] = asset_or_sensor
    if trigger:
        job.meta["trigger"] = trigger
    job.meta["scheduler_kwargs"] = scheduler_kwargs

    # Serialize start, end, resolution and belief_time
    # Workaround for https://github.com/Parallels/rq-dashboard/issues/510
    job.meta["scheduler_kwargs"]["start"] = job.meta["scheduler_kwargs"][
        "start"
    ].isoformat()
    job.meta["scheduler_kwargs"]["end"] = job.meta["scheduler_kwargs"][
        "end"
    ].isoformat()
    if job.meta["scheduler_kwargs"].get("belief_time") is not None:
        job.meta["scheduler_kwargs"]["belief_time"] = job.meta["scheduler_kwargs"][
            "belief_time"
        ].isoformat()

    if job.meta["scheduler_kwargs"].get("resolution") is not None:
        job.meta["scheduler_kwargs"]["resolution"] = duration_isoformat(
            to_scheduling_resolution(job.meta["scheduler_kwargs"]["resolution"])
        )

    job.save_meta()

    # in case the function enqueues it
    try:
        job_status = job.get_status(refresh=True)
    except InvalidJobOperation:
        job_status = None

    # with job_status=None, we ensure that only fresh new jobs are enqueued (otherwise, they should be requeued instead)
    if enqueue and not job_status:
        current_app.queues["scheduling"].enqueue_job(job)
        current_app.job_map.add(
            asset_or_sensor["id"],
            job.id,
            queue="scheduling",
            asset_or_sensor_type=asset_or_sensor["class"].lower(),
        )

    return job


@record_outcome_on_automation_run
def cb_done_sequential_scheduling_job(jobs_ids: list[str]):
    """Wrap up a chain of sequential scheduling (sub)jobs.

    This job also runs when one of the subjobs failed without being rescued by a fallback (see RUNS_ON_CHAIN_FAILURE),
    in which case it fails, too, naming the devices that could not be scheduled.
    Its id is what the trigger endpoint hands to the client, so this is what gives that client a terminal state and a reason.

    TODO: maybe check if any of the subjobs used a fallback scheduler or accrued a relaxation penalty.

    :param jobs_ids:                    Ids of the scheduling subjobs in the chain.
    :raises UpstreamSchedulingFailure:  When any of the subjobs did not produce a schedule.
    """
    connection = current_app.queues["scheduling"].connection
    failed_devices, skipped_devices, succeeded_job_ids = [], [], []
    for job_id in jobs_ids:
        if _scheduling_job_succeeded(job_id, connection):
            succeeded_job_ids.append(job_id)
            continue
        try:
            job = Job.fetch(job_id, connection=connection)
        except NoSuchJobError:
            failed_devices.append(
                f"an unknown device (scheduling job {job_id} is no longer available)"
            )
            continue
        device = _describe_scheduled_device(job.meta.get("asset_or_sensor"))
        if _failed_upstream(job):
            # This device was never scheduled, because a device earlier in the chain failed.
            skipped_devices.append(device)
        else:
            reason = failed_job_reason(job) or f"job status is {job.get_status()}"
            failed_devices.append(f"{device}: {reason}")

    if not failed_devices and not skipped_devices:
        current_app.logger.info(
            "Sequential scheduling job finished its chain of subjobs."
        )
        # The first subjob is the one that refreshed any forecasts, so pass on what it said about them.
        forecast_refresh = [
            entry
            for job_id in succeeded_job_ids
            for entry in Job.fetch(job_id, connection=connection).meta.get(
                FORECAST_REFRESH_KEY, []
            )
        ]
        return {FORECAST_REFRESH_KEY: forecast_refresh} if forecast_refresh else None

    complaints = []
    if failed_devices:
        complaints.append(
            f"Sequential scheduling failed for {'; '.join(failed_devices)}."
        )
    if skipped_devices:
        complaints.append(
            f"As a result, no schedule was computed for {', '.join(skipped_devices)}."
        )
    # Tell the client which schedules it can use all the same
    scheduled_devices = [
        _describe_scheduled_device(
            Job.fetch(job_id, connection=connection).meta.get("asset_or_sensor")
        )
        for job_id in succeeded_job_ids
    ]
    if scheduled_devices:
        complaints.append(
            f"Schedules were computed for {', '.join(scheduled_devices)}."
        )
    raise UpstreamSchedulingFailure(" ".join(complaints))


def _failed_upstream(job: Job) -> bool:
    """Tell whether a scheduling job was failed without running, because a job earlier in its chain failed (see `_fail_deferred_job`).

    The failure is recognised by the type in its summary (see `store_job_exception`), as a job's meta holds no exception objects.
    """
    exception = job.meta.get("exception")
    return (
        isinstance(exception, dict)
        and exception.get("type") == UpstreamSchedulingFailure.__name__
    )


def is_sequential_wrap_up_job(job: Job) -> bool:
    """Tell whether a job wraps up a sequential schedule's chain of device jobs (see create_sequential_scheduling_job)."""
    return job.func_name.endswith(cb_done_sequential_scheduling_job.__name__)


def find_sequential_subjob(wrap_up_job: Job, sensor: Sensor) -> Job | None:
    """Find the job in a sequential schedule's chain that computed the schedule for the given sensor.

    That is the job of the device with this sensor, or else of the device whose flex-model refers to it (for instance, as its state-of-charge sensor).
    Otherwise, it is the chain's first job that is still available:
    all device jobs of one request record their schedules under one data source and share the schedule's start (see create_sequential_scheduling_job).
    A fallback job records its schedule under a data source of its own, though, so the device's own job is to be preferred.

    :param wrap_up_job: The job wrapping up the chain, whose only argument is the list of its device jobs' ids.
    :param sensor:      The sensor whose schedule is asked for.
    :returns:           The device job, or None if none of the chain's jobs is still available.
    """
    subjob_ids = wrap_up_job.args[0] if wrap_up_job.args else []
    subjobs = [
        subjob
        for subjob in Job.fetch_many(subjob_ids, connection=wrap_up_job.connection)
        if subjob is not None
    ]
    sensor_ref = get_asset_or_sensor_ref(sensor)
    for subjob in subjobs:
        if subjob.meta.get("asset_or_sensor") == sensor_ref:
            return subjob
    for subjob in subjobs:
        if any(
            isinstance(value, dict) and value.get("sensor") == sensor.id
            for value in (subjob.kwargs.get("flex_model") or {}).values()
        ):
            return subjob
    return subjobs[0] if subjobs else None


def _scheduling_job_succeeded(job_id: str, connection) -> bool:
    """Tell whether a scheduling job produced a schedule, either by itself or through its fallback job.

    :param job_id:      Id of the scheduling job.
    :param connection:  Redis connection.
    """
    try:
        job = Job.fetch(job_id, connection=connection)
    except NoSuchJobError:
        return False
    if job.get_status(refresh=True) == JobStatus.FINISHED:
        return True
    fallback_job_id = job.meta.get("fallback_job_id")
    if fallback_job_id is None:
        return False
    return _scheduling_job_succeeded(fallback_job_id, connection)


def _add_inflexible_devices(flex_context: dict, sensors: list[Sensor]) -> None:
    """Add previously scheduled sensors to a (serialized) flex-context as inflexible devices.

    If the context already uses the deprecated ``inflexible-device-sensors`` key, bare
    sensor ids are appended there (their stored schedules are read according to each
    sensor's ``consumption_is_positive`` attribute, and mixing the deprecated key with
    the newer keys is rejected by FlexContextSchema.check_inflexible_devices).
    Otherwise, each sensor is routed to ``inflexible-consumption`` or
    ``inflexible-production`` according to that same attribute, which is also how the
    sign of the sensor's stored schedule was resolved when it was written
    (see :func:`_resolve_schedule_output_sign`).
    """
    already_listed = {
        entry["sensor"] if isinstance(entry, dict) else entry
        for key in INFLEXIBLE_DEVICE_KEYS
        for entry in (flex_context.get(key) or [])
    }
    for sensor in sensors:
        if sensor.id in already_listed:
            continue
        already_listed.add(sensor.id)
        if "inflexible-device-sensors" in flex_context:
            flex_context["inflexible-device-sensors"].append(sensor.id)
        elif sensor.get_attribute("consumption_is_positive", False):
            flex_context.setdefault("inflexible-consumption", []).append(
                {"sensor": sensor.id}
            )
        else:
            flex_context.setdefault("inflexible-production", []).append(
                {"sensor": sensor.id}
            )


def resolve_sequential_flex_model(
    asset: Asset, scheduler_kwargs: dict, scheduler_class: Type[Scheduler]
) -> list[dict]:
    """Work out which device each job of a sequential schedule computes for.

    A trigger may name the devices itself, or leave them to be collected from the asset tree,
    in which case each device's output sensor is read off its stored flex-model.
    The flex-model and flex-context in `scheduler_kwargs` are filled in as they are resolved,
    so that a caller which resolves first and schedules afterwards resolves only once.

    :returns: the flex-model entries, each naming the sensor its job computes for.
    """
    if not scheduler_kwargs["flex_model"]:
        scheduler = get_scheduler_instance(
            scheduler_class=scheduler_class,
            asset_or_sensor=asset,
            scheduler_params=scheduler_kwargs,
        )
        scheduler.collect_flex_config()
        collected_flex_model = deepcopy(scheduler.flex_model)
        scheduler_kwargs["flex_context"] = scheduler.flex_context
        scheduler.deserialize_config()
        scheduler_kwargs["flex_model"] = MultiSensorFlexModelSchema(many=True).load(
            collected_flex_model
        )

    flex_model = scheduler_kwargs["flex_model"]
    for child_flex_model in flex_model:
        if child_flex_model.get("sensor") is not None:
            continue
        sensor_ids = {
            sensor_reference["sensor"]
            for field in ("consumption", "production")
            if (sensor_reference := child_flex_model["sensor_flex_model"].get(field))
            is not None
        }
        if len(sensor_ids) != 1:
            device_asset = child_flex_model.get("asset")
            raise ValidationError(
                "Sequential scheduling requires each stored device flex-model to "
                "reference exactly one output sensor through 'consumption' or "
                f"'production' (asset {device_asset.id if device_asset else 'unknown'})."
            )
        child_flex_model["sensor"] = db.session.get(Sensor, sensor_ids.pop())
    return flex_model


@job_cache("scheduling")
def create_sequential_scheduling_job(
    asset: Asset,
    job_id: str | None = None,
    job_id_prefix: str | None = None,
    enqueue: bool = True,
    requeue: bool = False,
    force_new_job_creation: bool = False,
    scheduler_specs: dict | None = None,
    depends_on: list[Job] | None = None,
    success_callback: Callable | None = None,
    trigger: dict | None = None,
    **scheduler_kwargs,
) -> Job:
    """Create a chain of underlying jobs, one for each device, with one additional job to wrap up.

    :param asset:                   Asset (e.g. a site) for which the schedule is computed.
    :param job_id:                  Optionally, set the id of the wrap-up job explicitly, which is the job this returns.
                                    Ignored where `job_id_prefix` is given, which names every job in the chain.
    :param job_id_prefix:           Optionally, derive the id of every job in the chain from this prefix:
                                    `<prefix>-device-<sensor id>` per device, and `<prefix>-wrap-up` for the job that wraps up.
                                    Derived ids let a second attempt at the same work recognise the jobs the first one queued,
                                    which is what lets an automation run be dispatched again without scheduling a device twice.
    :param enqueue:                 If True, enqueues the job in case it is new.
    :param requeue:                 If True, requeues the job in case it is not new and had previously failed
                                    (this argument is used by the @job_cache decorator).
    :param force_new_job_creation:  If True, this attribute forces a new job to be created (skipping cache).
    :param success_callback:        Callback function that runs on success
                                    (this argument is used by the @job_cache decorator).
    :param trigger:                 Optional provenance metadata stored on every device job and the wrap-up job.
    :param scheduler_kwargs:        Dict containing start and end (both deserialized) the flex-context (serialized),
                                    and the flex-model (partially deserialized, see example below).
    :returns:                       The wrap-up job.

    Example of a partially deserialized flex-model per sensor:

        scheduler_kwargs["flex_model"] = [
            dict(
                sensor=<Sensor 5: power, unit: MW res.: 0:15:00>,
                sensor_flex_model={
                    'consumption-capacity': '10 kW',
                },
            ),
            dict(
                sensor=<deserialized sensor object>,
                sensor_flex_model=<still serialized flex-model>,
            ),
        ]

    """
    if enqueue is False:
        raise NotImplementedError(
            "See why: https://github.com/FlexMeasures/flexmeasures/pull/1313/files#r1971479492"
        )
    if scheduler_specs:
        scheduler_class: Type[Scheduler] = load_custom_scheduler(scheduler_specs)
    else:
        scheduler_class = find_scheduler_class(asset)
    flex_model = resolve_sequential_flex_model(asset, scheduler_kwargs, scheduler_class)

    # A scheduling request is one run of one generator,
    # so all of its device jobs record their schedules under one data source, describing the request's own configuration.
    # Without this, each device job would resolve a source of its own, from its own slice of the flex-model,
    # and a schedule could no longer be retrieved per device from the request's job.
    # The configuration travels with the jobs, rather than the data source it belongs to:
    # a source created here would live in the transaction of the request that enqueued the jobs,
    # which FlexMeasures does not commit (see `flexmeasures.data.transactional`), so the workers would never see it.
    request_scheduler = get_scheduler_instance(
        scheduler_class=scheduler_class,
        asset_or_sensor=asset,
        scheduler_params={
            **scheduler_kwargs,
            "flex_model": MultiSensorFlexModelSchema(many=True).dump(flex_model),
        },
    )
    data_source_config = request_scheduler.resolve_flex_config()

    jobs = []
    previous_sensors = []
    previous_job = depends_on
    for child_flex_model in flex_model:
        sensor = child_flex_model.pop("sensor")

        current_scheduler_kwargs = deepcopy(scheduler_kwargs)

        current_scheduler_kwargs["flex_model"] = child_flex_model["sensor_flex_model"]
        _add_inflexible_devices(
            current_scheduler_kwargs["flex_context"], previous_sensors
        )
        if "resolution" not in current_scheduler_kwargs:
            current_scheduler_kwargs["resolution"] = to_scheduling_resolution(
                sensor.event_resolution
            )
        current_scheduler_kwargs["asset_or_sensor"] = sensor

        job = create_scheduling_job(
            **current_scheduler_kwargs,
            data_source_config=data_source_config,
            scheduler_specs=scheduler_specs,
            requeue=requeue,
            # One id per device: a single id shared by the chain would have each device job overwrite the last.
            job_id=(
                f"{job_id_prefix}-device-{sensor.id}"
                if job_id_prefix is not None
                else None
            ),
            enqueue=enqueue,
            depends_on=previous_job,
            force_new_job_creation=force_new_job_creation,
            trigger=trigger,
        )
        jobs.append(job)
        previous_sensors.append(sensor)
        previous_job = job

    # create job that triggers when the last job is done
    wrap_up_job_id = f"{job_id_prefix}-wrap-up" if job_id_prefix is not None else job_id
    connection = current_app.queues["scheduling"].connection
    if wrap_up_job_id is not None and Job.exists(wrap_up_job_id, connection=connection):
        # An earlier attempt at the same work already created the wrap-up job, so leave it as it is.
        return Job.fetch(wrap_up_job_id, connection=connection)
    job = Job.create(
        func=cb_done_sequential_scheduling_job,
        args=([j.id for j in jobs],),
        id=wrap_up_job_id,
        depends_on=previous_job,
        ttl=int(
            current_app.config.get(
                "FLEXMEASURES_JOB_TTL", timedelta(-1)
            ).total_seconds()
        ),
        result_ttl=int(
            current_app.config.get(
                "FLEXMEASURES_PLANNING_TTL", timedelta(-1)
            ).total_seconds()
        ),  # NB job.cleanup docs says a negative number of seconds means persisting forever
        on_success=success_callback,
        connection=current_app.queues["scheduling"].connection,
    )
    job.meta["asset_or_sensor"] = get_asset_or_sensor_ref(asset)
    # This job should also run when a subjob failed (see _cascade_failure_to_dependents),
    # so it can report which devices could not be scheduled, instead of staying deferred forever.
    job.meta[RUNS_ON_CHAIN_FAILURE] = True
    if trigger:
        job.meta["trigger"] = trigger
    job.save_meta()

    try:
        job_status = job.get_status(refresh=True)
    except InvalidJobOperation:
        job_status = None

    # with job_status=None, we ensure that only fresh new jobs are enqueued (otherwise, they should be requeued instead)
    if enqueue and not job_status:
        current_app.queues["scheduling"].enqueue_job(job)
        current_app.job_map.add(
            asset.id,
            job.id,
            queue="scheduling",
            asset_or_sensor_type="asset",
        )
    return job


@job_cache("scheduling")
def create_simultaneous_scheduling_job(
    asset: Asset,
    job_id: str | None = None,
    enqueue: bool = True,
    requeue: bool = False,
    force_new_job_creation: bool = False,
    scheduler_specs: dict | None = None,
    depends_on: list[Job] | None = None,
    success_callback: Callable | None = None,
    trigger: dict | None = None,
    **scheduler_kwargs,
) -> Job:
    """Create a single job to schedule all devices at once.

    :param asset:                   Asset (e.g. a site) for which the schedule is computed.
    :param job_id:                  Optionally, set a job id explicitly.
    :param enqueue:                 If True, enqueues the job in case it is new.
    :param requeue:                 If True, requeues the job in case it is not new and had previously failed
                                    (this argument is used by the @job_cache decorator).
    :param force_new_job_creation:  If True, this attribute forces a new job to be created (skipping cache).
    :param success_callback:        Callback function that runs on success
                                    (this argument is used by the @job_cache decorator).
    :param trigger:                 Optional provenance metadata stored on the scheduling job.
    :param scheduler_kwargs:        Dict containing start and end (both deserialized) the flex-context (serialized),
                                    and the flex-model (partially deserialized, see example below).
    :returns:                       The scheduling job.

    Example of a partially deserialized flex-model per sensor:

        scheduler_kwargs["flex_model"] = [
            dict(
                sensor=<Sensor 5: power, unit: MW res.: 0:15:00>,
                sensor_flex_model={
                    'consumption-capacity': '10 kW',
                },
            ),
            dict(
                sensor=<deserialized sensor object>,
                sensor_flex_model=<still serialized flex-model>,
            ),
        ]

    """
    # Convert (partially) deserialized fields back to serialized form
    scheduler_kwargs["flex_model"] = MultiSensorFlexModelSchema(many=True).dump(
        scheduler_kwargs["flex_model"]
    )

    job = create_scheduling_job(
        asset_or_sensor=asset,
        **scheduler_kwargs,
        scheduler_specs=scheduler_specs,
        requeue=requeue,
        job_id=job_id,
        enqueue=False,  # we enqueue all jobs later in this method
        depends_on=depends_on,
        success_callback=success_callback,
        force_new_job_creation=force_new_job_creation,
        trigger=trigger,
    )

    try:
        job_status = job.get_status(refresh=True)
    except InvalidJobOperation:
        job_status = None

    # with job_status=None, we ensure that only fresh new jobs are enqueued (otherwise, they should be requeued instead)
    if enqueue and not job_status:
        current_app.queues["scheduling"].enqueue_job(job)
        current_app.job_map.add(
            asset.id,
            job.id,
            queue="scheduling",
            asset_or_sensor_type="asset",
        )

    return job


def _is_consumption_production_output(
    result: dict, asset_or_sensor: Asset | Sensor
) -> bool:
    """Return True when *result* is a dedicated consumption or production output schedule.

    A dedicated output schedule is one whose sensor is different from the main asset_or_sensor being scheduled,
    and whose name is ``"consumption_schedule"`` or ``"production_schedule"``.
    The main power schedule (including the backwards-compat wrapper for custom schedulers that return a plain Series)
    uses the same sensor as *asset_or_sensor* and is therefore not considered an output schedule.

    :param result:          Schedule output result dict with keys 'name', 'sensor', 'data'.
    :param asset_or_sensor: The Asset or Sensor being scheduled (main power sensor).
    :return:                True when the result targets a dedicated output sensor.
    """
    result_name = result.get("name", "")
    if result_name not in ("consumption_schedule", "production_schedule"):
        return False

    result_sensor = result["sensor"]
    # The main power schedule uses the same object as asset_or_sensor,
    # or – when asset_or_sensor is an Asset – one of its sensors.
    is_main = result_sensor == asset_or_sensor or (
        hasattr(asset_or_sensor, "generic_asset")
        and result_sensor.generic_asset == asset_or_sensor
    )
    return not is_main


def _set_flex_model_output_sensors_consumption_is_positive(
    flex_model: dict | list | None,
) -> None:
    """Set the ``consumption_is_positive`` attribute on consumption and production output sensors.

    Iterates over every device in *flex_model* and assigns::

        consumption sensor → consumption_is_positive = True
        production sensor  → consumption_is_positive = False

    A ``ValueError`` is raised immediately when the attribute is already present on a sensor
    but has the wrong value for the flex-model field that references it. Calling this function
    at job-creation time lets the API surface conflicts before any work is queued.

    A reference that is still a sensor ID is looked up rather than skipped,
    so that a flex-model which reached this function undeserialized still gets its sign conventions recorded.

    :param flex_model: Flex model — either a single-device ``dict`` or a ``list`` of per-device dicts.
                       Consumption/production fields are expected to reference a sensor, in any of the shapes :func:`_resolve_output_sensor` accepts.
    :raises ValueError: When ``consumption_is_positive`` is already set to the wrong value for the given flex-model field,
                        or when an output-sensor reference does not resolve to a sensor.
    """
    if flex_model is None:
        return
    models = flex_model if isinstance(flex_model, list) else [flex_model]
    for flex_model_d in models:
        if not isinstance(flex_model_d, dict):
            continue
        # A device's flex-model is nested under its own key in the multi-sensor form,
        # which is how a flex-model travels between the API and the scheduler (see MultiSensorFlexModelSchema).
        nested = flex_model_d.get(
            "sensor_flex_model", flex_model_d.get("sensor-flex-model")
        )
        if isinstance(nested, dict):
            _set_flex_model_output_sensors_consumption_is_positive(nested)
        for field_name, intended in [
            ("consumption", True),
            ("production", False),
        ]:
            sensor = _resolve_output_sensor(flex_model_d.get(field_name), field_name)
            if sensor is None:
                continue
            schedule_name = (
                "consumption_schedule" if intended else "production_schedule"
            )
            _assign_consumption_is_positive(sensor, intended, schedule_name)


def _resolve_output_sensor(field, field_name: str) -> Sensor | None:
    """The sensor that an output-sensor field refers to, if it refers to one at all.

    Such a field carries its sensor under ``"sensor"``: as a key when the field is a dict, and as an attribute when it is a sensor reference object.
    The value there is a ``Sensor`` once the flex-config has been deserialized, and the ID the client posted when it has not.
    All of these shapes resolve here, rather than the undeserialized ones being skipped,
    so that a reference which reached its caller undeserialized is still handled instead of silently ignored.
    A field that is not a sensor reference at all is not our business, and returns None:
    a custom scheduler is free to use these field names for something else entirely.

    :param field:       The output-sensor field, or None when the flex-config does not set it.
    :param field_name:  Name of the field, used in the error message.
    :returns:           The referenced sensor, or None when the field does not reference one.
    :raises ValueError: When the field references a sensor that cannot be resolved.
    """
    if isinstance(field, dict):
        reference = field.get("sensor")
    else:
        reference = getattr(field, "sensor", None)
    if reference is None:
        return None
    if isinstance(reference, Sensor):
        return reference
    if isinstance(reference, int) or (
        isinstance(reference, str) and reference.isdigit()
    ):
        sensor = db.session.get(Sensor, int(reference))
        if sensor is None:
            raise ValueError(
                f"The '{field_name}' output sensor references sensor {reference}, which does not exist."
            )
        return sensor
    raise ValueError(
        f"The '{field_name}' output sensor reference could not be resolved to a sensor: {reference!r}."
    )


def _assign_consumption_is_positive(
    sensor: Sensor, intended: bool, field_name: str
) -> None:
    """Set the ``consumption_is_positive`` attribute on a single output sensor.

    :param sensor:      The output sensor to mark.
    :param intended:    True when the sensor records consumption as positive values, False when it records production as positive values.
    :param field_name:  Name of the flex-model or flex-context field referencing the sensor, used in the error message.
    :raises ValueError: When the attribute is already set to a value other than *intended*.
    """
    existing = sensor.attributes.get("consumption_is_positive")
    if existing is not None and existing != intended:
        raise ValueError(
            f"Sensor {sensor} already has `consumption_is_positive={existing}`, "
            f"which conflicts with the '{field_name}' output schedule "
            f"(expected `consumption_is_positive={intended}`). "
            f"Remove or correct the attribute before running the scheduler."
        )
    sensor.attributes["consumption_is_positive"] = intended


def _set_flex_context_output_sensors_consumption_is_positive(
    flex_context: dict | list | None,
) -> None:
    """Set the ``consumption_is_positive`` attribute on aggregate output sensors.

    The flex-context's ``aggregate-consumption`` and ``aggregate-production`` sensors record the aggregate power schedule of all devices scheduled together,
    so they follow the same sign conventions as the flex-model's per-device ``consumption`` and ``production`` output sensors::

        aggregate-consumption sensor -> consumption_is_positive = True
        aggregate-production sensor  -> consumption_is_positive = False

    Without the attribute, the scheduler's consumption-positive values would be saved sign-flipped,
    following the default convention for power sensors (see :func:`_resolve_schedule_output_sign`).

    Both the single-dict flex-context and each entry of its ``commodities`` list can define these sensors,
    so both are visited here.
    A flex-context which reached this function undeserialized is handled rather than skipped,
    so its sign conventions are still recorded: a multi-commodity flex-context is a list before deserialization and a dict after,
    its per-commodity contexts are keyed ``commodities`` before and ``commodity_contexts`` after,
    and a reference that is still a sensor ID is looked up.

    :param flex_context: Flex context, or None when the scheduler has none.
    :raises ValueError:  When ``consumption_is_positive`` is already set to the wrong value for the given flex-context field,
                         or when an aggregate output-sensor reference does not resolve to a sensor.
    """
    if flex_context is None:
        return
    top_level = flex_context if isinstance(flex_context, list) else [flex_context]
    contexts = []
    for context in top_level:
        if not isinstance(context, dict):
            continue
        contexts.append(context)
        contexts.extend(
            context.get("commodity_contexts") or context.get("commodities") or []
        )
    for context in contexts:
        if not isinstance(context, dict):
            continue
        for field_name, intended in [
            ("aggregate_consumption", True),
            ("aggregate_production", False),
        ]:
            # The field is keyed with an underscore once deserialized, and with a dash as posted.
            field_label = field_name.replace("_", "-")
            field = context.get(field_name, context.get(field_label))
            sensor = _resolve_output_sensor(field, field_label)
            if sensor is None:
                continue
            _assign_consumption_is_positive(sensor, intended, field_label)


def _set_output_sensor_consumption_is_positive(
    result: dict, asset_or_sensor: Asset | Sensor
) -> None:
    """Set the ``consumption_is_positive`` attribute on a dedicated output sensor.

    For consumption output sensors the attribute is set to ``True`` (consumption is stored as
    positive values). For production output sensors it is set to ``False`` (production is stored
    as positive values, consumption as negative).

    The function is a no-op when *result* is not a dedicated consumption/production output
    schedule (as determined by :func:`_is_consumption_production_output`).

    A ``ValueError`` is raised when the attribute is already present on the sensor but points
    in the wrong direction for the flex-model field being used. This check runs *before* any
    data are written so that the error surfaces as early as possible.

    :param result:          Schedule output result dict with keys ``'name'``, ``'sensor'``,
                            ``'data'``.
    :param asset_or_sensor: The Asset or Sensor being scheduled (main power sensor).
    :raises ValueError:     When ``consumption_is_positive`` is already set to the wrong value
                            for the given flex-model field.
    """
    if not _is_consumption_production_output(result, asset_or_sensor):
        return

    result_sensor = result["sensor"]
    result_name = result.get("name", "")
    # consumption_schedule → True (consumption positive)
    # production_schedule  → False (production positive, i.e. consumption negative)
    intended = result_name == "consumption_schedule"
    existing = result_sensor.attributes.get("consumption_is_positive")
    if existing is not None and existing != intended:
        raise ValueError(
            f"Sensor {result_sensor} already has `consumption_is_positive={existing}`, "
            f"which conflicts with the '{result_name}' output schedule "
            f"(expected `consumption_is_positive={intended}`). "
            f"Remove or correct the attribute before re-running the scheduler."
        )

    result_sensor.set_attribute("consumption_is_positive", intended)


def _resolve_schedule_output_sign(
    result: dict,
    asset_or_sensor: Asset | Sensor,
) -> int:
    """Determine the sign multiplier for a schedule output result.

    Returns 1 (no sign change) or -1 (invert sign) depending on whether the result
    is a power schedule that needs sign conversion so that production is stored as positive
    values in the database.

    The scheduler always produces consumption-positive values. For sensors that carry
    ``consumption_is_positive=True`` (including consumption output sensors) no conversion
    is needed. For sensors with ``consumption_is_positive=False`` (production output sensors
    and the default convention for main power sensors) the sign is inverted.

    .. note::
        For consumption/production output sensors the ``consumption_is_positive`` attribute must be set before this function is called.
        It is set eagerly at job-creation time by :func:`_set_flex_model_output_sensors_consumption_is_positive`,
        and again by that same function after ``compute()``, as a safety-net for direct :func:`make_schedule` calls,
        and by :func:`_set_output_sensor_consumption_is_positive` earlier in the same loop iteration.
        The flex-context's aggregate output sensors are marked in both those places,
        by :func:`_set_flex_context_output_sensors_consumption_is_positive`.

    :param result:          Schedule output result dict with keys 'name', 'sensor', 'data'.
    :param asset_or_sensor: The Asset or Sensor being scheduled (main power sensor).
    :return:                Sign multiplier: 1 (keep sign) or -1 (invert sign).
    """
    result_sensor = result["sensor"]

    # Apply sign inversion for power sensors that record production as positive values
    # (i.e. those that do not carry consumption_is_positive=True).
    if result_sensor.measures_power and not result_sensor.get_attribute(
        "consumption_is_positive", False
    ):
        return -1

    return 1


@record_outcome_on_automation_run
def make_schedule(  # noqa: C901
    sensor_id: int | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    resolution: timedelta | None = None,
    asset_or_sensor: dict | None = None,
    belief_time: datetime | None = None,
    flex_model: dict | None = None,
    flex_context: dict | None = None,
    flex_config_has_been_deserialized: bool = False,
    scheduler_specs: dict | None = None,
    data_source_config: dict | None = None,
    dry_run: bool = False,
    **scheduler_kwargs: dict,
) -> dict:
    """
    This function computes a schedule. It returns a dict (see ``SchedulingJobResult``),
    which lists, per output sensor, the beliefs the schedule computed and those it recorded (under ``outputs``),
    and the total of the beliefs computed (``num-beliefs``).
    If the scheduler produced soft state-of-charge constraint analysis,
    the dict also holds that analysis under ``unresolved`` and ``resolved`` keys, which are empty lists otherwise.

    It can be queued as a job (see create_scheduling_job).
    In that case, it will probably run on a different FlexMeasures node than where the job is created.
    In any case, this function expects flex_model and flex_context to not have been deserialized yet.

    If the job depends on a nowcast job (see `queue_nowcast_job`), the schedule reads the nowcasts it recorded,
    and the dict reports on each of its sensors under ``forecast-refresh``.

    This is what this function does:
    - Settle the nowcasts the job waited for, if any
    - Find out which scheduler should be used & compute the schedule
    - Turn scheduled values into beliefs
    - Save the beliefs to the database, unless dry_run is False
    """
    # https://docs.sqlalchemy.org/en/13/faq/connections.html#how-do-i-use-engines-connections-sessions-with-python-multiprocessing-or-os-fork
    db.engine.dispose()

    resolution = to_scheduling_resolution(resolution)

    if sensor_id is not None:
        current_app.logger.warning(
            "The `sensor_id` keyword argument is deprecated. Please, consider using the argument `asset_or_sensor`."
        )
        asset_or_sensor = {"class": "Sensor", "id": sensor_id}

    asset_or_sensor: Asset | Sensor = get_asset_or_sensor_from_ref(asset_or_sensor)

    rq_job = get_current_job()
    if rq_job:
        click.echo(
            "Running Scheduling Job %s: %s, from %s to %s"
            % (rq_job.id, asset_or_sensor, start, end)
        )

    if scheduler_specs:
        scheduler_class: Type[Scheduler] = load_custom_scheduler(scheduler_specs)
    else:
        scheduler_class: Type[Scheduler] = find_scheduler_class(asset_or_sensor)

    data_source_info = scheduler_class.get_data_source_info()

    if belief_time is None:
        belief_time = server_now()

    scheduler_params = dict(
        start=start,
        end=end,
        resolution=resolution,
        belief_time=belief_time,
        flex_model=flex_model,
        flex_context=flex_context,
        return_multiple=True,
        **scheduler_kwargs,
    )

    scheduler: Scheduler = get_scheduler_instance(
        scheduler_class=scheduler_class,
        asset_or_sensor=asset_or_sensor,
        scheduler_params=scheduler_params,
    )

    if flex_config_has_been_deserialized:
        scheduler.config_deserialized = True

    # A job that waited for nowcasts says how they went, and has the scheduler read them.
    forecast_refresh, nowcast_sources = settle_nowcasts(rq_job)
    if nowcast_sources and not let_scheduler_read_nowcasts(scheduler, nowcast_sources):
        current_app.logger.warning(
            f"{scheduler_class.__name__} lists no inflexible devices to point at the nowcasts,"
            " so it reads them only where no source filter hides them."
        )

    # we get the default scheduler info in case it fails in the compute step
    if rq_job:
        rq_job.meta["scheduler_info"] = scheduler.info

    consumption_schedule: SchedulerOutputType = scheduler.compute()

    # Mark the output sensors with their sign convention.
    # At job-creation time this is already done eagerly;
    # calling it here again acts as a safety net for direct make_schedule invocations,
    # and can only be done now that compute() has deserialized the flex-model and flex-context.
    # The per-result net below covers a flex-model output sensor only when it sits on another asset,
    # so a device that records its schedule on a sensor of the very asset being scheduled needs this pass.
    _set_flex_model_output_sensors_consumption_is_positive(
        getattr(scheduler, "flex_model", None)
    )
    _set_flex_context_output_sensors_consumption_is_positive(
        getattr(scheduler, "flex_context", None)
    )

    # in case we are getting a custom Scheduler that hasn't implemented the multiple output return
    # this should only be called whenever the Scheduler applies to the Sensor.
    if isinstance(consumption_schedule, pd.Series):
        assert isinstance(asset_or_sensor, Sensor), ""
        consumption_schedule = [
            {
                "name": "consumption_schedule",
                "data": consumption_schedule,
                "sensor": asset_or_sensor,
            }
        ]

    if rq_job:
        click.echo("Job %s made schedule." % rq_job.id)
        rq_job.meta["scheduler_info"] = scheduler.info

    # The scheduler's own data source, which also records the flex config it computed under.
    # A device job of a sequential schedule is handed the configuration of the request it belongs to,
    # so that one request records one schedule per sensor, rather than one per device's own config.
    # It is handed the configuration rather than a data source id,
    # because that id would come from a row created while the request that enqueued this job was still open,
    # and this session never sees it.
    if data_source_config is not None:
        scheduler.record_config(data_source_config)
    data_source = scheduler.data_source

    # saving info on the job, so the API for a job can look the data up
    if rq_job:
        data_source_info["id"] = data_source.id
        rq_job.meta["data_source_info"] = data_source_info
        rq_job.save_meta()

    # Save any result that specifies a sensor to save it to
    from flexmeasures.data.services.automations import (
        automation_id_of_job,
        sensors_automation_job_may_record_on,
    )

    # Judge the whole set before writing any of it, as for every data generator.
    # A refusal should not depend on the caller's transaction discipline, and `make_schedule` is also called directly.
    check_generator_results(
        consumption_schedule,
        sensors_automation_job_may_record_on(rq_job),
        describe_generator(scheduler),
        automation_id_of_job(rq_job),
    )
    scheduling_result_dict: dict = SchedulingJobResult().to_dict()
    to_save = []
    # On a dry run, nothing is saved, so the outputs say what was computed, and that none of it was saved.
    dry_run_outputs = []
    reaction_rules: dict = {}
    for result in consumption_schedule:
        if result.get("name") == SCHEDULING_RESULT_KEY:
            scheduling_result_dict = result["data"].to_dict()
            continue
        if rq_job and result.get("name") == "commitment_costs":
            rq_job.meta["scheduler_info"]["commitment_costs"] = result["data"]
            # Persist right away: this runs after the job's last save_meta() call,
            # and RQ saves a finishing job with include_meta=False,
            # so without an explicit save here the costs never reach Redis.
            rq_job.save_meta()
            continue
        if rq_job and result.get("name") == "commodity_costs":
            rq_job.meta["scheduler_info"]["commodity_costs"] = result["data"]
            rq_job.save_meta()
            continue
        if result.get("name") == "stock_values":
            if rq_job:
                rq_job.meta["scheduler_info"]["stock-values"] = result["data"]
                rq_job.save_meta()
            continue
        if result.get("name") == "reaction_rule":
            # Reaction rules are not stored as sensor data;
            # they are kept in the job meta, so the schedule-serving API can include them in its response.
            df = result["data"]
            reaction_rules[result["sensor"].id] = {
                "start": df.index[0].isoformat(),
                "resolution": duration_isoformat(pd.to_timedelta(df.index.freq)),
                "unit": result.get("unit", "MW"),
                "retrigger-on-band-exit": result.get("retrigger_on_band_exit", True),
                "reference": df["reference"].tolist(),
                # The response curve per slot, as [deviation, setpoint] pairs, or None where the device does not react.
                "curve": (
                    [
                        (
                            None
                            if curve is None
                            else [
                                [float(deviation), float(setpoint)]
                                for deviation, setpoint in zip(*curve)
                            ]
                        )
                        for curve in df["curve"]
                    ]
                    if "curve" in df
                    else None
                ),
                # The groups of devices the device belongs to, per slot: each referenced as in the flex-model's `group` field, with its members as sensor references,
                # its reference (its planned flow), and the range its flow may deviate within, a side without a limit being None (JSON null).
                # A group with a breach-priced limit also gets a curve of how far its flow pays to deviate past that range, never past its hard power capacity.
                "groups": (
                    [
                        [
                            {
                                "group": _group_reference(group["group"]),
                                "members": _member_references(
                                    group["members"], group["shares"]
                                ),
                                "reference": float(group["reference"]),
                                "range": [
                                    float(side) if math.isfinite(side) else None
                                    for side in group["range"]
                                ],
                                **(
                                    {
                                        "curve": [
                                            [float(x), float(y)]
                                            for x, y in group["curve"]
                                        ],
                                    }
                                    if group.get("curve")
                                    else {}
                                ),
                            }
                            for group in (groups or [])
                        ]
                        for groups in df["groups"]
                    ]
                    if "groups" in df
                    else None
                ),
            }
            continue
        if "sensor" not in result:
            continue

        # Ensure consumption_is_positive is set before resolving the sign.
        # At job-creation time this is already done eagerly; calling it here again
        # acts as a safety net for direct make_schedule invocations and raises a
        # ValueError on attribute conflicts before any data are written.
        _set_output_sensor_consumption_is_positive(result, asset_or_sensor)

        sign = _resolve_schedule_output_sign(result, asset_or_sensor)

        # For consumption schedules, positive values denote consumption. For the db, consumption is negative.
        # The beliefs are built from the schedule as a whole, so that pandas works out the belief horizons, in absolute time.
        # One TimedBelief per value works them out on the wall clock where the schedule is indexed in a region's timezone,
        # which recorded belief times an hour off for the events on the other side of a DST transition.
        # They are indexed in the timezone of the sensor, whose calendar decides when a day starts, for a sensor recording per day.
        bdf = tb.BeliefsDataFrame(
            (sign * result["data"])
            .tz_convert(result["sensor"].timezone)
            .rename("event_value")
            .rename_axis("event_start"),
            belief_time=belief_time,
            sensor=result["sensor"],
            source=data_source,
        )

        # Set the correct event resolution
        if resolution is not None and bdf.event_resolution != timedelta(0):
            bdf.event_resolution = resolution

            # Resample from the scheduling resolution to the sensor resolution
            # todo: move this into save_to_db
            bdf = bdf.resample_events(bdf.sensor.event_resolution)

        if not dry_run:
            to_save.append({"sensor": result["sensor"], "data": bdf})
        else:
            dry_run_outputs.append(
                {"sensor_id": result["sensor"].id, "n_computed": len(bdf), "n_rows": 0}
            )
            # Report what would have been saved, in the same terms as a forecast dry run does:
            # the sensor, the number of beliefs, and the events they cover.
            event_range = (
                f", covering events from {bdf.event_starts.min()} until {bdf.event_ends.max()}"
                if not bdf.empty
                else ""
            )
            print(
                f"\nNot recording schedule for sensor `{bdf.sensor}` (ID {bdf.sensor.id}) in the database (because of --dry-run),"
                f" but this is what I computed ({len(bdf)} beliefs{event_range}):\n{bdf}"
            )

    # Saved the way every data generator's results are: all or nothing, and counting the beliefs actually saved,
    # which leaves out beliefs that repeat what is already on record.
    # Each output also counts the beliefs computed, so that saving none does not read as computing none.
    saved = save_generator_results(to_save) if to_save else []
    outputs = outputs_of_job_result(saved + dry_run_outputs)
    scheduling_result_dict["outputs"] = outputs
    # num-beliefs is the total of the beliefs computed, also on a dry run.
    scheduling_result_dict["num-beliefs"] = sum(
        output["num-computed-beliefs"] for output in outputs
    )

    if forecast_refresh is not None:
        scheduling_result_dict[FORECAST_REFRESH_KEY] = forecast_refresh

    if rq_job and reaction_rules:
        rq_job.meta["reaction_rules"] = reaction_rules
        rq_job.save_meta()

    if not dry_run:
        scheduler.persist_flex_model()
        db.session.commit()

    return scheduling_result_dict


def find_scheduler_class(asset_or_sensor: Asset | Sensor) -> type:
    """
    Find out which scheduler to use, given an asset or sensor.
    This will morph into a logic store utility, and schedulers should be registered for asset types there,
    instead of this fixed lookup logic.
    """

    # Choose which algorithm to use  TODO: unify loading this into a func store concept
    # first try to look if there's a "custom-scheduler" defined
    if "custom-scheduler" in asset_or_sensor.attributes:
        scheduler_name = asset_or_sensor.attributes.get("custom-scheduler")
        # Attributes are editable by account members, so they may only name a registered scheduler (e.g. from a plugin).
        # The module/class form would import or execute a module or file of their choosing.
        if not isinstance(scheduler_name, str):
            raise ValueError(
                "The custom-scheduler attribute must be the name of a registered scheduler."
            )
        return load_custom_scheduler(scheduler_name)

    if isinstance(asset_or_sensor, Sensor):
        asset = asset_or_sensor.generic_asset
    else:
        asset = asset_or_sensor

    if asset.generic_asset_type.name in ("process", "load"):
        scheduler_class = ProcessScheduler
    else:
        scheduler_class = StorageScheduler

    return scheduler_class


def handle_scheduling_exception(
    job, exc_type, exc_value, traceback: TracebackType | StackSummary | None
):
    """
    Store exception as job meta data.
    """
    click.echo(
        "HANDLING RQ SCHEDULING WORKER EXCEPTION: %s:%s\n" % (exc_type, exc_value)
    )

    if isinstance(traceback, TracebackType):
        print_tb(traceback)
    store_job_exception(job, exc_type, exc_value)


def get_data_source_for_job(job: Job, type: str = "scheduler") -> DataSource | None:
    """
    Try to find the data source linked by this scheduling or forecasting job.

    We expect that enough info on the source was placed in the meta dict, either:
    - the DataSource ID itself (i.e. the normal situation), or
    - enough info to facilitate a DataSource query (as a fallback).
    """
    data_source_info = job.meta.get("data_source_info")
    if data_source_info and "id" in data_source_info:
        # this is the expected outcome
        return db.session.get(DataSource, data_source_info["id"])
    if data_source_info is None:
        raise ValueError(
            f"Cannot look up {type} data without knowing the full data_source_info (version)."
        )
    sources = db.session.scalars(
        select(DataSource)
        .filter_by(
            type=type,
            **data_source_info,
        )
        .order_by(DataSource.version.desc())
    ).all()  # Might still be more than one, e.g. per user
    if len(sources) == 0:
        return None
    return sources[0]
