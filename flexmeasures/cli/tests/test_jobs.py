from __future__ import annotations

import os
import sys
import time
from typing import Callable

import pytest
from rq import SimpleWorker
from sqlalchemy import text

from flexmeasures.data import db
from flexmeasures.tests.utils import math_sqrt_error_message


@pytest.fixture
def clean_job_redis(app):
    app.redis_connection.flushdb()
    yield
    app.redis_connection.flushdb()


def test_inspect_job_returns_job_status_table(app, clean_job_redis):
    from flexmeasures.cli.jobs import fm_jobs

    runner = app.test_cli_runner()

    with app.app_context():
        job = app.queues["scheduling"].enqueue(sum, [1, 2])

    result = runner.invoke(fm_jobs, ["inspect-job", "--job", job.id])
    assert result.exit_code == 0, result.output

    # Check that tabular output contains the expected job information
    output = result.output
    assert (
        "Field" in output and "Value" in output
    ), f"Expected table header with 'Field' and 'Value', got: {output}"
    assert "Status       QUEUED" in output
    assert "Scheduling job waiting to be processed." in output
    assert "builtins.sum" in output, f"Expected function name in output, got: {output}"
    assert "scheduling" in output, f"Expected queue name in output, got: {output}"
    assert "Message" in output, f"Expected 'Message' field in output, got: {output}"


def test_inspect_failed_job_uses_rq_result_exception_info(app, clean_job_redis):
    from flexmeasures.cli.jobs import fm_jobs

    runner = app.test_cli_runner()

    with app.app_context():
        queue = app.queues["scheduling"]
        job = queue.enqueue("math.sqrt", -1)
        worker = SimpleWorker([queue], connection=queue.connection)
        worker.perform_job(job, queue)

        # Simulate a plain RQ failure without FlexMeasures' exception handler metadata.
        job.meta.pop("exception", None)
        job.save_meta()

    result = runner.invoke(fm_jobs, ["inspect-job", "--job", job.id])
    assert result.exit_code == 0, result.output

    output = result.output
    message = math_sqrt_error_message()
    assert "Status       FAILED" in output
    assert f"Scheduling job failed with ValueError: {message}." in output
    assert "Exception Info:" in output
    assert f"ValueError: {message}" in output
    assert "does not state why it failed" not in output


def test_inspect_job_error_when_job_not_found(app):
    from flexmeasures.cli.jobs import fm_jobs

    runner = app.test_cli_runner()
    result = runner.invoke(
        fm_jobs,
        ["inspect-job", "--job", "00000000-0000-0000-0000-000000000000"],
    )
    assert result.exit_code != 0
    assert "not found" in result.output.lower()


CALLS: list[str] = []


def record_call() -> int:
    """Record that this function ran, and return how often it ran so far.

    Used to count how often a job's function is performed.
    """
    CALLS.append("called")
    return len(CALLS)


@pytest.fixture
def clean_call_record():
    CALLS.clear()
    yield
    CALLS.clear()


def test_run_job_performs_the_job_exactly_once(app, clean_job_redis, clean_call_record):
    """The job's function should run once, and its result should be reported."""
    from flexmeasures.cli.jobs import fm_jobs

    runner = app.test_cli_runner()

    with app.app_context():
        job = app.queues["scheduling"].enqueue(record_call)

    result = runner.invoke(fm_jobs, ["run-job", "--job", job.id])
    assert result.exit_code == 0, result.output

    assert CALLS == ["called"], f"Job function ran {len(CALLS)} time(s)."
    assert f"Job {job.id} finished with: 1" in result.output


