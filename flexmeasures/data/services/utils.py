from __future__ import annotations

import hashlib
import base64
from typing import Type
import functools
from copy import deepcopy
import inspect

import click
from sqlalchemy import JSON, String, cast, literal
from flask import current_app
from rq import Queue
from redis.exceptions import LockError
from rq.job import Job, JobStatus
from sqlalchemy import select

from flexmeasures import Sensor, Asset

from flexmeasures.data import db
from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType
from flexmeasures.data.models.planning import Scheduler
from flexmeasures.data.services.platform_failures import name_error_type
from flexmeasures.utils.flexmeasures_inflection import capitalize


def get_scheduler_instance(
    scheduler_class: Type[Scheduler], asset_or_sensor: Asset | Sensor, scheduler_params
) -> Scheduler:
    """
    Get an instance of a Scheduler adapting for the previous Scheduler signature,
    where a sensor is passed, to the new one where the asset_or_sensor is introduced.
    """

    _scheduler_params = deepcopy(scheduler_params)

    if "asset_or_sensor" not in inspect.signature(scheduler_class).parameters:
        _scheduler_params["sensor"] = asset_or_sensor
    else:
        _scheduler_params["asset_or_sensor"] = asset_or_sensor

    return scheduler_class(**_scheduler_params)


def get_asset_or_sensor_ref(asset_or_sensor: Asset | Sensor) -> dict:
    class_name = asset_or_sensor.__class__.__name__
    # todo: remove these two lines after renaming the GenericAsset class to Asset
    if class_name == "GenericAsset":
        class_name = "Asset"
    return {"id": asset_or_sensor.id, "class": class_name}


def failed_job_exc_info(job: Job) -> str | None:
    """Return traceback text for failed RQ jobs when the worker stored it."""
    if not job.is_failed:
        return None

    latest_result = job.latest_result()
    if latest_result is None:
        return None

    return latest_result.exc_string


def store_job_exception(
    job: Job,
    exc_type: type[BaseException] | None,
    exc_value: BaseException | None,
    hint: str | None = None,
) -> dict:
    """Store a summary of a job's failure in its meta, the same way for every queue, and return that summary.

    The summary is a plain dict of JSON-serializable values rather than the exception itself, for two reasons.
    RQ pickles a job's meta, and an exception that cannot be unpickled would make RQ drop the job's whole meta.
    The RQ dashboard's job page serializes the meta as JSON, which an exception object fails
    (see https://github.com/Parallels/rq-dashboard/issues/510, and the fallback in ``flexmeasures.ui``).
    It holds the exception's type and message, a hint for the user where there is one,
    and the facts a refusal to record on an unchecked sensor carries, so that a reader need not parse them from the message.
    """
    from flexmeasures.data.services.generator_results import (
        GeneratorWritesUncheckedSensor,
    )

    if exc_type is None and exc_value is not None:
        exc_type = type(exc_value)
    summary: dict = {
        "type": name_error_type(exc_type) if exc_type is not None else None,
        "message": str(exc_value) if exc_value is not None else "",
    }
    if hint:
        summary["hint"] = hint
    if isinstance(exc_value, GeneratorWritesUncheckedSensor):
        summary["generator"] = exc_value.generator
        summary["refused_sensor_ids"] = list(exc_value.refused_sensor_ids)
        summary["permitted_sensor_ids"] = list(exc_value.permitted_sensor_ids)
        summary["automation_id"] = exc_value.automation_id
    job.meta["exception"] = summary
    job.save_meta()
    return summary


def failed_job_reason(job: Job) -> str | None:
    """Return a short failure reason for failed RQ jobs when available."""
    exception = job.meta.get("exception")
    if isinstance(exception, dict) and "type" in exception:
        reason = f"{exception['type']}: {exception.get('message', '')}"
        if exception.get("hint"):
            reason = f"{reason.rstrip('.')}. {exception['hint']}"
        return reason
    # Jobs that failed before every queue stored a summary hold a message, or the exception itself.
    if isinstance(exception, str):
        return exception
    if exception is not None:
        return f"{type(exception).__name__}: {exception}"

    exc_info = failed_job_exc_info(job)
    if exc_info is None:
        return None

    return next(
        (line.strip() for line in reversed(exc_info.splitlines()) if line.strip()),
        None,
    )


