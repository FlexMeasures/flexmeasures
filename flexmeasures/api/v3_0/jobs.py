from __future__ import annotations

from datetime import datetime

from flask import current_app
from flask_classful import FlaskView, route
from flask_json import as_json
from flask_security import auth_required, current_user
from redis.exceptions import ConnectionError as RedisConnectionError
from rq.job import Job, JobStatus, NoSuchJobError
from werkzeug.exceptions import Forbidden
from webargs.flaskparser import use_kwargs
from marshmallow import fields

from flexmeasures.api.common.rate_limiting import limit_triggers
from flexmeasures.api.common.responses import request_accepted_for_processing
from flexmeasures.data.services.utils import failed_job_exc_info, job_status_description
from flexmeasures.auth.policy import check_access, user_has_admin_access
from flexmeasures.data import db
from flexmeasures.data.models.audit_log import AssetAuditLog
from flexmeasures.data.services.job_rerun import (
    JobNotFailed,
    JobNotRerunnable,
    check_job_rerun_access,
    rerun_failed_job,
)
from flexmeasures.data.models.time_series import Sensor
from flexmeasures.data.services.utils import get_asset_or_sensor_from_ref


def _isoformat_or_none(dt: datetime | None) -> str | None:
    """Return an ISO-8601 string for *dt*, or ``None`` when *dt* is absent."""
    return dt.isoformat() if dt is not None else None


def _job_read_context(job: Job):
    """Resolve the asset or sensor whose read access governs this job."""
    asset_or_sensor_ref = job.meta.get("asset_or_sensor") or job.kwargs.get(
        "asset_or_sensor"
    )
    if asset_or_sensor_ref is not None:
        return get_asset_or_sensor_from_ref(asset_or_sensor_ref)

    sensor_id = job.meta.get("sensor_id")
    if sensor_id is None:
        forecast_kwargs = job.meta.get("forecast_kwargs", {})
        if isinstance(forecast_kwargs, dict):
            sensor_id = forecast_kwargs.get("sensor_id")
    if sensor_id is None:
        sensor_id = job.kwargs.get("sensor_id")

    if sensor_id is None:
        return None

    return db.session.get(Sensor, sensor_id)


def check_job_read_access(job: Job):
    """Check that the current user may read the asset or sensor the job is about.

    Jobs whose asset or sensor cannot be found (e.g. it was deleted) are only readable by admins and admin-readers.
    """
    read_context = _job_read_context(job)
    if read_context is None:
        if not user_has_admin_access(current_user, "read"):
            raise Forbidden(
                f"Job {job.id} is not about an asset or sensor you have access to."
            )
        return
    check_access(read_context, "read")


def _job_queue_unavailable_response():
    return (
        dict(
            status="ERROR",
            message="Job queues are currently unavailable.",
        ),
        503,
    )