def test_run_job_with_direct_run_calls_the_function_and_leaves_the_job_as_it_was(
    app, clean_job_redis, clean_call_record
):
    """With --direct-run, the job's function runs once in this process, and the job itself stays queued."""
    from flexmeasures.cli.jobs import fm_jobs
    from rq.job import Job

    runner = app.test_cli_runner()

    with app.app_context():
        job = app.queues["scheduling"].enqueue(record_call)

    result = runner.invoke(fm_jobs, ["run-job", "--job", job.id, "--direct-run"])
    assert result.exit_code == 0, result.output

    assert CALLS == ["called"], f"Job function ran {len(CALLS)} time(s)."
    assert f"Job {job.id} finished (direct run" in result.output
    assert "with: 1" in result.output
    with app.app_context():
        job = Job.fetch(job.id, connection=app.redis_connection)
        assert job.get_status() == "queued"
        assert job.id in app.queues["scheduling"].job_ids


def fail_on_purpose():
    """Fail, as a job function whose failure is being debugged."""
    raise ValueError("Failing on purpose.")


def return_own_job_id() -> str | None:
    """Return the ID of the job performing this function, if any, as an automation's job looks up its own job."""
    from rq import get_current_job

    job = get_current_job()
    return job.id if job is not None else None


def test_run_job_with_direct_run_raises_and_leaves_a_failing_job_and_its_dependent_as_they_were(
    app, clean_job_redis
):
    """With --direct-run, a failing job's error is raised in the terminal, while neither the job nor the job depending on it is failed."""
    from flexmeasures.cli.jobs import fm_jobs
    from rq.job import Job

    runner = app.test_cli_runner()

    with app.app_context():
        queue = app.queues["scheduling"]
        job = queue.enqueue(fail_on_purpose)
        dependent = queue.enqueue(record_call, depends_on=job)
        assert dependent.get_status() == "deferred"

    with pytest.raises(ValueError, match="Failing on purpose."):
        runner.invoke(fm_jobs, ["run-job", "--job", job.id, "--direct-run"])

    with app.app_context():
        job = Job.fetch(job.id, connection=app.redis_connection)
        dependent = Job.fetch(dependent.id, connection=app.redis_connection)
        assert job.get_status() == "queued"
        assert job.id in queue.job_ids
        assert "exception" not in job.meta
        assert job.latest_result() is None
        assert dependent.get_status() == "deferred"
        assert job.id not in queue.failed_job_registry
        assert dependent.id not in queue.failed_job_registry


def test_run_job_with_direct_run_lets_the_function_find_its_own_job(
    app, clean_job_redis
):
    """With --direct-run, the job's function finds its own job, which is what holds an automation's job to the sensors it was cleared for."""
    from flexmeasures.cli.jobs import fm_jobs

    runner = app.test_cli_runner()

    with app.app_context():
        job = app.queues["scheduling"].enqueue(return_own_job_id)

    result = runner.invoke(fm_jobs, ["run-job", "--job", job.id, "--direct-run"])
    assert result.exit_code == 0, result.output
    assert f"with: {job.id}" in result.output


def test_run_job_with_direct_run_keeps_the_job_expiring(
    app, clean_job_redis, clean_call_record
):
    """A direct run leaves a job that expires to expire, although RQ drops a job's expiry when it performs it."""
    from flexmeasures.cli.jobs import fm_jobs

    runner = app.test_cli_runner()

    with app.app_context():
        job = app.queues["scheduling"].enqueue(record_call, ttl=600)
        assert 0 < app.redis_connection.ttl(job.key) <= 600

    result = runner.invoke(fm_jobs, ["run-job", "--job", job.id, "--direct-run"])
    assert result.exit_code == 0, result.output
    assert CALLS == ["called"]
    with app.app_context():
        assert 0 < app.redis_connection.ttl(job.key) <= 600


def test_run_job_uses_the_queue_the_job_belongs_to(app, clean_job_redis):
    """A failing forecasting job should be handled by the forecasting queue's exception handler.

    That handler stores a dict in the job's meta, whereas the generic fallback handler stores a plain string.
    """
    from flexmeasures.cli.jobs import fm_jobs
    from rq.job import Job

    runner = app.test_cli_runner()

    with app.app_context():
        job = app.queues["forecasting"].enqueue("math.sqrt", -1)

    result = runner.invoke(fm_jobs, ["run-job", "--job", job.id])
    assert result.exit_code == 0, result.output

    with app.app_context():
        job = Job.fetch(job.id, connection=app.redis_connection)
        assert job.is_failed
        exception = job.meta["exception"]
        assert isinstance(
            exception, dict
        ), f"Expected the forecasting queue's exception handler to store a dict, got: {exception!r}"
        assert exception["type"] == "ValueError"
        assert job.id in app.queues["forecasting"].failed_job_registry.get_job_ids()