def _find_awaited_job(job: Job) -> Job | None:
    """Find the job that a deferred job waits for.

    A job may depend on several others, such as the job wrapping up a forecast over several cycles.
    Pick one that is still to be processed, if any, else one that did not finish (for instance, because it failed).

    :returns: The job, or None if none of the jobs that it depends on is still available.
    """

    def rank(dependency: Job) -> int:
        status = dependency.get_status(refresh=False)
        if status == JobStatus.FINISHED:
            return 2
        if status in (JobStatus.FAILED, JobStatus.STOPPED, JobStatus.CANCELED):
            return 1
        return 0

    return min(job.fetch_dependencies(), key=rank, default=None)


def job_status_description(job: Job, extra_message: str | None = None):
    """Return a matching description for the job's status."""

    queue_name = job.origin  # Name of the queue that the job is in
    job_status = job.get_status()
    if job_status == JobStatus.QUEUED:
        description = f"{capitalize(queue_name)} job waiting to be processed."
    elif job_status == JobStatus.FINISHED:
        description = f"{capitalize(queue_name)} job has finished."
    elif job_status == JobStatus.FAILED:
        reason = failed_job_reason(job)
        if reason:
            description = (
                f"{capitalize(queue_name)} job failed with {reason.rstrip('.')}."
            )
        else:
            description = (
                f"{capitalize(queue_name)} job failed, "
                "but no exception information was stored."
            )
    elif job_status == JobStatus.STARTED:
        description = f"{capitalize(queue_name)} job in progress."
    elif job_status == JobStatus.DEFERRED:
        awaited_job = _find_awaited_job(job)
        if awaited_job is None:
            description = (
                f"{capitalize(queue_name)} job waiting for unknown job to be processed."
            )
        else:
            # RQ 2 jobs have no status attribute: get_status() reads it (as a JobStatus, whose value is e.g. "queued")
            awaited_job_status = awaited_job.get_status()
            awaited_job_status = getattr(
                awaited_job_status, "value", awaited_job_status
            )
            description = f'{capitalize(queue_name)} job waiting for {awaited_job_status} job "{awaited_job.id}" to be processed.'
    elif job_status == JobStatus.SCHEDULED:
        description = (
            f"{capitalize(queue_name)} job is scheduled to run at a later time."
        )
    elif job_status == JobStatus.STOPPED:
        description = f"{capitalize(queue_name)} job has been stopped."
    elif job_status == JobStatus.CANCELED:
        description = f"{capitalize(queue_name)} job has been cancelled."
    else:
        description = f"{capitalize(queue_name)} job has an unknown status."

    return description + f" {extra_message}" if extra_message else description


def get_asset_or_sensor_from_ref(asset_or_sensor: dict):
    """
    Fetch Asset or Sensor object described by the asset_or_sensor dictionary.
    This dictionary needs to contain the class name and row id.

    We currently cannot simplify this by just passing around the object
    instead of the class name: i.e. the function arguments need to
    be serializable as job parameters.

    Examples:

    >> get_asset_or_sensor({"class" : "Asset", "id" : 1})

    Asset(id=1)

    >> get_asset_or_sensor({"class" : "Sensor", "id" : 2})

    Sensor(id=2)
    """
    if asset_or_sensor["class"] in (Asset.__name__, "Asset"):
        klass = Asset
    elif asset_or_sensor["class"] == Sensor.__name__:
        klass = Sensor
    else:
        raise ValueError(
            f"Unrecognized class `{asset_or_sensor['class']}`. Please, consider using Asset or Sensor."
        )

    return db.session.get(klass, asset_or_sensor["id"])


