"""Tests for the retry settings of an automation: retrying its failed jobs, and how often and how far apart its dispatch is retried."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import psycopg
import pytest
from rq import SimpleWorker
from rq.job import Job, JobStatus
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from flexmeasures.cli.tests.utils import to_flags
from flexmeasures.data.models.automations import (
    Automation,
    AutomationRun,
    AutomationRunJob,
)

DUE_AT = datetime(2026, 8, 5, 1, 0, tzinfo=timezone.utc)


@pytest.fixture(scope="function")
def clean_redis(app):
    app.redis_connection.flushdb()
    yield
    app.redis_connection.flushdb()


def _add_forecast_automation(app, db, sensor, freeze_server_now, **retry_flags):
    """Create a daily forecast automation through the CLI, which is due at DUE_AT."""
    from flexmeasures.cli.data_add import add_automation

    freeze_server_now(DUE_AT - timedelta(minutes=2))
    result = app.test_cli_runner().invoke(
        add_automation,
        to_flags(
            {
                "asset": sensor.generic_asset_id,
                "name": "Retried forecasts",
                "cron": "0 1 * * *",
                "timezone": "UTC",
                "sensor": sensor.id,
                # Two cycles, and a wrap-up job waiting for both.
                "duration": "PT2H",
                "forecast-frequency": "PT1H",
                "max-forecast-horizon": "PT2H",
                "retrain-frequency": "PT1H",
                **retry_flags,
            }
        ),
    )
    assert result.exit_code == 0, result.output
    freeze_server_now(DUE_AT)
    return db.session.scalars(select(Automation)).one()


@pytest.fixture()
def retried_forecast_automation(
    app, fresh_db, clean_redis, setup_fresh_test_forecast_data, freeze_server_now
):
    """A forecast automation which retries a failed job once, 10 minutes after it failed."""
    return _add_forecast_automation(
        app,
        fresh_db,
        setup_fresh_test_forecast_data["solar-sensor"],
        freeze_server_now,
        **{"max-job-retries": 1, "job-retry-delay": "PT10M"},
    )


def _run_automations(app, exit_code: int = 0) -> str:
    from flexmeasures.cli.jobs import run_automations

    result = app.test_cli_runner().invoke(run_automations)
    assert result.exit_code == exit_code, result.output
    return result.output


def _perform(app, intent: AutomationRunJob) -> None:
    queue = app.queues[intent.queue]
    worker = SimpleWorker([queue], connection=queue.connection)
    worker.execute_job(queue.fetch_job(intent.rq_job_id), queue)


def _rq_status(app, intent: AutomationRunJob) -> str:
    queue = app.queues[intent.queue]
    return queue.fetch_job(intent.rq_job_id).get_status(refresh=True)


def _intents(run: AutomationRun) -> dict[str, AutomationRunJob]:
    return {intent.logical_job_key: intent for intent in run.job_intents}


@pytest.fixture()
def first_cycle_fails_once(mocker):
    """Make the first forecast cycle that runs fail, as on a passing error, and every later one succeed."""
    from flexmeasures.data.models.forecasting.pipelines.train_predict import (
        TrainPredictPipeline,
    )

    original = TrainPredictPipeline.run_cycle
    calls = {"n": 0}

    def run_cycle(self, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("weather API timed out")
        return original(self, *args, **kwargs)

    mocker.patch.object(TrainPredictPipeline, "run_cycle", run_cycle)
    return calls


def test_a_failed_job_is_retried_after_its_delay_and_the_run_succeeds(
    app,
    fresh_db,
    retried_forecast_automation,
    first_cycle_fails_once,
    freeze_server_now,
):
    """A cycle that failed on a passing error is queued again once its delay passed, and the run ends as succeeded.

    Until then, the run counts as running, so nothing treats it as failed.
    Only the failed cycle runs again; the cycle that succeeded is left alone, and the wrap-up job runs once both did.
    """
    _run_automations(app)
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    jobs = _intents(run)
    first_cycle, second_cycle = sorted(key for key in jobs if key.startswith("cycle"))

    _perform(app, jobs[first_cycle])
    _perform(app, jobs[second_cycle])
    fresh_db.session.refresh(run)
    assert jobs[first_cycle].status == "failed"
    assert jobs[first_cycle].last_error_type == "ConnectionError"
    assert jobs[first_cycle].retry_due_at == DUE_AT + timedelta(minutes=10)
    assert jobs[second_cycle].status == "succeeded"
    assert run.execution_state == "running"
    assert run.execution_completed_at is None

    # The delay has not passed yet.
    freeze_server_now(DUE_AT + timedelta(minutes=9))
    _run_automations(app)
    fresh_db.session.refresh(jobs[first_cycle])
    assert jobs[first_cycle].status == "failed"
    assert jobs[first_cycle].retry_count == 0

    freeze_server_now(DUE_AT + timedelta(minutes=10))
    output = _run_automations(app)
    assert "failed jobs are retried" in output
    fresh_db.session.refresh(jobs[first_cycle])
    assert jobs[first_cycle].status == "queued"
    assert jobs[first_cycle].retry_count == 1
    assert jobs[first_cycle].retry_due_at is None
    assert _rq_status(app, jobs[first_cycle]) == "queued"
    assert _rq_status(app, jobs["wrap-up"]) == "deferred"

    _perform(app, jobs[first_cycle])
    # RQ queues the wrap-up job once the last cycle it waits for succeeded.
    assert _rq_status(app, jobs["wrap-up"]) == "queued"
    _perform(app, jobs["wrap-up"])

    fresh_db.session.refresh(run)
    assert {key: job.status for key, job in jobs.items()} == {
        key: "succeeded" for key in jobs
    }
    assert jobs[first_cycle].retry_count == 1
    assert jobs[second_cycle].retry_count == 0
    assert run.execution_state == "succeeded"
    assert run.execution_completed_at is not None
    # Each job keeps its own error, which the run no longer reports, as the retry made up for it.
    assert run.last_error_type is None
    assert jobs[first_cycle].last_error_type == "ConnectionError"
    assert first_cycle_fails_once["n"] == 3


def test_a_job_is_not_retried_by_default(
    app,
    fresh_db,
    clean_redis,
    setup_fresh_test_forecast_data,
    first_cycle_fails_once,
    freeze_server_now,
):
    """An automation that sets no retries fails its run on the first failed job, as before retries existed."""
    _add_forecast_automation(
        app, fresh_db, setup_fresh_test_forecast_data["solar-sensor"], freeze_server_now
    )
    _run_automations(app)
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    jobs = _intents(run)
    first_cycle = sorted(key for key in jobs if key.startswith("cycle"))[0]

    _perform(app, jobs[first_cycle])

    fresh_db.session.refresh(run)
    assert jobs[first_cycle].status == "failed"
    assert jobs[first_cycle].retry_due_at is None
    assert run.execution_state == "failed"


def test_a_job_that_fails_again_after_its_last_retry_fails_the_run(
    app, fresh_db, retried_forecast_automation, freeze_server_now, mocker
):
    """A job that used up its retries fails its run, which is then over, like any failed run."""
    from flexmeasures.data.models.forecasting.pipelines.train_predict import (
        TrainPredictPipeline,
    )

    mocker.patch.object(
        TrainPredictPipeline,
        "run_cycle",
        side_effect=ConnectionError("weather API timed out"),
    )
    _run_automations(app)
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    jobs = _intents(run)
    cycles = sorted(key for key in jobs if key.startswith("cycle"))
    for key in cycles:
        _perform(app, jobs[key])
    freeze_server_now(DUE_AT + timedelta(minutes=10))
    _run_automations(app)
    for key in cycles:
        fresh_db.session.refresh(jobs[key])
        assert jobs[key].retry_count == 1
        _perform(app, jobs[key])

    fresh_db.session.refresh(run)
    assert run.execution_state == "failed"
    assert run.execution_completed_at is not None
    assert all(jobs[key].retry_due_at is None for key in cycles)


def test_retries_stop_once_the_next_run_is_due(
    app, fresh_db, retried_forecast_automation, first_cycle_fails_once, mocker
):
    """A job still waiting for its retry when the automation's next run is due is not retried, as that run computes the same results anew."""
    from flexmeasures.data.services.automations import retry_failed_automation_jobs

    notify = mocker.patch(
        "flexmeasures.data.services.automation_failure_hooks.notify_critical_automation_failure"
    )
    _run_automations(app)
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    jobs = _intents(run)
    first_cycle = sorted(key for key in jobs if key.startswith("cycle"))[0]
    _perform(app, jobs[first_cycle])
    fresh_db.session.refresh(run)
    assert run.execution_state == "running"
    notify.assert_not_called()
    # While the job waits for its retry, the automation's runs are not said to be failing.
    assert retried_forecast_automation.status != "runs-failing"

    # The automation runs daily, so its next run is due a day after this one.
    retry_failed_automation_jobs(DUE_AT + timedelta(days=1))

    fresh_db.session.refresh(run)
    assert jobs[first_cycle].status == "failed"
    assert jobs[first_cycle].retry_count == 0
    assert jobs[first_cycle].retry_due_at is None
    assert run.execution_state == "failed"
    assert run.execution_completed_at is not None
    # The run failed for good only now, which is when the critical-failure hooks hear of it,
    # and when the automation's status says its runs are failing.
    notify.assert_called_once_with(run, "execution")
    fresh_db.session.refresh(retried_forecast_automation)
    assert retried_forecast_automation.status == "runs-failing"