def test_run_job_errors_on_a_queue_flexmeasures_does_not_have(app, clean_job_redis):
    """A job on an unknown queue should lead to a clear CLI error, rather than a traceback."""
    from flexmeasures.cli.jobs import fm_jobs
    from rq import Queue

    runner = app.test_cli_runner()

    with app.app_context():
        job = Queue("some-other-queue", connection=app.redis_connection).enqueue(
            sum, [1, 2]
        )

    result = runner.invoke(fm_jobs, ["run-job", "--job", job.id])
    assert result.exit_code != 0
    assert "Unknown queue 'some-other-queue'." in result.output


def test_run_job_errors_on_a_missing_job(app, clean_job_redis):
    from flexmeasures.cli.jobs import fm_jobs

    runner = app.test_cli_runner()
    result = runner.invoke(
        fm_jobs, ["run-job", "--job", "00000000-0000-0000-0000-000000000000"]
    )
    assert result.exit_code != 0
    assert "not found" in result.output.lower()


def test_run_worker_handles_a_job_with_the_handler_of_its_own_queue(
    app, clean_job_redis, monkeypatch
):
    """A worker on several queues should handle a failing job with the exception handler of the job's queue (#2526).

    The forecasting queue's handler counts the job's failures in its meta, whereas the generic fallback handler does not.
    The forecasting queue comes second in the option, so taking the first queue's handler would fail this test, too.
    """
    from flexmeasures.cli import jobs as jobs_cli
    from rq.job import Job

    class BurstWorker(SimpleWorker):
        """Work in this process until the queues are empty, so that the command returns."""

        def work(self, **kwargs):
            return super().work(burst=True, with_scheduler=False)

    # The command uses SimpleWorker on macOS and the forking Worker elsewhere.
    monkeypatch.setattr(jobs_cli, "Worker", BurstWorker)
    monkeypatch.setattr(jobs_cli, "SimpleWorker", BurstWorker)

    with app.app_context():
        job = app.queues["forecasting"].enqueue("math.sqrt", -1)

    runner = app.test_cli_runner()
    result = runner.invoke(
        jobs_cli.fm_jobs, ["run-worker", "--queue", "scheduling|forecasting"]
    )
    assert result.exit_code == 0, result.output

    with app.app_context():
        job = Job.fetch(job.id, connection=app.redis_connection)
        assert job.is_failed
        assert (
            job.meta.get("failures") == 1
        ), f"Expected the forecasting queue's exception handler to count the failure, got meta: {job.meta!r}"


def test_handle_exception_by_queue_falls_back_and_passes_on_the_result(
    app, monkeypatch
):
    """A job from a queue without a handler of its own should get the generic handler.

    RQ stops calling further exception handlers when one returns False, so the result of the handler should be passed on.
    """
    from types import SimpleNamespace

    from flexmeasures.cli import jobs as jobs_cli

    calls = []

    def own_handler(job, exc_type, exc_value, traceback):
        calls.append(("own", job.origin))
        return False

    def generic_handler(job, exc_type, exc_value, traceback):
        calls.append(("generic", job.origin))

    monkeypatch.setitem(jobs_cli.QUEUE_EXCEPTION_HANDLERS, "scheduling", own_handler)
    monkeypatch.setattr(jobs_cli, "handle_worker_exception", generic_handler)

    error = ValueError("boom")
    stop = jobs_cli.handle_exception_by_queue(
        SimpleNamespace(origin="scheduling"), ValueError, error, None
    )
    go_on = jobs_cli.handle_exception_by_queue(
        SimpleNamespace(origin="reporting"), ValueError, error, None
    )

    assert calls == [("own", "scheduling"), ("generic", "reporting")]
    assert stop is False
    assert go_on is None