def get_or_create_model(
    model_class: Type[GenericAsset | GenericAssetType | Sensor], **kwargs
) -> GenericAsset | GenericAssetType | Sensor:
    """Get a model from the database or add it if it's missing.

    For example:
    >>> weather_station_type = get_or_create_model(
    ...     GenericAssetType,
    ...     name="weather station",
    ...     description="A weather station with various sensors.",
    ... )
    """

    # unpack custom initialization parameters that map to multiple database columns
    init_kwargs = kwargs.copy()
    lookup_kwargs = kwargs.copy()
    if "knowledge_horizon" in kwargs:
        (
            lookup_kwargs["knowledge_horizon_fnc"],
            lookup_kwargs["knowledge_horizon_par"],
        ) = lookup_kwargs.pop("knowledge_horizon")

    # Find out which attributes are dictionaries mapped to JSON database columns,
    # or callables mapped to string database columns (by their name)
    filter_json_kwargs = {}
    filter_by_kwargs = lookup_kwargs.copy()
    for kw, arg in lookup_kwargs.items():
        model_attribute = getattr(model_class, kw)
        if hasattr(model_attribute, "type") and isinstance(model_attribute.type, JSON):
            filter_json_kwargs[kw] = filter_by_kwargs.pop(kw)
        elif callable(arg) and isinstance(model_attribute.type, String):
            # Callables are stored in the database by their name
            # e.g. knowledge_horizon_fnc = x_days_ago_at_y_oclock
            # is stored as "x_days_ago_at_y_oclock"
            filter_by_kwargs[kw] = filter_by_kwargs[kw].__name__
        else:
            # The kw is already present in filter_by_kwargs and doesn't need to be adapted
            # i.e. it can be used as an argument to .filter_by()
            pass

    # See if the model already exists as a db row
    model_query = select(model_class)
    for kw, arg in filter_by_kwargs.items():
        model_attribute = getattr(model_class, kw)
        if arg is None or not hasattr(model_attribute, "type"):
            # A check for NULL, or a relationship, which filter_by knows how to handle
            model_query = model_query.filter_by(**{kw: arg})
        else:
            # Bind the value as the column's own type, so the database reads it as it does when inserting,
            # e.g. an ISO 8601 duration such as "PT1H" for an interval column, rather than comparing the column with text.
            model_query = model_query.filter(
                model_attribute == literal(arg, model_attribute.type)
            )
    for kw, arg in filter_json_kwargs.items():
        model_query = model_query.filter(
            cast(getattr(model_class, kw), String) == cast(literal(arg, JSON()), String)
        )
    model = db.session.execute(model_query).scalar_one_or_none()

    # Create the model and add it to the database if it didn't already exist
    if model is None:
        model = model_class(**init_kwargs)
        db.session.add(model)
        db.session.flush()  # assign ID
        click.echo(f"Created {repr(model)}")
    return model


def make_hash_sha256(o):
    """
    SHA256 instead of Python's hash function because apparently, python native hashing function
    yields different results on restarts.
    Source: https://stackoverflow.com/a/42151923
    """
    hasher = hashlib.sha256()
    hasher.update(repr(make_hashable(o)).encode())
    return base64.b64encode(hasher.digest()).decode()


def make_hashable(o):
    """
    Function to create hashes for dictionaries with nested objects
    Source: https://stackoverflow.com/a/42151923
    """
    if isinstance(o, (tuple, list)):
        return tuple((make_hashable(e) for e in o))

    if isinstance(o, dict):
        return tuple(sorted((k, make_hashable(v)) for k, v in o.items()))

    if isinstance(o, (set, frozenset)):
        return tuple(sorted(make_hashable(e) for e in o))

    if callable(
        getattr(o, "make_hashable", None)
    ):  # checks if the object o has the method make_hashable
        return o.make_hashable()

    return o


def hash_function_arguments(args, kwags):
    """Combines the hashes of the args and kargs

    The way to go to do h(x,y) = hash(hash(x) || hash(y)) because it avoid the following:

    1) h(x,y) = hash(x || y), might create a collision if we delete the last n characters of x and we append them in front of y. e.g h("abc", "d") = h("ab", "cd")
    2) we don't want to sort x and y, because we need the function h(x,y) != h(y,x)
    3) extra hashing just avoid that we can't decompose the input arguments and track if the same args or kwarg are called several times. More of a security measure I think.

    source: https://crypto.stackexchange.com/questions/55162/best-way-to-hash-two-values-into-one
    """
    return make_hash_sha256(
        make_hash_sha256(args) + make_hash_sha256(kwags)
    )  # concat two hashes