def test_retries_stop_once_the_automation_is_deactivated(
    app, fresh_db, retried_forecast_automation, first_cycle_fails_once
):
    """Deactivating an automation also stops retrying the failed jobs of its runs."""
    from flexmeasures.data.services.automations import retry_failed_automation_jobs

    _run_automations(app)
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    jobs = _intents(run)
    first_cycle = sorted(key for key in jobs if key.startswith("cycle"))[0]
    _perform(app, jobs[first_cycle])
    retried_forecast_automation.active = False
    fresh_db.session.commit()

    retry_failed_automation_jobs(DUE_AT + timedelta(minutes=10))

    fresh_db.session.refresh(run)
    assert jobs[first_cycle].retry_count == 0
    assert run.execution_state == "failed"


def _failed_rq_job(app, intent: AutomationRunJob, depends_on: Job | None = None) -> Job:
    """Put a job for this intent in Redis, listed as failed, as a worker or a failing job before it would leave it.

    A job that depends on another one is registered with RQ as its dependent, as a sequential schedule's jobs are.
    """
    queue = app.queues[intent.queue]
    job = Job.create(
        print,
        id=intent.rq_job_id,
        connection=queue.connection,
        origin=queue.name,
        depends_on=depends_on,
    )
    job.save()
    if depends_on is not None:
        job.register_dependency()
    job.set_status(JobStatus.FAILED)
    queue.failed_job_registry.add(job, ttl=3600, exc_string="failed")
    return job