def test_handle_scheduling_exception_accepts_stack_summary(app, clean_job_redis):
    """RQ 2.x can pass a StackSummary instead of a traceback to the handler (#2897)."""
    from traceback import StackSummary, extract_stack

    from flexmeasures.data.services.scheduling import handle_scheduling_exception
    from rq.job import Job

    with app.app_context():
        queue = app.queues["scheduling"]
        job = queue.enqueue(sum, [1, 2])
        error = ValueError("boom")

        stack_summary: StackSummary = extract_stack()
        handle_scheduling_exception(job, ValueError, error, stack_summary)

        job = Job.fetch(job.id, connection=queue.connection)
        assert job.meta["exception"] == {"type": "ValueError", "message": "boom"}


def test_abandoned_scheduling_job_cleanup_uses_exception_handler(app, clean_job_redis):
    """Cleaning up an abandoned scheduling job must not stop the worker (#2897)."""
    from flexmeasures.cli import jobs as jobs_cli
    from rq.executions import Execution
    from rq.job import Job, JobStatus
    from rq.registry import StartedJobRegistry

    with app.app_context():
        queue = app.queues["scheduling"]
        job = queue.enqueue(sum, [1, 2])
        queue.remove(job)
        job.set_status(JobStatus.STARTED)
        registry = StartedJobRegistry(queue=queue)
        with queue.connection.pipeline() as pipeline:
            Execution.create(job, ttl=60, pipeline=pipeline)
            pipeline.execute()

        registry.cleanup(
            timestamp=time.time() + 3600,
            exception_handlers=[jobs_cli.handle_exception_by_queue],
        )

        job = Job.fetch(job.id, connection=queue.connection)
        assert job.is_failed
        assert job.meta["exception"]["type"] == "AbandonedJobError"
        assert job.id in queue.failed_job_registry
        assert job.id not in registry


def add_finished_jobs(
    queue,
    n: int,
    waiting_time: float,
    service_time: float,
    span: float,
) -> None:
    """Add n jobs to the queue's finished registry, spread over the last span seconds, each with the given waiting and service times."""
    from datetime import timedelta

    from rq.utils import now, utcformat

    end = now()
    for i in range(n):
        job = queue.enqueue(sum, [1, 2])
        queue.remove(job)
        ended_at = end - timedelta(seconds=span * i / n)
        started_at = ended_at - timedelta(seconds=service_time)
        enqueued_at = started_at - timedelta(seconds=waiting_time)
        queue.connection.hset(
            f"rq:job:{job.id}",
            mapping={
                "enqueued_at": utcformat(enqueued_at),
                "started_at": utcformat(started_at),
                "ended_at": utcformat(ended_at),
                "status": "finished",
            },
        )
        # As RQ does when a job ends: the registry is ordered by when jobs ended (plus their result TTL)
        queue.connection.zadd(
            queue.finished_job_registry.key,
            {job.id: int(ended_at.timestamp()) + 3600},
        )


def stats_rows(output: str, queue_name: str) -> list[list[str]]:
    """Return the rows of a queue in the tables printed by `flexmeasures jobs stats`: first its averages, then its snapshot."""
    rows = [line.split() for line in output.splitlines()]
    return [row for row in rows if row and row[0] == queue_name]