# Seconds after which a job cache lock expires, in case the process holding it dies.
JOB_CACHE_LOCK_TIMEOUT = 60
# Seconds to wait for another call with the same arguments to finish creating its job.
JOB_CACHE_LOCK_BLOCKING_TIMEOUT = 30


def job_cache(queue: str):
    """
    To avoid recomputing the same task multiple times, this decorator checks if the function has already been called with the
    same arguments. Input arguments are hashed and stored as Redis keys with the values being the job IDs `input_arguments_hash:job_id`).

    The benefits of using redis to store the input arguments over a local cache, such as LRU Cache, are:
    1) It will work in distributed environments (in computing clusters), where multiple workers will avoid repeating work as the cache will be shared across them.
    2) Cached calls are logged, which means that we can easily debug.
    3) Cache will still be there on restarts.

    Arguments
    :param queue: name of the queue
    """

    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            # Get the redis connection
            connection = current_app.redis_connection

            kwargs_for_hash = kwargs.copy()
            requeue = kwargs_for_hash.pop("requeue", False)

            # checking if force is an input argument of `func`
            force_new_job_creation = kwargs_for_hash.pop(
                "force_new_job_creation", False
            )

            # creating a hash from args and kwargs_for_hash
            args_hash = f"{queue}:{func.__name__}:{hash_function_arguments(args, kwargs_for_hash)}"

            # Hold a lock on this hash while checking the cache and creating the job,
            # so that concurrent calls with the same arguments share one job, rather than each missing the cache and creating their own.
            lock = connection.lock(
                f"{args_hash}:lock",
                timeout=JOB_CACHE_LOCK_TIMEOUT,
                blocking_timeout=JOB_CACHE_LOCK_BLOCKING_TIMEOUT,
            )
            locked = lock.acquire()
            if not locked:
                current_app.logger.warning(
                    f"Timed out waiting for another call to {func.__name__} with the same arguments; creating a job without the lock."
                )
            try:
                # check the redis connection for a cached job ID (a single read, as the key can expire in between two)
                cached_job_id = (
                    None if force_new_job_creation else connection.get(args_hash)
                )
                if cached_job_id is not None:
                    current_app.logger.info(
                        f"The function {func.__name__} has been called already with the same arguments. Skipping..."
                    )

                    # get job id
                    job_id = cached_job_id.decode()

                    # check if the job exists and, if it doesn't, skip fetching and generate new job
                    if Job.exists(job_id, connection=connection):
                        job = Job.fetch(
                            job_id, connection=connection
                        )  # get job object from job id

                        # requeue if failed and requeue flag is true
                        if job.is_failed and requeue:
                            job.requeue()

                        return job  # returning the same job regardless of the status (SUCCESS, FAILED, ...)

                # if the job description is new -> create job
                job = func(*args, **kwargs)  # create a new job

                # store function call in redis by mapping the hash of the function arguments to its job id
                connection.set(
                    args_hash,
                    job.id,
                    ex=current_app.config["FLEXMEASURES_JOB_CACHE_TTL"],
                )

            finally:
                if locked:
                    try:
                        lock.release()
                    except LockError:
                        # The lock expired while creating the job, so it is no longer ours to release.
                        pass

            return job

        return wrapper

    return decorator


def sort_jobs(queue: Queue, jobs: list[str | Job]) -> list[Job]:
    """Sort jobs in chronological order of creation, and return Job objects."""
    jobs = [queue.fetch_job(job) if isinstance(job, str) else job for job in jobs]
    jobs = [
        job for job in jobs if job is not None
    ]  # Remove any None entries (in case some jobs don’t exist)
    sorted_jobs = sorted(jobs, key=lambda job: job.created_at)
    return sorted_jobs