def test_a_job_that_failed_for_an_earlier_one_runs_once_that_one_succeeded(
    app, fresh_db, retried_forecast_automation
):
    """In a chain, only the job that failed first is queued again; the jobs after it wait for it again, and run once it succeeded.

    A sequential schedule schedules each device against the devices before it, so a later device must not run before an earlier one is retried.
    RQ still knows that the later device depends on the earlier one, and queues it once that succeeded,
    so the retry must leave that to RQ, or the later device would be scheduled twice.
    """
    from flexmeasures.data.services.automations import (
        ensure_automation_run_job_intents,
        mark_automation_job_queued,
        record_automation_job_failed,
        retry_failed_automation_jobs,
        _record_automation_job_failure,
    )

    run = AutomationRun(
        automation=retried_forecast_automation,
        scheduled_at=DUE_AT,
        revision=retried_forecast_automation.revision,
        automation_type="scheduling",
        generator_id=retried_forecast_automation.generator_id,
        dispatch_state="queued",
        dispatch_completed_at=DUE_AT,
        execution_state="running",
        attempt_count=1,
        parameters={},
        plan={},
    )
    fresh_db.session.add(run)
    fresh_db.session.commit()
    specs = [
        {
            "logical_job_key": key,
            "rq_job_id": f"automation-run-{run.id}-{key}",
            "kind": "schedule-device",
            "queue": "scheduling",
            "depends_on": depends_on,
        }
        for key, depends_on in (("device-1", []), ("device-2", ["device-1"]))
    ]
    ensure_automation_run_job_intents(run.id, specs)
    for spec in specs:
        mark_automation_job_queued(run.id, spec["logical_job_key"], spec["rq_job_id"])
    jobs = _intents(run)
    first_device = _failed_rq_job(app, jobs["device-1"])
    _failed_rq_job(app, jobs["device-2"], depends_on=first_device)
    record_automation_job_failed(run.id, "device-1", RuntimeError("solver crashed"))
    _record_automation_job_failure(
        run.id,
        "device-2",
        "UpstreamSchedulingFailure",
        "device-1 failed",
        keeps_run_error=True,
    )

    # device-2 failed for device-1, so it has no delay of its own, but it waits for device-1 to be retried.
    retry_failed_automation_jobs(DUE_AT + timedelta(minutes=5))
    assert _rq_status(app, jobs["device-2"]) == "failed"
    assert jobs["device-2"].retry_count == 0

    retry_failed_automation_jobs(DUE_AT + timedelta(minutes=10))

    queue = app.queues["scheduling"]
    fresh_db.session.refresh(jobs["device-1"])
    fresh_db.session.refresh(jobs["device-2"])
    assert jobs["device-1"].retry_count == 1
    # device-2 never ran, so it keeps all of its own retries.
    assert jobs["device-2"].retry_count == 0
    assert _rq_status(app, jobs["device-1"]) == "queued"
    assert (
        _rq_status(app, jobs["device-2"]) == "deferred"
    ), "device-2 waits for device-1"
    assert queue.job_ids == [jobs["device-1"].rq_job_id]

    # A worker scheduling device-1 has RQ queue device-2, once.
    _perform(app, jobs["device-1"])
    assert _rq_status(app, jobs["device-2"]) == "queued"
    assert queue.job_ids.count(jobs["device-2"].rq_job_id) == 1
    assert jobs["device-2"].rq_job_id not in queue.failed_job_registry.get_job_ids()