def test_jobs_stats_reports_a_burst_apart_from_the_utilisation(app, clean_job_redis):
    """A burst of queued jobs shows up as a backlog to clear, but does not count towards the utilisation, nor the average waiting time."""
    from flexmeasures.cli.jobs import fm_jobs

    n_finished, n_queued = 360, 20
    waiting_time, service_time = 3, 10
    with app.app_context():
        ingestion = app.queues["ingestion"]
        add_finished_jobs(
            ingestion, n_finished, waiting_time, service_time, span=50 * 60
        )
        for _ in range(n_queued):
            ingestion.enqueue(sum, [1, 2])
        # Two workers serve the ingestion queue, one of which also serves all other queues.
        SimpleWorker([ingestion], connection=ingestion.connection).register_birth()
        SimpleWorker(
            list(app.queues.values()), connection=ingestion.connection
        ).register_birth()

    result = app.test_cli_runner().invoke(fm_jobs, ["stats", "--window", "60"])
    assert result.exit_code == 0, result.output

    # The queued jobs did arrive within the window, so they count towards the arrival rate.
    arrival_rate = (n_finished + n_queued) / 3600
    busy_workers = arrival_rate * service_time
    utilisation = busy_workers / 2
    jobs_in_system = arrival_rate * (waiting_time + service_time)
    assert f"Overall: m=2, L={jobs_in_system:.2f}, ρ={utilisation:.0%}" in result.output

    averages, snapshot = stats_rows(result.output, "ingestion")
    assert averages == [
        "ingestion",
        f"{arrival_rate:.4f}",
        f"{waiting_time:.2f}",
        f"{service_time:.2f}",
        f"{waiting_time + service_time:.2f}",
        f"{busy_workers:.2f}",
    ]
    # Two workers work through the queued jobs in about half the time one would take.
    assert snapshot == [
        "ingestion",
        "2",
        str(n_queued),
        f"{n_queued * service_time / 2:.2f}",
    ]

    # Queues without recent jobs show no averages, and none of their jobs are queued.
    averages, snapshot = stats_rows(result.output, "forecasting")
    assert averages == ["forecasting", "0.0000", "—", "—", "—", "—"]
    assert snapshot == ["forecasting", "1", "0", "0.00"]


def test_jobs_stats_averages_over_the_whole_window(app, clean_job_redis):
    """The average waiting time covers all jobs that finished within the window, not just the most recent ones, such as those of a burst that was just cleared."""
    from flexmeasures.cli.jobs import fm_jobs

    with app.app_context():
        ingestion = app.queues["ingestion"]
        # 300 jobs over the last 50 minutes waited 1 s each, then a burst of 100 jobs in the last minute waited 9 s each
        add_finished_jobs(ingestion, 300, waiting_time=1, service_time=2, span=50 * 60)
        add_finished_jobs(ingestion, 100, waiting_time=9, service_time=2, span=60)

    result = app.test_cli_runner().invoke(fm_jobs, ["stats", "--window", "60"])
    assert result.exit_code == 0, result.output
    averages, _ = stats_rows(result.output, "ingestion")
    assert averages[2] == f"{(300 * 1 + 100 * 9) / 400:.2f}"


def count_round_trips(connection, monkeypatch) -> list[str]:
    """Record each round trip to Redis on this connection: a command sent on its own, or a pipeline of commands."""
    round_trips = []
    send_command = connection.execute_command
    make_pipeline = connection.pipeline

    def execute_command(*args, **kwargs):
        round_trips.append(str(args[0]))
        return send_command(*args, **kwargs)

    def pipeline(*args, **kwargs):
        pipe = make_pipeline(*args, **kwargs)
        execute = pipe.execute

        def execute_pipeline(*a, **kw):
            round_trips.append("pipeline")
            return execute(*a, **kw)

        pipe.execute = execute_pipeline
        return pipe

    monkeypatch.setattr(connection, "execute_command", execute_command)
    monkeypatch.setattr(connection, "pipeline", pipeline)
    return round_trips


def test_jobs_stats_reads_the_jobs_in_batches(app, clean_job_redis, monkeypatch):
    """On a busy queue, the jobs' timestamps are read from Redis in a few round trips, rather than one or two per job."""
    from flexmeasures.cli.jobs import fm_jobs

    n_finished = 1200
    with app.app_context():
        ingestion = app.queues["ingestion"]
        add_finished_jobs(
            ingestion, n_finished, waiting_time=1, service_time=2, span=50 * 60
        )
        round_trips = count_round_trips(ingestion.connection, monkeypatch)

    result = app.test_cli_runner().invoke(fm_jobs, ["stats", "--window", "60"])
    assert result.exit_code == 0, result.output
    averages, _ = stats_rows(result.output, "ingestion")
    assert averages[1:4] == [f"{n_finished / 3600:.4f}", "1.00", "2.00"]

    # Both scans read the finished jobs in batches of 500: 3 pipelines each
    assert round_trips.count("pipeline") == 6
    # The other round trips do not depend on the number of jobs (they look up workers and registries)
    assert not any(command in ("HGETALL", "HGET", "HMGET") for command in round_trips)
    assert len(round_trips) < n_finished / 10


