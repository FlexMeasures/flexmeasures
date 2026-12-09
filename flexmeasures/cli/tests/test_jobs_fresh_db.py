"""Tests for performing a job of an automation's run directly (``flexmeasures jobs run-job --direct-run``)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from flexmeasures.cli.tests.utils import to_flags
from flexmeasures.data.models.automations import (
    Automation,
    AutomationRun,
    AutomationRunJob,
)
from flexmeasures.data.services.automation_failure_hooks import (
    register_automation_failure_hook,
)
from flexmeasures.data.services.automation_monitoring import (
    get_unalerted_failed_automation_runs,
)
from flexmeasures.data.services.automations import (
    get_dispatchable_automation_runs,
    reconcile_unfinished_automation_jobs,
    record_outcome_on_automation_run,
    serialize_automation_run,
    skip_stale_automation_runs,
)

ORIGINAL_ERROR = "The original run failed on this."


class Interrupted(BaseException):
    """Stands in for an interruption, such as quitting at a breakpoint, which a job does not record itself."""


@record_outcome_on_automation_run
def failing_automation_job():
    """Fail, as an automation's job whose failure is being debugged."""
    raise ValueError("Failing on purpose.")


@record_outcome_on_automation_run
def interrupted_automation_job():
    """Stop, as an automation's job does when its direct run is interrupted."""
    raise Interrupted()


@record_outcome_on_automation_run
def automation_job_during_a_runners_tick():
    """Succeed after a runner looked into how the unfinished jobs are doing, as one may do while a direct run lasts."""
    reconcile_unfinished_automation_jobs()
    return "done"


@pytest.fixture()
def collected_pages(app):
    """Register a hook that collects what it is told, and take it off again afterwards."""
    pages = []
    register_automation_failure_hook(app, pages.append)
    yield pages
    app.automation_failure_hooks.remove(pages.append)


@pytest.fixture()
def clean_job_redis(app):
    app.redis_connection.flushdb()
    yield
    app.redis_connection.flushdb()


@pytest.fixture()
def critical_automation(app, fresh_db, setup_fresh_test_forecast_data):
    """A critical automation, whose failed runs page."""
    from flexmeasures.cli.data_add import add_automation

    sensor = setup_fresh_test_forecast_data["solar-sensor"]
    result = app.test_cli_runner().invoke(
        add_automation,
        to_flags(
            {
                "asset": sensor.generic_asset_id,
                "name": "Critical forecasts",
                "cron": "0 1 * * *",
                "timezone": "UTC",
                "sensor": sensor.id,
                "duration": "PT2H",
            }
        )
        + ["--critical"],
    )
    assert result.exit_code == 0, result.output
    return fresh_db.session.scalars(select(Automation)).one()


def failed_run(db, automation: Automation) -> AutomationRun:
    """Persist a run of this automation which failed, without its job recorded yet."""
    failed_at = datetime(2026, 8, 5, 1, 5, tzinfo=timezone.utc)
    run = AutomationRun(
        automation=automation,
        scheduled_at=datetime(2026, 8, 5, 1, 0, tzinfo=timezone.utc),
        revision=automation.revision,
        automation_type=automation.type,
        dispatch_state="queued",
        execution_state="failed",
        attempt_count=1,
        first_enqueued_at=failed_at,
        dispatch_completed_at=failed_at,
        execution_started_at=failed_at,
        execution_completed_at=failed_at,
        last_error_type="RuntimeError",
        last_error_message=ORIGINAL_ERROR,
        critical_failure_notified_at=failed_at,
        alerted_at=failed_at,
    )
    db.session.add(run)
    db.session.commit()
    return run


def record_failed_job(
    db, run: AutomationRun, logical_job_key: str, rq_job_id: str, queue: str
) -> AutomationRunJob:
    """Record a job of this run as failed."""
    failed_at = run.execution_completed_at
    intent = AutomationRunJob(
        run=run,
        logical_job_key=logical_job_key,
        rq_job_id=rq_job_id,
        queue=queue,
        kind="test",
        status="failed",
        enqueued_at=failed_at,
        started_at=failed_at,
        finished_at=failed_at,
        last_error_type="RuntimeError",
        last_error_message=ORIGINAL_ERROR,
    )
    db.session.add(intent)
    db.session.commit()
    return intent


def assert_left_as_it_was(db, run_id: int):
    """Check that the original run and its job still say how it failed, and when."""
    db.session.expire_all()
    run = db.session.get(AutomationRun, run_id)
    failed_at = datetime(2026, 8, 5, 1, 5, tzinfo=timezone.utc)
    assert run.execution_state == "failed"
    assert run.execution_completed_at == failed_at
    assert run.last_error_message == ORIGINAL_ERROR
    (intent,) = run.job_intents
    assert intent.status == "failed"
    assert intent.started_at == failed_at
    assert intent.finished_at == failed_at
    assert intent.last_error_message == ORIGINAL_ERROR


def the_direct_run(db, original: AutomationRun) -> AutomationRun:
    """Return the one run besides the original run."""
    db.session.expire_all()
    (run,) = db.session.scalars(
        select(AutomationRun).where(AutomationRun.id != original.id)
    ).all()
    return run