def test_a_run_waiting_for_a_retry_is_not_reported_by_the_monitor(
    app, fresh_db, retried_forecast_automation, first_cycle_fails_once
):
    """The monitor reports neither a failed nor a stuck run while a failed job of it is still to be retried."""
    from flexmeasures.data.services.automation_monitoring import (
        get_unalerted_failed_automation_runs,
    )

    _run_automations(app)
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    jobs = _intents(run)
    _perform(app, jobs[sorted(key for key in jobs if key.startswith("cycle"))[0]])

    # The run has been executing for longer than the stuck threshold, but its retry, due 10 minutes in, is not overdue by as much yet.
    failed_runs = get_unalerted_failed_automation_runs(
        timedelta(minutes=30), now=DUE_AT + timedelta(minutes=35)
    )

    assert run.id not in {failed.run.id for failed in failed_runs}


def test_a_run_whose_retry_no_runner_queued_is_reported_as_stuck(
    app, fresh_db, retried_forecast_automation, first_cycle_fails_once
):
    """A run whose retry has been due for longer than the stuck threshold is reported as stuck, as no runner came to queue the retry."""
    from flexmeasures.data.services.automation_monitoring import (
        STUCK,
        get_unalerted_failed_automation_runs,
    )

    _run_automations(app)
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    jobs = _intents(run)
    _perform(app, jobs[sorted(key for key in jobs if key.startswith("cycle"))[0]])

    # The retry was due 10 minutes in, so 45 minutes in, it is 35 minutes overdue.
    failed_runs = get_unalerted_failed_automation_runs(
        timedelta(minutes=30), now=DUE_AT + timedelta(minutes=45)
    )

    assert {failed.run.id: failed.reason for failed in failed_runs} == {run.id: STUCK}