def read_each_job(queue, cutoff) -> tuple[int, list[float], list[float]]:
    """
    Scan the queue's jobs as `flexmeasures jobs stats` does, but fetch each job on its own, as RQ does (one HGETALL per job).

    Returns the number of jobs that arrived since the cutoff, and the waiting and service times of the jobs that finished since then.
    """
    from rq.job import Job, NoSuchJobError

    from flexmeasures.cli.jobs import get_all_registries

    def fetch_each(job_ids):
        for job_id in reversed(job_ids):
            try:
                yield Job.fetch(job_id, connection=queue.connection)
            except NoSuchJobError:
                continue

    recent = 0
    for registry in get_all_registries(queue):
        for job in fetch_each(registry.get_job_ids()):
            if job.enqueued_at is None:
                continue
            if job.enqueued_at < cutoff:
                break
            recent += 1
    waiting_times, service_times = [], []
    for job in fetch_each(queue.finished_job_registry.get_job_ids()):
        if job.started_at is None or job.ended_at is None:
            continue
        if job.ended_at < cutoff:
            break
        service_times.append((job.ended_at - job.started_at).total_seconds())
        if job.enqueued_at is not None and job.enqueued_at <= job.started_at:
            waiting_times.append((job.started_at - job.enqueued_at).total_seconds())
    return recent, waiting_times, service_times


