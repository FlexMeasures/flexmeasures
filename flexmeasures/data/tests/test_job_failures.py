"""Every queue stores why a job failed in the same shape, and every reader renders it the same way."""

import pytest
from rq.job import Job, JobStatus

from flexmeasures.data.services.utils import failed_job_reason, job_status_description
from flexmeasures.tests.utils import math_sqrt_error_message
from flexmeasures.utils.job_utils import work_on_rq


@pytest.mark.parametrize(
    "queue_name", ["scheduling", "forecasting", "reporting", "ingestion"]
)
def test_a_failed_job_says_why_on_every_queue(app, clean_redis, queue_name):
    """A job failing on any queue, with that queue's own exception handler, reads as the exception's type and message.

    Before every queue stored the same summary, a forecasting job read ``dict: {...}``,
    a report or plugin automation read ``str: ...``, and a schedule stored the exception itself.
    """
    from flexmeasures.cli.jobs import get_exception_handler

    queue = app.queues[queue_name]
    message = math_sqrt_error_message()
    try:
        job = queue.enqueue("math.sqrt", -1)
        work_on_rq(queue, exc_handler=get_exception_handler(queue_name), job=job)

        fetched = Job.fetch(job.id, connection=queue.connection)
        assert fetched.is_failed
        assert fetched.meta["exception"] == {
            "type": "ValueError",
            "message": message,
        }
        assert failed_job_reason(fetched) == f"ValueError: {message}"
        assert job_status_description(fetched).endswith(
            f"job failed with ValueError: {message}."
        )
    finally:
        # Leave no failed job behind, which clean_redis cannot fetch again on the next run.
        app.redis_connection.flushdb()


@pytest.mark.parametrize(
    "statuses, awaited, status_name",
    [
        ([JobStatus.QUEUED, JobStatus.QUEUED], 0, "queued"),
        ([JobStatus.FINISHED, JobStatus.QUEUED], 1, "queued"),
        ([JobStatus.FAILED, JobStatus.STARTED], 1, "started"),
        ([JobStatus.FINISHED, JobStatus.FAILED], 1, "failed"),
    ],
)
def test_a_deferred_job_names_a_job_it_still_waits_for(
    app, clean_redis, statuses, awaited, status_name
):
    """A job waiting for several others, such as the one wrapping up a forecast over several cycles, does not name a finished one."""
    queue = app.queues["forecasting"]
    try:
        dependencies = [queue.enqueue("math.sqrt", 1) for _ in statuses]
        job = queue.enqueue("math.sqrt", 1, depends_on=dependencies)
        for dependency, status in zip(dependencies, statuses):
            dependency.set_status(status)

        fetched = Job.fetch(job.id, connection=queue.connection)
        assert job_status_description(fetched) == (
            f'Forecasting job waiting for {status_name} job "{dependencies[awaited].id}" to be processed.'
        )

        # Once the jobs it waits for have expired, there is none to name
        for dependency in dependencies:
            dependency.delete(delete_dependents=False)
        fetched = Job.fetch(job.id, connection=queue.connection)
        assert (
            job_status_description(fetched)
            == "Forecasting job waiting for unknown job to be processed."
        )
    finally:
        app.redis_connection.flushdb()