def test_two_runners_ticking_at_once_queue_a_retry_only_once(
    app, fresh_db, retried_forecast_automation, first_cycle_fails_once
):
    """A runner that finds a retry already claimed by another runner ticking at the same time leaves it alone.

    Both runners read the job as failed and due; the one that comes second must neither queue it again nor end the run's retries.
    """
    from sqlalchemy import update

    from flexmeasures.data.services.automations import _requeue_due_jobs

    _run_automations(app)
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    jobs = _intents(run)
    first_cycle = sorted(key for key in jobs if key.startswith("cycle"))[0]
    _perform(app, jobs[first_cycle])
    fresh_db.session.refresh(run)
    assert jobs[first_cycle].status == "failed"

    # The other runner queues the retry, after this runner read the job as still failed.
    with fresh_db.engine.begin() as connection:
        connection.execute(
            update(AutomationRunJob)
            .where(AutomationRunJob.id == jobs[first_cycle].id)
            .values(status="queued", retry_count=1, retry_due_at=None)
        )
    queue = app.queues[jobs[first_cycle].queue]
    queue.failed_job_registry.requeue(jobs[first_cycle].rq_job_id)
    # `_perform` leaves a job's ID in its queue, so count what this runner adds to it.
    n_listed = queue.job_ids.count(jobs[first_cycle].rq_job_id)

    n_requeued, end_reason = _requeue_due_jobs(run, DUE_AT + timedelta(minutes=10))
    fresh_db.session.commit()

    assert (n_requeued, end_reason) == (0, None)
    fresh_db.session.refresh(run)
    fresh_db.session.refresh(jobs[first_cycle])
    assert run.execution_state == "running"
    assert jobs[first_cycle].status == "queued"
    assert jobs[first_cycle].retry_count == 1
    assert queue.job_ids.count(jobs[first_cycle].rq_job_id) == n_listed


def test_a_tick_says_both_what_it_queued_again_and_why_retries_ended(
    app, fresh_db, retried_forecast_automation, freeze_server_now, mocker
):
    """A tick that queues one failed job again, and then cannot queue another, says both, as the run ends as failed."""
    from flexmeasures.data.models.forecasting.pipelines.train_predict import (
        TrainPredictPipeline,
    )

    mocker.patch.object(
        TrainPredictPipeline,
        "run_cycle",
        side_effect=ConnectionError("weather API timed out"),
    )
    _run_automations(app)
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    jobs = _intents(run)
    cycles = [job for job in run.job_intents if job.logical_job_key.startswith("cycle")]
    for job in cycles:
        _perform(app, job)
    # The job of the cycle retried last has left Redis since.
    app.queues[cycles[-1].queue].fetch_job(cycles[-1].rq_job_id).delete()

    freeze_server_now(DUE_AT + timedelta(minutes=10))
    output = _run_automations(app)

    assert "1 failed job queued again." in output
    assert f"Job {cycles[-1].rq_job_id} could not be retried" in output
    fresh_db.session.refresh(run)
    assert run.execution_state == "failed"
    assert jobs[cycles[0].logical_job_key].retry_count == 1


def test_retries_end_with_their_own_reason_when_the_recurrence_cannot_be_read(
    app, fresh_db, retried_forecast_automation, first_cycle_fails_once
):
    """An automation whose stored recurrence cannot be read ends its run's retries, without claiming that its next run is due."""
    from sqlalchemy import update

    from flexmeasures.data.services.automations import _job_retries_end_reason

    _run_automations(app)
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    jobs = _intents(run)
    _perform(app, jobs[sorted(key for key in jobs if key.startswith("cycle"))[0]])
    fresh_db.session.execute(
        update(Automation)
        .where(Automation.id == retried_forecast_automation.id)
        .values(cronstr="not a cron string")
    )
    fresh_db.session.commit()
    fresh_db.session.refresh(run)

    assert (
        _job_retries_end_reason(run, DUE_AT + timedelta(minutes=10))
        == "its automation's recurrence does not say when its next run is due"
    )