class JobAPI(FlaskView):
    """
    Endpoint for querying the status of background jobs by UUID.
    """

    route_base = "/jobs"
    trailing_slash = False

    @route("/<uuid>", methods=["GET"])
    @auth_required()
    @use_kwargs({"job_id": fields.Str(data_key="uuid", required=True)}, location="path")
    @as_json
    def get_job_status(self, job_id: str, **kwargs):
        """
        .. :quickref: Jobs; Get the status of a background job

        ---
        get:
          summary: Get the status of a background job
          description: |
            Look up a background job by its UUID and see whether it is queued, running, finished, or failed.

            The response includes a status message plus job metadata,
            such as the queue name, function name, timestamps, and the job result when available.

            Failed jobs also include traceback information when the worker stored it with the job result.

            For a finished scheduling job, ``result`` is an object.
            For a ``StorageScheduler`` job, it holds soft state-of-charge constraint analysis:
            ``unresolved`` lists constraints the scheduler could not satisfy,
            and ``resolved`` lists constraints that were satisfied with some margin.
            Each device entry's ``soc-minima``/``soc-maxima`` value is a list,
            holding one entry per violated slot (for ``unresolved``) or per met slot with its margin (for ``resolved``), ordered chronologically.
            Both arrays are empty when the flex model defines no ``soc-minima``/``soc-maxima``, or when a scheduler other than ``StorageScheduler`` was used.
            This is the only place constraint analysis is available:
            the sensor schedule endpoint (``GET /api/v3_0/sensors/<id>/schedules/<uuid>``) returns power values only.
            The ``outputs`` field lists one entry per sensor the schedule records on:
            the ``sensor`` (its ID), the number of beliefs (scheduled values) the scheduler computed for it (``num-computed-beliefs``),
            and the number recorded in the database (``num-recorded-beliefs``), which leaves out beliefs that were already on record or had no value.
            The ``num-beliefs`` field holds the total of ``num-computed-beliefs`` across ``outputs``.
            Where a device's flex-model set ``react``, the ``reaction-sensors`` field lists the power sensors of the devices that got reaction rules,
            in the order in which they react in series:
            a client subtracts the power of each of them from the meter, and fetches their rules from the sensor schedule endpoint.

            For a finished reporting job, ``result`` is an object holding the same ``outputs`` field, with one entry per output sensor of the report.
          security:
            - ApiKeyAuth: []
          parameters:
            - in: path
              name: uuid
              required: true
              description: UUID of the background job.
              example: b3d26a8a-7a43-4a9f-93e1-fc2a869ea97b
              schema:
                type: string
          responses:
            200:
              description: Finished job status retrieved successfully.
              content:
                application/json:
                  schema:
                    type: object
                    properties:
                      status:
                        type: string
                        enum:
                          - QUEUED
                          - STARTED
                          - FINISHED
                          - FAILED
                          - DEFERRED
                          - SCHEDULED
                          - STOPPED
                          - CANCELED
                        description: Current status of the job.
                      message:
                        type: string
                        description: Human-readable description of the job status.
                      result:
                        description: >
                          Return value of the job function, or null when not yet available.
                          For a finished scheduling job, this is an object;
                          a ``StorageScheduler`` job populates it with ``unresolved``/``resolved`` soft state-of-charge constraint analysis
                          (empty arrays when the flex model defines no ``soc-minima``/``soc-maxima``, or when a scheduler other than ``StorageScheduler`` was used).
                          Its ``outputs`` field lists, per sensor the schedule records on, the ``sensor`` (its ID),
                          ``num-computed-beliefs`` and ``num-recorded-beliefs``,
                          and its ``num-beliefs`` field holds the total of ``num-computed-beliefs`` across ``outputs``.
                          Where a device's flex-model set ``react``, its ``reaction-sensors`` field lists the power sensors of the devices that got reaction rules, in the order in which they react in series.
                          For a finished reporting job, this is an object holding the same ``outputs`` field.
                        nullable: true
                      func-name:
                        type: string
                        description: Fully-qualified name of the function executed by this job.
                      origin:
                        type: string
                        description: Name of the queue the job was placed on.
                      enqueued-at:
                        type: string
                        format: date-time
                        nullable: true
                        description: ISO-8601 timestamp of when the job was enqueued.
                      started-at:
                        type: string
                        format: date-time
                        nullable: true
                        description: ISO-8601 timestamp of when the job started executing.
                      ended-at:
                        type: string
                        format: date-time
                        nullable: true
                        description: ISO-8601 timestamp of when the job finished executing.
                      exc-info:
                        type: string
                        nullable: true
                        description: Traceback information for failed jobs, or null otherwise.
                      func_name:
                        type: string
                        description: Legacy alias of `func-name`, kept for backward compatibility. Prefer `func-name`.
                      enqueued_at:
                        type: string
                        format: date-time
                        nullable: true
                        description: Legacy alias of `enqueued-at`, kept for backward compatibility. Prefer `enqueued-at`.
                      started_at:
                        type: string
                        format: date-time
                        nullable: true
                        description: Legacy alias of `started-at`, kept for backward compatibility. Prefer `started-at`.
                      ended_at:
                        type: string
                        format: date-time
                        nullable: true
                        description: Legacy alias of `ended-at`, kept for backward compatibility. Prefer `ended-at`.
                      exc_info:
                        type: string
                        nullable: true
                        description: Legacy alias of `exc-info`, kept for backward compatibility. Prefer `exc-info`.
                  examples:
                    queued:
                      summary: Queued job
                      value:
                        status: QUEUED
                        message: "Scheduling job waiting to be processed."
                        result: null
                        func-name: "flexmeasures.data.services.scheduling.create_schedule"
                        origin: scheduling
                        enqueued-at: "2026-04-28T10:00:00+00:00"
                        started-at: null
                        ended-at: null
                        exc-info: null
                        func_name: "flexmeasures.data.services.scheduling.create_schedule"
                        enqueued_at: "2026-04-28T10:00:00+00:00"
                        started_at: null
                        ended_at: null
                        exc_info: null
                    finished:
                      summary: Finished job
                      value:
                        status: FINISHED
                        message: "Scheduling job has finished."
                        result:
                          unresolved:
                            - asset: 42
                              soc-minima:
                                - datetime: "2024-01-01T10:00:00+00:00"
                                  violation: "260.0 kWh"
                                - datetime: "2024-01-01T10:15:00+00:00"
                                  violation: "180.0 kWh"
                          resolved: []
                          outputs:
                            - sensor: 5
                              num-computed-beliefs: 96
                              num-recorded-beliefs: 96
                          num-beliefs: 96
                        func-name: "flexmeasures.data.services.scheduling.create_schedule"
                        origin: scheduling
                        enqueued-at: "2026-04-28T10:00:00+00:00"
                        started-at: "2026-04-28T10:00:01+00:00"
                        ended-at: "2026-04-28T10:00:05+00:00"
                        exc-info: null
                    failed:
                      summary: Failed job
                      value:
                        status: FAILED
                        message: "Scheduling job failed with ValueError: ..."
                        result: null
                        func-name: "flexmeasures.data.services.scheduling.create_schedule"
                        origin: scheduling
                        enqueued-at: "2026-04-28T10:00:00+00:00"
                        started-at: "2026-04-28T10:00:01+00:00"
                        ended-at: "2026-04-28T10:00:02+00:00"
                        exc-info: "Traceback (most recent call last): ..."
            202:
              description: Job is still queued, scheduled, deferred, or running.
            422:
              description: Job has failed.
            404:
              description: NOT_FOUND
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            503:
              description: SERVICE_UNAVAILABLE
          tags:
            - Jobs
        """
        connection = current_app.redis_connection

        try:
            connection.ping()
            job = Job.fetch(job_id, connection=connection)
            check_job_read_access(job)
        except NoSuchJobError:
            return (
                dict(
                    status="ERROR",
                    message=f"Job {job_id} not found.",
                ),
                404,
            )
        except RedisConnectionError:
            return _job_queue_unavailable_response()

        try:
            job_status = job.get_status()
            status_name = (
                job_status.name
                if isinstance(job_status, JobStatus)
                else str(job_status).upper()
            )

            # job.return_value is None when the job has not finished successfully
            result = job.return_value()
        except RedisConnectionError:
            return _job_queue_unavailable_response()
        except Exception:  # noqa: BLE001
            result = None

        response = dict(
            status=status_name,
            message=job_status_description(job),
            result=result,
            origin=job.origin,
        )
        response["func-name"] = job.func_name
        response["enqueued-at"] = _isoformat_or_none(job.enqueued_at)
        response["started-at"] = _isoformat_or_none(job.started_at)
        response["ended-at"] = _isoformat_or_none(job.ended_at)
        response["exc-info"] = failed_job_exc_info(job)
        response["func_name"] = response["func-name"]
        response["enqueued_at"] = response["enqueued-at"]
        response["started_at"] = response["started-at"]
        response["ended_at"] = response["ended-at"]
        response["exc_info"] = response["exc-info"]

        if status_name == JobStatus.FAILED.name:
            status_code = 422
        elif status_name == JobStatus.FINISHED.name:
            status_code = 200
        else:
            status_code = 202

        return response, status_code

    @route("/<uuid>/rerun", methods=["POST"])
    # Authenticate first, so that a refused request does not draw on any trigger budget.
    @auth_required()
    @limit_triggers()
    @use_kwargs({"job_id": fields.Str(data_key="uuid", required=True)}, location="path")
    @as_json
    def rerun_job(self, job_id: str, **kwargs):
        """
        .. :quickref: Jobs; Re-run a failed background job

        ---
        post:
          summary: Re-run a failed background job
          description: |
            Queue a failed forecasting, scheduling, reporting or ingestion job again.

            The job keeps its UUID, so it stays listed under its assets and sensors,
            and the jobs waiting on it stay attached.
            It runs with the same parameters as before.

            Only failed jobs can be re-run.
            The permission needed follows the type of job, as when triggering one:
            ``trigger-schedules`` for a schedule, ``trigger-forecasts`` on the sensor for a forecast,
            ``trigger-reports`` on the asset of each output sensor for a report,
            and ``post-data`` on the sensor for a sensor data upload.
            A report also needs read access to its input sensors, and the right to record data on its output sensors.
            A job of an automation defined by a plugin needs ``manage-automations`` on the automation's asset, whichever queue it runs on.

            Re-running a job counts against the trigger rate limit.
          security:
            - ApiKeyAuth: []
          parameters:
            - in: path
              name: uuid
              required: true
              description: UUID of the failed background job.
              example: b3d26a8a-7a43-4a9f-93e1-fc2a869ea97b
              schema:
                type: string
          responses:
            202:
              description: The job was queued again.
              content:
                application/json:
                  examples:
                    requeued:
                      summary: Job queued again
                      value:
                        status: ACCEPTED
                        message: "Job b3d26a8a-7a43-4a9f-93e1-fc2a869ea97b has been queued again."
                        job: b3d26a8a-7a43-4a9f-93e1-fc2a869ea97b
                        job-url: /api/v3_0/jobs/b3d26a8a-7a43-4a9f-93e1-fc2a869ea97b
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            404:
              description: NOT_FOUND
            409:
              description: The job has not failed, so it cannot be re-run.
            422:
              description: The job cannot be re-run from the API, for example because it names no asset or sensor.
            503:
              description: SERVICE_UNAVAILABLE
          tags:
            - Jobs
        """
        connection = current_app.redis_connection
        try:
            connection.ping()
            job = Job.fetch(job_id, connection=connection)
        except NoSuchJobError:
            return dict(status="ERROR", message=f"Job {job_id} not found."), 404
        except RedisConnectionError:
            return _job_queue_unavailable_response()

        # Without read access, the caller may not learn anything more about the job.
        read_context = _job_read_context(job)
        if read_context is not None:
            check_access(read_context, "read")
        try:
            asset = check_job_rerun_access(job)
            rerun_failed_job(job)
        except JobNotRerunnable as exc:
            return dict(status="UNPROCESSABLE_ENTITY", message=str(exc)), 422
        except JobNotFailed as exc:
            return dict(status="CONFLICT", message=str(exc)), 409
        except RedisConnectionError:
            return _job_queue_unavailable_response()

        AssetAuditLog.add_record(asset, f"Re-ran failed {job.origin} job {job.id}.")
        db.session.commit()
        return request_accepted_for_processing(
            job.id, message=f"Job {job.id} has been queued again."
        )
