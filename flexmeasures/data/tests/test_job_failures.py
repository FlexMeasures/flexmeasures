"""What a job's status description says to whoever polls it."""

import pytest
from rq.job import Job, JobStatus

from flexmeasures.data.services.utils import job_status_description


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