def test_an_automation_can_set_how_often_and_how_far_apart_its_dispatch_is_retried(
    app,
    fresh_db,
    clean_redis,
    setup_fresh_test_forecast_data,
    mocker,
    freeze_server_now,
):
    """A dispatch is retried as often as the automation says, and exactly its delay apart."""
    _add_forecast_automation(
        app,
        fresh_db,
        setup_fresh_test_forecast_data["solar-sensor"],
        freeze_server_now,
        **{"max-dispatch-attempts": 2, "dispatch-retry-delay": "PT15M"},
    )
    queue = app.queues["forecasting"]
    mocker.patch.object(
        queue, "enqueue_job", side_effect=RuntimeError("redis unavailable")
    )

    _run_automations(app, exit_code=1)
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    assert run.attempt_count == 1

    # The default retries the first failure straight away; this automation waits its delay.
    freeze_server_now(DUE_AT + timedelta(minutes=14))
    _run_automations(app)
    fresh_db.session.refresh(run)
    assert run.attempt_count == 1

    freeze_server_now(DUE_AT + timedelta(minutes=15))
    _run_automations(app, exit_code=1)
    fresh_db.session.refresh(run)
    assert run.attempt_count == 2

    # Two attempts are all it gets.
    freeze_server_now(DUE_AT + timedelta(hours=3))
    _run_automations(app)
    fresh_db.session.refresh(run)
    assert run.attempt_count == 2