def test_a_direct_run_of_a_failing_job_records_on_a_run_of_its_own(
    app, fresh_db, critical_automation, collected_pages, clean_job_redis
):
    """A direct run of a schedule or report job leaves its run as it failed, and records on a new run on demand that nothing dispatches, pages or reports."""
    from flexmeasures.cli.jobs import fm_jobs

    original = failed_run(fresh_db, critical_automation)
    job = app.queues["scheduling"].enqueue(
        failing_automation_job,
        meta={
            "trigger": {
                "origin": "automation",
                "automation_id": critical_automation.id,
                "automation_run_id": original.id,
            }
        },
    )
    record_failed_job(fresh_db, original, "schedule", job.id, "scheduling")
    original_id = original.id

    with pytest.raises(ValueError, match="Failing on purpose."):
        app.test_cli_runner().invoke(
            fm_jobs, ["run-job", "--job", job.id, "--direct-run"]
        )

    assert_left_as_it_was(fresh_db, original_id)
    run = the_direct_run(fresh_db, original)
    assert run.trigger == "on-demand"
    assert run.plan["direct-run-of"] == {"run": original_id, "job": job.id}
    assert serialize_automation_run(run)["direct-run-of"] == {
        "run": original_id,
        "job": job.id,
    }
    assert run.execution_state == "failed"
    assert run.execution_completed_at is not None
    assert run.last_error_type == "ValueError"
    (intent,) = run.job_intents
    assert intent.logical_job_key == "schedule"
    assert intent.status == "failed"
    assert intent.started_at is not None

    # Its failure pages nobody, and is not reported.
    assert collected_pages == []
    assert run.critical_failure_notified_at is None
    assert run.id not in [
        failed.run.id
        for failed in get_unalerted_failed_automation_runs(timedelta(hours=1))
    ]

    # No runner picks it up.
    now = datetime.now(timezone.utc)
    assert run.id not in [
        claimed.run.id for claimed in get_dispatchable_automation_runs(now)
    ]
    assert run.id not in [
        skipped.id for skipped in skip_stale_automation_runs(timedelta(0), now)
    ]
    fresh_db.session.expire_all()
    run = fresh_db.session.get(AutomationRun, run.id)
    assert run.execution_state == "failed"
    assert run.claim_owner is None
    assert run.attempt_count == 1


def test_a_direct_run_of_a_forecast_job_records_its_success_on_a_run_of_its_own(
    app, fresh_db, critical_automation, clean_job_redis
):
    """A forecast job records on its run from its own arguments, which a direct run redirects to a new run on demand."""
    from flexmeasures.cli.jobs import fm_jobs
    from flexmeasures.data.models.forecasting.pipelines.train_predict import (
        run_train_predict_wrap_up_job,
    )

    original = failed_run(fresh_db, critical_automation)
    job_id = f"automation-run-{original.id}-wrap-up"
    record_failed_job(fresh_db, original, "wrap-up", job_id, "forecasting")
    job = app.queues["forecasting"].enqueue(
        run_train_predict_wrap_up_job,
        job_id=job_id,
        kwargs={
            "cycle_job_ids": [],
            "queue": "forecasting",
            "automation_run_id": original.id,
            "logical_job_key": "wrap-up",
        },
    )
    original_id = original.id

    result = app.test_cli_runner().invoke(
        fm_jobs, ["run-job", "--job", job.id, "--direct-run"]
    )
    assert result.exit_code == 0, result.output

    assert_left_as_it_was(fresh_db, original_id)
    run = the_direct_run(fresh_db, original)
    assert f"Recording this direct run on run {run.id}" in result.output
    assert run.trigger == "on-demand"
    assert run.plan["direct-run-of"] == {"run": original_id, "job": job.id}
    assert run.execution_state == "succeeded"
    assert run.execution_completed_at is not None
    (intent,) = run.job_intents
    assert intent.logical_job_key == "wrap-up"
    assert intent.status == "succeeded"


def test_an_interrupted_direct_run_does_not_stay_running(
    app, fresh_db, critical_automation, collected_pages, clean_job_redis
):
    """A direct run stopped by something its job does not record, such as quitting at a breakpoint, ends its run as failed."""
    from flexmeasures.cli.jobs import fm_jobs

    original = failed_run(fresh_db, critical_automation)
    job = app.queues["scheduling"].enqueue(
        interrupted_automation_job,
        meta={
            "trigger": {
                "origin": "automation",
                "automation_id": critical_automation.id,
                "automation_run_id": original.id,
            }
        },
    )
    record_failed_job(fresh_db, original, "schedule", job.id, "scheduling")
    original_id = original.id

    with pytest.raises(Interrupted):
        app.test_cli_runner().invoke(
            fm_jobs, ["run-job", "--job", job.id, "--direct-run"]
        )

    assert_left_as_it_was(fresh_db, original_id)
    run = the_direct_run(fresh_db, original)
    assert run.execution_state == "failed"
    assert run.last_error_type == "Interrupted"
    assert collected_pages == []


def test_a_runner_does_not_take_a_direct_run_for_a_lost_job(
    app, fresh_db, critical_automation, clean_job_redis
):
    """Redis knows nothing of a job performed directly, which a runner looking in on unfinished jobs meanwhile must not take for a lost job."""
    from flexmeasures.cli.jobs import fm_jobs

    original = failed_run(fresh_db, critical_automation)
    job = app.queues["scheduling"].enqueue(
        automation_job_during_a_runners_tick,
        meta={
            "trigger": {
                "origin": "automation",
                "automation_id": critical_automation.id,
                "automation_run_id": original.id,
            }
        },
    )
    record_failed_job(fresh_db, original, "schedule", job.id, "scheduling")

    result = app.test_cli_runner().invoke(
        fm_jobs, ["run-job", "--job", job.id, "--direct-run"]
    )
    assert result.exit_code == 0, result.output

    run = the_direct_run(fresh_db, original)
    assert run.execution_state == "succeeded"
    assert run.last_error_type is None