def test_jobs_stats_batched_reads_give_the_averages_of_per_job_reads(
    app, clean_job_redis
):
    """
    The batched reads give the same arrival rate, waiting time and service time as reading each job on its own.

    The jobs span several batches, several registries and the cutoff,
    and include jobs RQ reads with care: one whose hash expired, one that never started, and one stored in RQ's old timestamp format.
    Reading each job on its own is done as RQ does, with `Job.fetch` (one HGETALL per job), so the timestamps are parsed as RQ parses them.
    """
    from datetime import timedelta

    from rq.job import Job
    from rq.utils import now

    from flexmeasures.cli.jobs import (
        JOB_TIMESTAMP_BATCH_SIZE,
        _estimate_arrival_rate_all_registries,
        _estimate_waiting_and_service_times,
    )

    window = 60
    with app.app_context():
        ingestion = app.queues["ingestion"]
        conn = ingestion.connection
        # Finished jobs over the last two hours (half of them before the window), then within it, spanning more than two batches
        add_finished_jobs(
            ingestion, 300, waiting_time=4, service_time=1.5, span=120 * 60
        )
        add_finished_jobs(
            ingestion, 1100, waiting_time=0.25, service_time=3.75, span=55 * 60
        )
        assert len(ingestion.finished_job_registry) > 2 * JOB_TIMESTAMP_BATCH_SIZE
        finished_ids = ingestion.finished_job_registry.get_job_ids()
        # One job's hash expired, while the registry still lists it
        conn.delete(Job.key_for(finished_ids[-3]))
        # One job never started
        conn.hset(Job.key_for(finished_ids[-5]), "started_at", "")
        # One job was stored in RQ's old timestamp format, without microseconds
        old_format = now() - timedelta(seconds=7)
        conn.hset(
            Job.key_for(finished_ids[-7]),
            mapping={
                "enqueued_at": (old_format - timedelta(seconds=5)).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
                "started_at": (old_format - timedelta(seconds=2)).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
                "ended_at": old_format.strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
        )
        # Jobs queued right now, in another registry
        for _ in range(30):
            ingestion.enqueue(sum, [1, 2])
        cutoff = now() - timedelta(minutes=window)

        # The arrival rate and the averages, reading each job on its own
        recent, waiting_times, service_times = read_each_job(ingestion, cutoff)

        assert _estimate_arrival_rate_all_registries(
            ingestion, cutoff, window
        ) == recent / (window * 60)
        assert _estimate_waiting_and_service_times(ingestion, cutoff) == (
            sum(waiting_times) / len(waiting_times),
            sum(service_times) / len(service_times),
        )
        # The cutoff splits the older jobs, and leaves out the jobs that expired or never started
        assert 1100 + 30 - 1 < recent < 1400 + 30 - 1
        assert 1100 - 2 < len(service_times) < 1400 - 2


def test_jobs_stats_reads_the_timestamps_rq_stores(app, clean_job_redis):
    """The batched reads return the very bytes RQ stored for a job, and parse them into the datetimes RQ restores from them."""
    from rq.job import Job

    from flexmeasures.cli.jobs import _read_job_timestamps

    fields = ("enqueued_at", "started_at", "ended_at")
    with app.app_context():
        ingestion = app.queues["ingestion"]
        conn = ingestion.connection
        job = ingestion.enqueue(sum, [1, 2])
        SimpleWorker([ingestion], connection=conn).work(burst=True)
        stored = conn.hgetall(Job.key_for(job.id))
        assert conn.hmget(Job.key_for(job.id), fields) == [
            stored[field.encode()] for field in fields
        ]

        restored = Job.fetch(job.id, connection=conn)
        assert list(_read_job_timestamps(conn, [job.id], fields)) == [
            (restored.enqueued_at, restored.started_at, restored.ended_at)
        ]
        assert restored.ended_at is not None and restored.ended_at.tzinfo is not None


def test_jobs_stats_says_when_no_worker_serves_queued_jobs(app, clean_job_redis):
    """Jobs queued on a queue that no worker listens to cannot be cleared."""
    from flexmeasures.cli.jobs import fm_jobs

    with app.app_context():
        scheduling = app.queues["scheduling"]
        add_finished_jobs(scheduling, 10, waiting_time=1, service_time=2, span=60)
        scheduling.enqueue(sum, [1, 2])

    result = app.test_cli_runner().invoke(fm_jobs, ["stats"])
    assert result.exit_code == 0, result.output
    assert "Overall: m=0" in result.output
    _, snapshot = stats_rows(result.output, "scheduling")
    assert snapshot == ["scheduling", "0", "1", "no", "workers"]


def test_check_source_references(app, db, clean_job_redis, monkeypatch):
    """Waiting jobs referring to a data source that does not exist, or that a database upgrade will merge, are listed; other jobs are not."""
    from datetime import timedelta

    from flexmeasures.cli import jobs as jobs_cli
    from flexmeasures.data.services.data_sources import get_or_create_source

    runner = app.test_cli_runner()

    with app.app_context():
        existing_id = get_or_create_source(
            "test-referenced-source", source_type="scheduler"
        ).id
        db.session.commit()
        missing_id = existing_id + 1000

        def flex_context(source_ids: list[int]) -> dict:
            return {"consumption-price": {"sensor": 1, "sources": source_ids}}

        queue = app.queues["scheduling"]
        job_missing = queue.enqueue(print, flex_context=flex_context([missing_id]))
        job_existing = queue.enqueue_in(
            timedelta(hours=1), print, flex_context=flex_context([existing_id])
        )
        job_without_sources = queue.enqueue(print, flex_context={})

    result = runner.invoke(jobs_cli.fm_jobs, ["check-source-references"])
    assert result.exit_code == 0, result.output
    assert job_missing.id in result.output
    assert "does not exist" in result.output
    assert job_existing.id not in result.output
    assert job_without_sources.id not in result.output

    # Before a database upgrade merges duplicates, a reference to a duplicate is listed, too.
    monkeypatch.setattr(jobs_cli, "find_duplicate_sources", lambda: {existing_id: 1})
    result = runner.invoke(jobs_cli.fm_jobs, ["check-source-references"])
    assert result.exit_code == 0, result.output
    assert job_existing.id in result.output
    assert "will be merged into data source 1" in result.output
    assert job_without_sources.id not in result.output


def test_check_source_references_reports_reporting_jobs(
    app, db, clean_job_redis, monkeypatch
):
    """Report jobs pass their source ID directly, and fail if that source is merged or missing."""
    from flexmeasures.cli import jobs as jobs_cli
    from flexmeasures.data.services.data_sources import get_or_create_source
    from flexmeasures.data.services.reporting import run_report_job

    runner = app.test_cli_runner()
    with app.app_context():
        source_id = get_or_create_source(
            "test-report-job-source", source_type="reporter"
        ).id
        db.session.commit()
        missing_id = source_id + 1000
        queue = app.queues["reporting"]
        missing_job = queue.enqueue(
            run_report_job, data_source_id=missing_id, parameters={}
        )
        merging_job = queue.enqueue(
            run_report_job, data_source_id=source_id, parameters={}
        )

    monkeypatch.setattr(jobs_cli, "find_duplicate_sources", lambda: {source_id: 1})
    result = runner.invoke(jobs_cli.fm_jobs, ["check-source-references"])
    assert result.exit_code == 0, result.output
    assert missing_job.id in result.output
    assert "does not exist" in result.output
    assert merging_job.id in result.output
    assert "will be merged into data source 1" in result.output


# The worker forks only where it uses RQ's Worker, which is not on macOS (see `run_worker`) nor on Windows, which cannot fork.
requires_forking_worker = pytest.mark.skipif(
    not hasattr(os, "fork") or sys.platform == "darwin",
    reason="The worker does not fork job processes on this platform.",
)


def run_in_forked_process(work: Callable[[], str]) -> str:
    """Run work in a forked process, as RQ's Worker does with each job, and return what it reports.

    The forked process reports an exception as its type and message, so the test can show it.
    """
    read_end, write_end = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            os.close(read_end)
            try:
                outcome = work()
            except Exception as exc:
                outcome = f"{type(exc).__name__}: {exc}"
            os.write(write_end, outcome.encode("utf-8"))
        finally:
            # Leave without cleaning up, like a job's process, and without running pytest's teardown here.
            os._exit(0)
    os.close(write_end)
    os.waitpid(pid, 0)
    with os.fdopen(read_end, "rb") as reader:
        return reader.read().decode("utf-8")


def query_backend_and_leave_transaction_open() -> str:
    """Return the ID of the Postgres session serving this process, leaving the transaction this query began open."""
    return str(db.session.execute(text("SELECT pg_backend_pid()")).scalar())


def assert_jobs_used_their_own_sessions(first_job: str, second_job: str):
    """Each job should have reported the ID of its own Postgres session, rather than an error."""
    assert first_job.isdigit(), first_job
    assert second_job.isdigit(), second_job
    assert first_job != second_job, "Both jobs used the same Postgres session."


@requires_forking_worker
def test_forked_jobs_do_not_inherit_the_workers_session(app):
    """A job should not continue the worker's session, nor a transaction an earlier job left open (#2806).

    At startup, the worker uses the database, and its session can keep the connection it used.
    """
    from flexmeasures.cli.jobs import release_database_connections_before_forking

    with app.app_context():
        db.session.execute(text("SELECT 1"))
        release_database_connections_before_forking()
        first_job = run_in_forked_process(query_backend_and_leave_transaction_open)
        second_job = run_in_forked_process(query_backend_and_leave_transaction_open)

    assert_jobs_used_their_own_sessions(first_job, second_job)


@requires_forking_worker
def test_forked_jobs_do_not_inherit_connections_the_worker_opens_later(app):
    """A job should not use a connection the worker pooled after it started (#2806)."""
    from flexmeasures.cli.jobs import release_database_connections_before_forking

    with app.app_context():
        release_database_connections_before_forking()
        db.session.execute(text("SELECT 1"))
        db.session.commit()
        first_job = run_in_forked_process(query_backend_and_leave_transaction_open)
        second_job = run_in_forked_process(query_backend_and_leave_transaction_open)

    assert_jobs_used_their_own_sessions(first_job, second_job)