def test_the_retry_settings_are_shown_and_edited_through_the_cli(
    app, fresh_db, retried_forecast_automation
):
    """`flexmeasures edit automation` changes a retry setting, and puts one back to its default with 'default'."""
    from flexmeasures.cli.data_edit import edit_automation
    from flexmeasures.cli.data_show import list_automations

    runner = app.test_cli_runner()
    result = runner.invoke(
        edit_automation,
        [
            "--id",
            str(retried_forecast_automation.id),
            "--max-job-retries",
            "3",
            "--job-retry-delay",
            "default",
            "--max-dispatch-attempts",
            "2",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "max job retries: 1 → 3" in result.output
    assert "job retry delay: PT10M → default" in result.output
    fresh_db.session.refresh(retried_forecast_automation)
    assert retried_forecast_automation.max_job_retries == 3
    assert retried_forecast_automation.job_retry_delay is None
    assert retried_forecast_automation.max_dispatch_attempts == 2

    result = runner.invoke(
        list_automations, ["--id", str(retried_forecast_automation.id)]
    )
    assert result.exit_code == 0, result.output
    assert "up to 2 attempts, waiting longer after each" in result.output
    assert "up to 3 retries per job, a minute apart" in result.output


@pytest.mark.parametrize(
    "settings, refused_field",
    [
        ({"max-job-retries": 11}, "max-job-retries"),
        ({"max-job-retries": -1}, "max-job-retries"),
        ({"max-dispatch-attempts": 0}, "max-dispatch-attempts"),
        ({"job-retry-delay": "P1M"}, "job-retry-delay"),
        ({"job-retry-delay": "P2D"}, "job-retry-delay"),
        ({"dispatch-retry-delay": "PT0M"}, "dispatch-retry-delay"),
    ],
)
def test_invalid_retry_settings_are_refused(settings, refused_field):
    """A retry setting out of range, or a delay that is not a fixed positive duration of at most a day, is refused."""
    from marshmallow import ValidationError

    from flexmeasures.data.schemas.automations import AutomationUpdateSchema

    with pytest.raises(ValidationError) as exc_info:
        AutomationUpdateSchema().load(settings)
    assert refused_field in exc_info.value.messages


def test_a_report_automation_sets_all_retry_settings(app, fresh_db):
    """Both a failed report job and a report run that failed to be queued can be retried."""
    from flexmeasures.data.services.automations import validate_retry_settings

    validate_retry_settings(
        "reporting",
        {
            "max_job_retries": 2,
            "job_retry_delay": timedelta(minutes=10),
            "max_dispatch_attempts": 3,
            "dispatch_retry_delay": timedelta(minutes=5),
        },
    )


def test_a_type_whose_plugin_is_missing_is_not_retried(app, fresh_db):
    """Whether its jobs may run twice is unknown, and nothing can queue them, so its automations cannot set retries, while restoring the defaults is always fine."""
    from marshmallow import ValidationError

    from flexmeasures.data.services.automations import validate_retry_settings

    with pytest.raises(ValidationError) as exc_info:
        validate_retry_settings(
            "gone-plugin", {"max_job_retries": 2, "max_dispatch_attempts": 3}
        )
    assert list(exc_info.value.messages) == ["max-job-retries", "max-dispatch-attempts"]
    validate_retry_settings(
        "gone-plugin", {"max_job_retries": 0, "max_dispatch_attempts": None}
    )


@pytest.fixture()
def forecast_automation_without_retries(
    app, fresh_db, clean_redis, setup_fresh_test_forecast_data, freeze_server_now
):
    """A forecast automation that sets no retries, so that only failures of the platform are retried."""
    return _add_forecast_automation(
        app, fresh_db, setup_fresh_test_forecast_data["solar-sensor"], freeze_server_now
    )


def _deadlock() -> DBAPIError:
    return DBAPIError.instance(
        "INSERT",
        {},
        psycopg.errors.DeadlockDetected("deadlock detected"),
        psycopg.Error,
    )


def _lose_worker_of(app, intent: AutomationRunJob) -> None:
    """Leave a job as a worker does that disappeared while running it: started, with a heartbeat that lapsed long ago."""
    from flexmeasures.data.services.automations import record_automation_job_started

    record_automation_job_started(intent.run_id, intent.logical_job_key)
    queue = app.queues[intent.queue]
    queue.remove(intent.rq_job_id)
    queue.fetch_job(intent.rq_job_id).set_status(JobStatus.STARTED)
    app.redis_connection.zadd(
        queue.started_job_registry.key, {f"{intent.rq_job_id}:execution": 1}
    )


def test_a_job_that_lost_its_worker_is_retried_once_without_retries_set(
    app, fresh_db, forecast_automation_without_retries, freeze_server_now
):
    """A job whose worker disappeared is queued again once, and fails its run if that happens again.

    The runner finds out itself, from the heartbeat that lapsed.
    """
    _run_automations(app)
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    job = _intents(run)[sorted(_intents(run))[0]]

    _lose_worker_of(app, job)
    _run_automations(app)
    fresh_db.session.refresh(run)
    fresh_db.session.refresh(job)
    assert job.last_error_type == "AbandonedJobError"
    assert job.status == "failed"
    assert job.retry_due_at == DUE_AT + timedelta(minutes=1)
    assert run.execution_state == "running"

    freeze_server_now(DUE_AT + timedelta(minutes=1))
    _run_automations(app)
    fresh_db.session.refresh(job)
    assert job.status == "queued"
    assert job.retry_count == 1
    assert _rq_status(app, job) == "queued"

    _lose_worker_of(app, job)
    _run_automations(app)
    fresh_db.session.refresh(run)
    fresh_db.session.refresh(job)
    assert job.status == "failed"
    assert job.retry_due_at is None
    assert run.execution_state == "failed"


def test_a_deadlocked_job_is_retried_twice_without_retries_set(
    app, fresh_db, forecast_automation_without_retries, freeze_server_now, mocker
):
    """A job that keeps running into a deadlock is queued again twice, and then fails its run."""
    from flexmeasures.data.models.forecasting.pipelines.train_predict import (
        TrainPredictPipeline,
    )

    mocker.patch.object(TrainPredictPipeline, "run_cycle", side_effect=_deadlock())
    _run_automations(app)
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    job = _intents(run)[sorted(_intents(run))[0]]
    for retry in (1, 2):
        _perform(app, job)
        fresh_db.session.refresh(run)
        assert run.execution_state == "running"
        freeze_server_now(DUE_AT + timedelta(minutes=retry))
        _run_automations(app)
        fresh_db.session.refresh(job)
        assert job.status == "queued"
        assert job.retry_count == retry

    _perform(app, job)

    fresh_db.session.refresh(run)
    fresh_db.session.refresh(job)
    assert job.retry_due_at is None
    assert run.execution_state == "failed"


def test_a_job_that_could_not_record_its_lost_connection_is_retried(
    app, fresh_db, forecast_automation_without_retries
):
    """With the database out of reach, a job only leaves its error in Redis, from which the runner can still tell what happened."""
    from flexmeasures.data.services.automations import record_automation_job_started
    from flexmeasures.data.services.utils import store_job_exception

    _run_automations(app)
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    job = _intents(run)[sorted(_intents(run))[0]]
    record_automation_job_started(run.id, job.logical_job_key)
    rq_job = app.queues[job.queue].fetch_job(job.rq_job_id)
    error = DBAPIError.instance(
        "SELECT", {}, psycopg.OperationalError("connection refused"), psycopg.Error
    )
    store_job_exception(rq_job, type(error), error)
    rq_job.set_status(JobStatus.FAILED)

    _run_automations(app)

    fresh_db.session.refresh(run)
    fresh_db.session.refresh(job)
    assert job.last_error_type == "OperationalError"
    assert job.retry_due_at is not None
    assert run.execution_state == "running"


def test_a_failure_of_the_platform_is_not_retried_next_to_a_failure_of_a_job_itself(
    app, fresh_db, forecast_automation_without_retries, mocker
):
    """A run only succeeds once each of its jobs did, so a job that failed by itself also ends the retries of a deadlocked one."""
    from flexmeasures.data.models.forecasting.pipelines.train_predict import (
        TrainPredictPipeline,
    )

    mocker.patch.object(
        TrainPredictPipeline, "run_cycle", side_effect=[_deadlock(), ValueError("no")]
    )
    _run_automations(app)
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    jobs = _intents(run)
    first_cycle, second_cycle = sorted(key for key in jobs if key.startswith("cycle"))
    _perform(app, jobs[first_cycle])
    fresh_db.session.refresh(run)
    assert run.execution_state == "running"

    _perform(app, jobs[second_cycle])

    fresh_db.session.refresh(run)
    assert run.execution_state == "failed"
    assert all(job.retry_due_at is None for job in jobs.values())


@pytest.mark.parametrize("dependent_first", [False, True])
@pytest.mark.parametrize("retried", [True, False])
def test_the_job_that_failed_first_decides_whether_a_chain_is_retried(
    app, fresh_db, forecast_automation_without_retries, retried, dependent_first
):
    """In a chain, the job that failed first decides whether to retry; the jobs that failed because of it wait for it again.

    That also holds if theirs is the first failure to be recorded, as when the job before them lost its worker, and could not record its own.
    """
    from flexmeasures.data.models.planning.exceptions import UpstreamSchedulingFailure
    from flexmeasures.data.services.automations import (
        ensure_automation_run_job_intents,
        record_automation_job_failed,
    )

    run = AutomationRun(
        automation=forecast_automation_without_retries,
        scheduled_at=DUE_AT,
        revision=forecast_automation_without_retries.revision,
        automation_type="scheduling",
        generator_id=forecast_automation_without_retries.generator_id,
        dispatch_state="queued",
        execution_state="running",
        parameters={},
        plan={},
    )
    fresh_db.session.add(run)
    fresh_db.session.commit()
    keys = ["device-0", "device-1"]
    ensure_automation_run_job_intents(
        run.id,
        [
            {
                "logical_job_key": key,
                "rq_job_id": f"chain-{key}",
                "queue": "scheduling",
                "kind": "schedule",
                "depends_on": keys[:index],
            }
            for index, key in enumerate(keys)
        ],
    )

    failures = [
        ("device-0", _deadlock() if retried else ValueError("no data")),
        ("device-1", UpstreamSchedulingFailure("device 0 failed")),
    ]
    if dependent_first:
        failures.reverse()
    record_automation_job_failed(run.id, *failures[0])
    fresh_db.session.refresh(run)
    if retried or dependent_first:
        assert run.execution_state == "running"
    record_automation_job_failed(run.id, *failures[1])

    fresh_db.session.refresh(run)
    assert run.execution_state == ("running" if retried else "failed")
    assert all((job.retry_due_at is not None) == retried for job in run.job_intents)
