"""Regression tests for durable automation run dispatch."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest
from rq.job import Job
from sqlalchemy import event, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DatabaseError, IntegrityError

from flexmeasures.cli.tests.utils import to_flags
from flexmeasures.data.models.automations import (
    Automation,
    AutomationRun,
    AutomationRunAttempt,
    AutomationRunJob,
)


@pytest.fixture(scope="function")
def clean_redis(app):
    app.redis_connection.flushdb()
    yield
    app.redis_connection.flushdb()


@pytest.fixture()
def due_forecast_automation(
    app, fresh_db, setup_fresh_test_forecast_data, freeze_server_now
):
    """Create a persisted forecast automation due at the frozen minute."""
    from flexmeasures.cli.data_add import add_automation

    freeze_server_now(datetime(2026, 8, 5, 0, 58, tzinfo=timezone.utc))
    sensor = setup_fresh_test_forecast_data["solar-sensor"]
    runner = app.test_cli_runner()
    result = runner.invoke(
        add_automation,
        to_flags(
            {
                "asset": sensor.generic_asset_id,
                "name": "Durable forecasts",
                "cron": "0 1 * * *",
                "timezone": "UTC",
                "sensor": sensor.id,
                # A duration alone starts the forecast at the time of each run, which the frozen clock puts at 01:00.
                "duration": "PT2H",
                "forecast-frequency": "PT1H",
                "max-forecast-horizon": "PT2H",
                "retrain-frequency": "PT1H",
            }
        ),
    )
    assert result.exit_code == 0, result.output
    automation = fresh_db.session.scalars(select(Automation)).one()
    freeze_server_now(datetime(2026, 8, 5, 1, 0, tzinfo=timezone.utc))
    return automation


def test_automation_run_unique_per_revision(fresh_db, due_forecast_automation):
    """A scheduled occurrence is unique for one automation revision."""
    scheduled_at = datetime(2026, 8, 5, 1, 0, tzinfo=timezone.utc)
    run = AutomationRun(
        automation=due_forecast_automation,
        scheduled_at=scheduled_at,
        revision=due_forecast_automation.revision,
        automation_type="forecasting",
        generator_id=due_forecast_automation.generator_id,
        dispatch_state="pending",
        execution_state="pending",
        parameters=dict(due_forecast_automation.parameters),
        plan={},
    )
    fresh_db.session.add(run)
    fresh_db.session.commit()

    duplicate = AutomationRun(
        automation=due_forecast_automation,
        scheduled_at=scheduled_at,
        revision=due_forecast_automation.revision,
        automation_type="forecasting",
        generator_id=due_forecast_automation.generator_id,
        dispatch_state="pending",
        execution_state="pending",
        parameters=dict(due_forecast_automation.parameters),
        plan={},
    )
    fresh_db.session.add(duplicate)

    with pytest.raises(IntegrityError):
        fresh_db.session.commit()
    fresh_db.session.rollback()

    same_occurrence_new_revision = AutomationRun(
        automation=due_forecast_automation,
        scheduled_at=scheduled_at,
        revision=due_forecast_automation.revision + 1,
        automation_type="forecasting",
        generator_id=due_forecast_automation.generator_id,
        dispatch_state="pending",
        execution_state="pending",
        parameters=dict(due_forecast_automation.parameters),
        plan={},
    )
    fresh_db.session.add(same_occurrence_new_revision)
    fresh_db.session.commit()


def test_job_intents_are_unique_per_run(fresh_db, due_forecast_automation):
    """The database rejects duplicate logical job keys for one run."""
    run = AutomationRun(
        automation=due_forecast_automation,
        scheduled_at=datetime(2026, 8, 5, 1, 0, tzinfo=timezone.utc),
        revision=due_forecast_automation.revision,
        automation_type="forecasting",
        generator_id=due_forecast_automation.generator_id,
        dispatch_state="pending",
        execution_state="pending",
        parameters=dict(due_forecast_automation.parameters),
        plan={},
    )
    fresh_db.session.add(run)
    fresh_db.session.flush()
    fresh_db.session.add_all(
        [
            AutomationRunJob(
                run=run,
                logical_job_key="cycle-001",
                rq_job_id="automation-run-test-cycle-001",
                queue="forecasting",
                kind="forecast-cycle",
                status="pending",
                depends_on=[],
                payload={},
            ),
            AutomationRunJob(
                run=run,
                logical_job_key="cycle-001",
                rq_job_id="automation-run-test-cycle-duplicate",
                queue="forecasting",
                kind="forecast-cycle",
                status="pending",
                depends_on=[],
                payload={},
            ),
        ]
    )

    with pytest.raises(IntegrityError):
        fresh_db.session.commit()


def test_failed_before_first_enqueue_can_be_retried(
    app, fresh_db, clean_redis, due_forecast_automation, mocker
):
    """A pre-enqueue failure leaves no Redis job and a retryable durable run."""
    from flexmeasures.cli.jobs import run_automations

    queue = app.queues["forecasting"]
    original_enqueue_job = queue.enqueue_job
    patched_enqueue_job = mocker.patch.object(
        queue, "enqueue_job", side_effect=RuntimeError("redis unavailable")
    )
    runner = app.test_cli_runner()

    first_result = runner.invoke(run_automations)

    assert first_result.exit_code == 1, first_result.output
    assert queue.count == 0
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    assert run.dispatch_state == "failed"
    assert run.queued_job_count == 0
    assert run.attempt_count == 1

    patched_enqueue_job.side_effect = lambda job: original_enqueue_job(job)
    retry_result = runner.invoke(run_automations)

    assert retry_result.exit_code == 0, retry_result.output
    fresh_db.session.refresh(run)
    assert run.dispatch_state == "queued"
    assert run.attempt_count == 2
    assert run.queued_job_count == run.intended_job_count
    assert queue.count > 0


def test_partial_enqueue_retry_queues_only_missing_jobs(
    app, fresh_db, clean_redis, due_forecast_automation, mocker
):
    """A partial dispatch retry keeps queued job IDs and only enqueues missing intents."""
    from flexmeasures.cli.jobs import run_automations

    queue = app.queues["forecasting"]
    original_enqueue_job = queue.enqueue_job
    calls = []

    def enqueue_once_then_fail(job):
        calls.append(job.id)
        if len(calls) == 1:
            return original_enqueue_job(job)
        raise RuntimeError("lost connection after first job")

    patched_enqueue_job = mocker.patch.object(
        queue, "enqueue_job", side_effect=enqueue_once_then_fail
    )
    runner = app.test_cli_runner()

    first_result = runner.invoke(run_automations)

    assert first_result.exit_code == 1, first_result.output
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    first_job_ids = [intent.rq_job_id for intent in run.job_intents]
    assert run.dispatch_state == "partially_queued"
    assert run.queued_job_count == 1

    patched_enqueue_job.side_effect = lambda job: original_enqueue_job(job)
    retry_result = runner.invoke(run_automations)

    assert retry_result.exit_code == 0, retry_result.output
    fresh_db.session.refresh(run)
    assert [intent.rq_job_id for intent in run.job_intents] == first_job_ids
    assert run.dispatch_state == "queued"
    assert run.queued_job_count == run.intended_job_count
    assert queue.fetch_job(first_job_ids[0]) is not None


def test_stale_claim_is_adopted_after_restart(
    fresh_db, due_forecast_automation, freeze_server_now
):
    """A stale SQL claim is reused by a later runner without creating a new run."""
    from flexmeasures.data.services.automations import (
        claim_existing_automation_run,
        get_due_automations,
        claim_due_automation_run,
    )

    due = get_due_automations(datetime(2026, 8, 5, 1, 0, tzinfo=timezone.utc))[0]
    claimed = claim_due_automation_run(due, owner="first-runner")
    assert claimed is not None
    run_id = claimed.run.id

    claimed.run.claim_expires_at = datetime(2026, 8, 5, 1, 4, tzinfo=timezone.utc)
    fresh_db.session.commit()
    freeze_server_now(datetime(2026, 8, 5, 1, 5, tzinfo=timezone.utc))
    fresh_db.session.remove()

    run = fresh_db.session.get(AutomationRun, run_id)
    adopted = claim_existing_automation_run(run, owner="second-runner")

    assert adopted is not None
    assert adopted.run.id == run_id
    assert adopted.run.claim_owner == "second-runner"
    assert adopted.run.attempt_count == 2


def test_fresh_claim_blocks_second_runner(fresh_db, due_forecast_automation):
    """A non-stale SQL claim cannot be adopted by another runner."""
    from flexmeasures.data.services.automations import (
        claim_existing_automation_run,
        get_due_automations,
        claim_due_automation_run,
    )

    due = get_due_automations(datetime(2026, 8, 5, 1, 0, tzinfo=timezone.utc))[0]
    claimed = claim_due_automation_run(due, owner="first-runner")
    assert claimed is not None

    adopted = claim_existing_automation_run(claimed.run, owner="second-runner")

    assert adopted is None
    fresh_db.session.refresh(claimed.run)
    assert claimed.run.claim_owner == "first-runner"


def test_run_plan_snapshot_is_immutable_after_automation_edit(
    app, fresh_db, clean_redis, due_forecast_automation
):
    """Retries use the original run parameters even after automation edits."""
    from flexmeasures.cli.jobs import run_automations

    runner = app.test_cli_runner()
    first_result = runner.invoke(run_automations)
    assert first_result.exit_code == 0, first_result.output
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    original_parameters = dict(run.parameters)
    original_revision = run.revision

    due_forecast_automation.parameters["duration"] = "PT4H"
    due_forecast_automation.cronstr = "30 1 * * *"
    due_forecast_automation.revision += 1
    fresh_db.session.commit()
    fresh_db.session.refresh(run)

    assert run.parameters == original_parameters
    assert run.revision == original_revision
    assert run.plan["cronstr"] == "0 1 * * *"


def test_a_resumed_run_forecasts_the_window_it_started_on(
    app, fresh_db, clean_redis, due_forecast_automation, mocker, freeze_server_now
):
    """A run resumed hours later queues its remaining jobs for the window and data its first attempt resolved.

    The automation gives no start, so each dispatch attempt would resolve one from the clock,
    and the jobs of one run would disagree about what they are forecasting.
    Neither does it give a prior, so a resumed job would forecast with data recorded hours after the time it is believed at.
    """
    from flexmeasures.cli.jobs import run_automations

    queue = app.queues["forecasting"]
    original_enqueue_job = queue.enqueue_job
    calls: list[str] = []

    def enqueue_once_then_fail(job):
        calls.append(job.id)
        if len(calls) == 1:
            return original_enqueue_job(job)
        raise RuntimeError("lost connection after first job")

    patched = mocker.patch.object(
        queue, "enqueue_job", side_effect=enqueue_once_then_fail
    )
    runner = app.test_cli_runner()
    runner.invoke(run_automations)

    run = fresh_db.session.scalars(select(AutomationRun)).one()
    assert run.dispatch_state == "partially_queued"
    assert run.parameters["start"] == "2026-08-05T01:00:00+00:00"
    assert run.parameters["prior"] == "2026-08-05T01:00:00+00:00"

    # Resume the run two hours later, when the clock would resolve a start of 03:00.
    patched.side_effect = lambda job: original_enqueue_job(job)
    freeze_server_now(datetime(2026, 8, 5, 3, 0, tzinfo=timezone.utc))
    retry_result = runner.invoke(run_automations)

    assert retry_result.exit_code == 0, retry_result.output
    fresh_db.session.refresh(run)
    assert run.dispatch_state == "queued"
    job_starts = {
        intent.logical_job_key: queue.fetch_job(intent.rq_job_id).meta["start"]
        for intent in run.job_intents
    }
    assert len(job_starts) > 2, "a run of one cycle cannot disagree with itself"
    assert set(job_starts.values()) == {"2026-08-05T01:00:00+00:00"}, job_starts
    first_attempt = pd.Timestamp("2026-08-05T01:00:00+00:00")
    for intent in run.job_intents:
        if intent.kind != "forecast-cycle":
            continue
        parameters = queue.fetch_job(intent.rq_job_id).kwargs["parameters"]
        assert parameters["save_belief_time"] == first_attempt, intent.logical_job_key
        assert parameters["beliefs_before"] == first_attempt, intent.logical_job_key


def test_a_run_with_offsets_pins_only_its_prior(fresh_db, due_forecast_automation):
    """A run's offsets apply to the time it was due, which a retry shares, so only its prior needs pinning."""
    from flexmeasures.data.services.automations import (
        claim_due_automation_run,
        get_due_automations,
        pin_automation_run_effective_start,
    )

    due = get_due_automations(datetime(2026, 8, 5, 1, 0, tzinfo=timezone.utc))[0]
    run = claim_due_automation_run(due, owner="runner").run
    run.parameters = {
        **run.parameters,
        "start-offset": "1D,DB",
        "duration": "P1D",
    }
    fresh_db.session.commit()
    first_attempt = datetime(2026, 8, 5, 1, 0, tzinfo=timezone.utc)
    pin_automation_run_effective_start(run.id, start=first_attempt, prior=first_attempt)
    fresh_db.session.refresh(run)
    assert "start" not in run.parameters
    assert run.parameters["prior"] == "2026-08-05T01:00:00+00:00"

    # A retry leaves the prior its first attempt pinned.
    pin_automation_run_effective_start(
        run.id,
        start=first_attempt + timedelta(hours=2),
        prior=first_attempt + timedelta(hours=2),
    )
    fresh_db.session.refresh(run)
    assert run.parameters["prior"] == "2026-08-05T01:00:00+00:00"


def test_live_partial_dispatch_claim_is_not_stolen(fresh_db, due_forecast_automation):
    """A runner which is still queueing keeps its claim, even while partially queued.

    The dispatch state turns to 'partially_queued' as soon as the first job is queued, so a second runner must fall back on the claim lease to decide whether the first runner is gone.
    """
    from flexmeasures.data.services.automations import (
        claim_due_automation_run,
        claim_existing_automation_run,
        get_due_automations,
    )

    due = get_due_automations(datetime(2026, 8, 5, 1, 0, tzinfo=timezone.utc))[0]
    claimed = claim_due_automation_run(due, owner="first-runner")
    assert claimed is not None
    # The first runner queued one of its jobs and is still working on the rest.
    claimed.run.dispatch_state = "partially_queued"
    fresh_db.session.commit()

    adopted = claim_existing_automation_run(claimed.run, owner="second-runner")

    assert adopted is None
    fresh_db.session.refresh(claimed.run)
    assert claimed.run.claim_owner == "first-runner"
    assert claimed.run.attempt_count == 1


def test_crash_between_last_enqueue_and_dispatch_completion_is_finalized(
    app, fresh_db, clean_redis, due_forecast_automation, mocker, freeze_server_now
):
    """A crash after the last enqueue, but before dispatch is marked complete, still gets finalized.

    All jobs are already in Redis, so a later runner must adopt the abandoned claim, reconcile the durable
    intents against Redis, and complete the dispatch without queueing anything again.
    """
    from flexmeasures.cli.jobs import run_automations
    from flexmeasures.data.services import automations as automations_service

    real_mark_queued = automations_service.mark_automation_run_dispatch_queued
    marks: list[int] = []

    def crash_on_first_completion(run_id, attempt=None):
        marks.append(run_id)
        if len(marks) == 1:
            raise RuntimeError("died before recording dispatch completion")
        return real_mark_queued(run_id, attempt)

    mocker.patch(
        "flexmeasures.data.services.automations.mark_automation_run_dispatch_queued",
        side_effect=crash_on_first_completion,
    )
    runner = app.test_cli_runner()

    first_result = runner.invoke(run_automations)

    assert first_result.exit_code == 1, first_result.output
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    queued_job_ids = [intent.rq_job_id for intent in run.job_intents]
    assert run.queued_job_count == run.intended_job_count
    assert run.dispatch_completed_at is None
    queue = app.queues["forecasting"]
    jobs_after_crash = queue.count

    # The abandoned claim only becomes adoptable once its lease has expired.
    freeze_server_now(datetime(2026, 8, 5, 1, 30, tzinfo=timezone.utc))
    fresh_db.session.remove()

    retry_result = runner.invoke(run_automations)

    assert retry_result.exit_code == 0, retry_result.output
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    assert run.dispatch_state == "queued"
    assert run.dispatch_completed_at is not None
    assert run.claim_owner is None
    # Reconciliation recognised the existing Redis jobs, so nothing was queued twice.
    assert [intent.rq_job_id for intent in run.job_intents] == queued_job_ids
    assert queue.count == jobs_after_crash


def test_death_after_claim_is_recovered_once_the_lease_expires(
    app, fresh_db, clean_redis, due_forecast_automation, freeze_server_now
):
    """A runner which dies right after claiming an occurrence queues nothing and blocks nothing.

    The occurrence stays claimed until the lease runs out, after which a later runner adopts the same durable run
    instead of creating a second one.
    """
    from flexmeasures.cli.jobs import run_automations
    from flexmeasures.data.services.automations import (
        claim_due_automation_run,
        get_due_automations,
    )

    due = get_due_automations(datetime(2026, 8, 5, 1, 0, tzinfo=timezone.utc))[0]
    claimed = claim_due_automation_run(due, owner="runner-that-dies")
    assert claimed is not None
    run_id = claimed.run.id
    queue = app.queues["forecasting"]
    assert claimed.run.job_intents == []
    assert queue.count == 0

    # While the lease is live, nothing else touches the occurrence.
    runner = app.test_cli_runner()
    blocked_result = runner.invoke(run_automations)
    assert blocked_result.exit_code == 0, blocked_result.output
    assert queue.count == 0

    freeze_server_now(datetime(2026, 8, 5, 1, 30, tzinfo=timezone.utc))
    fresh_db.session.remove()

    recovered_result = runner.invoke(run_automations)

    assert recovered_result.exit_code == 0, recovered_result.output
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    assert run.id == run_id
    assert run.dispatch_state == "queued"
    assert run.attempt_count == 2
    assert run.queued_job_count == run.intended_job_count
    # The abandoned attempt is still visible as unfinished, which is how an operator spots a dead runner.
    assert [(a.attempt_no, a.owner, a.outcome) for a in run.attempts] == [
        (1, "runner-that-dies", None),
        (2, run.attempts[1].owner, "queued"),
    ]


def test_two_independent_sessions_claim_one_occurrence(
    app, fresh_db, clean_redis, due_forecast_automation
):
    """Exactly one of two concurrent runner sessions wins the same occurrence."""
    import threading

    from flexmeasures.data import db
    from flexmeasures.data.services.automations import (
        claim_due_automation_run,
        get_due_automations,
    )

    now = datetime(2026, 8, 5, 1, 0, tzinfo=timezone.utc)
    start_together = threading.Barrier(2, timeout=30)
    outcomes: dict[str, int | None] = {}
    lock = threading.Lock()

    def claim_as(owner: str) -> None:
        # Each thread gets its own app context, and with it its own database session.
        with app.app_context():
            try:
                due_automations = get_due_automations(now)
                start_together.wait()
                claimed = (
                    claim_due_automation_run(due_automations[0], owner=owner)
                    if due_automations
                    else None
                )
                with lock:
                    outcomes[owner] = claimed.run.id if claimed is not None else None
            finally:
                db.session.remove()

    threads = [
        threading.Thread(target=claim_as, args=(owner,))
        for owner in ("runner-a", "runner-b")
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
        assert not thread.is_alive(), "a claiming thread did not finish"

    assert sorted(outcomes) == ["runner-a", "runner-b"]
    winners = [owner for owner, run_id in outcomes.items() if run_id is not None]
    assert len(winners) == 1, f"expected exactly one winner, got {outcomes}"
    runs = fresh_db.session.scalars(select(AutomationRun)).all()
    assert len(runs) == 1
    assert runs[0].id == outcomes[winners[0]]
    assert runs[0].claim_owner == winners[0]


def test_completed_dispatch_is_not_redone_after_redis_is_flushed(
    app, fresh_db, clean_redis, due_forecast_automation
):
    """Losing the Redis jobs does not make a completed occurrence run a second time.

    The durable run record, not any Redis key, is what says the occurrence was already dispatched.
    """
    from flexmeasures.cli.jobs import run_automations

    runner = app.test_cli_runner()
    first_result = runner.invoke(run_automations)
    assert first_result.exit_code == 0, first_result.output
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    dispatch_completed_at = run.dispatch_completed_at
    assert dispatch_completed_at is not None

    app.redis_connection.flushdb()
    assert app.queues["forecasting"].count == 0

    second_result = runner.invoke(run_automations)

    assert second_result.exit_code == 0, second_result.output
    assert app.queues["forecasting"].count == 0
    runs = fresh_db.session.scalars(select(AutomationRun)).all()
    assert len(runs) == 1
    fresh_db.session.refresh(run)
    assert run.dispatch_completed_at == dispatch_completed_at
    assert run.attempt_count == 1


def test_multi_cycle_run_records_its_wrap_up_dependencies(
    app, fresh_db, clean_redis, due_forecast_automation
):
    """Every cycle job and the wrap-up job carry the run identity, and the wrap-up waits for the cycles."""
    from flexmeasures.cli.jobs import run_automations

    runner = app.test_cli_runner()
    result = runner.invoke(run_automations)
    assert result.exit_code == 0, result.output
    run = fresh_db.session.scalars(select(AutomationRun)).one()

    cycle_intents = [i for i in run.job_intents if i.kind == "forecast-cycle"]
    wrap_up_intents = [i for i in run.job_intents if i.kind == "forecast-wrap-up"]
    assert len(cycle_intents) > 1, "this automation is expected to need several cycles"
    assert len(wrap_up_intents) == 1
    wrap_up = wrap_up_intents[0]
    assert wrap_up.depends_on == [i.logical_job_key for i in cycle_intents]

    queue = app.queues["forecasting"]
    # The cycle jobs are ready to run, while the wrap-up job waits for them in the deferred registry.
    assert sorted(queue.job_ids) == sorted(i.rq_job_id for i in cycle_intents)
    assert list(queue.deferred_job_registry.get_job_ids()) == [wrap_up.rq_job_id]
    wrap_up_job = queue.fetch_job(wrap_up.rq_job_id)
    assert sorted(wrap_up_job._dependency_ids) == sorted(
        i.rq_job_id for i in cycle_intents
    )
    for intent in run.job_intents:
        job = queue.fetch_job(intent.rq_job_id)
        assert job is not None, f"{intent.logical_job_key} is not in Redis"
        assert job.meta["automation_run_id"] == run.id
        assert job.meta["logical_job_key"] == intent.logical_job_key
        assert job.meta["trigger"]["automation_run_id"] == run.id


def test_worker_success_is_recorded_durably(
    app, fresh_db, clean_redis, due_forecast_automation
):
    """A job which a worker completes is marked succeeded on its durable intent."""
    from rq import SimpleWorker

    from flexmeasures.cli.jobs import run_automations

    runner = app.test_cli_runner()
    assert runner.invoke(run_automations).exit_code == 0
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    queue = app.queues["forecasting"]
    wrap_up = next(i for i in run.job_intents if i.kind == "forecast-wrap-up")

    worker = SimpleWorker([queue], connection=queue.connection)
    worker.perform_job(queue.fetch_job(wrap_up.rq_job_id), queue)

    fresh_db.session.refresh(run)
    fresh_db.session.refresh(wrap_up)
    assert wrap_up.status == "succeeded"
    assert wrap_up.started_at is not None
    assert wrap_up.finished_at is not None
    # The cycle jobs have not run yet, so the run as a whole is still in progress.
    assert run.execution_state == "running"
    assert run.execution_started_at is not None
    assert run.execution_completed_at is None


def test_worker_failure_is_recorded_durably(
    app, fresh_db, clean_redis, due_forecast_automation
):
    """A job which a worker fails is marked failed on its durable intent, with the error kept for diagnosis."""
    from rq import SimpleWorker

    from flexmeasures.cli.jobs import run_automations

    runner = app.test_cli_runner()
    assert runner.invoke(run_automations).exit_code == 0
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    queue = app.queues["forecasting"]
    wrap_up = next(i for i in run.job_intents if i.kind == "forecast-wrap-up")
    cycle = next(i for i in run.job_intents if i.kind == "forecast-cycle")

    # Make the wrap-up job fail by taking away one of the cycle jobs it reports on.
    queue.fetch_job(cycle.rq_job_id).delete()
    worker = SimpleWorker([queue], connection=queue.connection)
    worker.perform_job(queue.fetch_job(wrap_up.rq_job_id), queue)

    fresh_db.session.refresh(run)
    fresh_db.session.refresh(wrap_up)
    assert wrap_up.status == "failed"
    assert wrap_up.last_error_type is not None
    assert run.execution_state == "failed"
    assert run.execution_completed_at is not None
    assert run.last_error_type == wrap_up.last_error_type


def test_run_history_survives_a_new_session(
    app, fresh_db, clean_redis, due_forecast_automation
):
    """Run, attempt and job records are readable again after the application session is thrown away."""
    from flexmeasures.cli.jobs import run_automations

    queue = app.queues["forecasting"]
    original_enqueue_job = queue.enqueue_job
    runner = app.test_cli_runner()

    def fail_before_queueing(job):
        raise RuntimeError("redis unavailable")

    queue.enqueue_job = fail_before_queueing  # type: ignore[method-assign]
    try:
        assert runner.invoke(run_automations).exit_code == 1
    finally:
        queue.enqueue_job = original_enqueue_job  # type: ignore[method-assign]
    assert runner.invoke(run_automations).exit_code == 0

    run_id = fresh_db.session.scalars(select(AutomationRun)).one().id
    fresh_db.session.remove()

    run = fresh_db.session.get(AutomationRun, run_id)
    assert run.attempt_count == 2
    assert run.dispatch_state == "queued"
    assert [(a.attempt_no, a.outcome) for a in run.attempts] == [
        (1, "failed"),
        (2, "queued"),
    ]
    assert run.attempts[0].error_type == "RuntimeError"
    assert run.attempts[0].error_message == "redis unavailable"
    assert run.queued_job_count == run.intended_job_count
    assert all(intent.status == "queued" for intent in run.job_intents)


def test_job_failure_is_recorded_even_after_a_database_error(
    app, fresh_db, clean_redis, due_forecast_automation
):
    """A job which fails on a database error still gets its failure recorded.

    The failing statement leaves the session in an aborted transaction, in which every further statement is refused,
    so recording the failure has to start by putting the session back in a usable state.
    """
    from flexmeasures.cli.jobs import run_automations
    from flexmeasures.data.services.automations import record_automation_job_failed

    runner = app.test_cli_runner()
    assert runner.invoke(run_automations).exit_code == 0
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    run_id = run.id
    logical_job_key = next(
        i.logical_job_key for i in run.job_intents if i.kind == "forecast-cycle"
    )

    # Break the transaction the way a failing statement inside the job would.
    with pytest.raises(DatabaseError):
        fresh_db.session.execute(text("SELECT no_such_function_2393()"))

    record_automation_job_failed(
        run_id, logical_job_key, RuntimeError("the job hit a database error")
    )

    fresh_db.session.remove()
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    failed_intent = next(
        i for i in run.job_intents if i.logical_job_key == logical_job_key
    )
    assert failed_intent.status == "failed"
    assert failed_intent.last_error_type == "RuntimeError"
    assert failed_intent.last_error_message == "the job hit a database error"
    assert run.execution_state == "failed"
    assert run.execution_completed_at is not None


def test_a_later_success_does_not_hide_an_earlier_job_failure(
    app, fresh_db, clean_redis, due_forecast_automation
):
    """A run whose job failed stays failed, even when its remaining jobs go on to succeed.

    The wrap-up job succeeds whatever became of the cycle jobs it reports on, so it must not report the run as
    merely still running and bury the failure an operator needs to see.
    """
    from flexmeasures.cli.jobs import run_automations
    from flexmeasures.data.services.automations import (
        record_automation_job_failed,
        record_automation_job_succeeded,
    )

    runner = app.test_cli_runner()
    assert runner.invoke(run_automations).exit_code == 0
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    cycles = [i for i in run.job_intents if i.kind == "forecast-cycle"]
    wrap_up = next(i for i in run.job_intents if i.kind == "forecast-wrap-up")

    record_automation_job_failed(
        run.id, cycles[0].logical_job_key, RuntimeError("the cycle blew up")
    )
    for cycle in cycles[1:]:
        record_automation_job_succeeded(run.id, cycle.logical_job_key)
    record_automation_job_succeeded(run.id, wrap_up.logical_job_key)

    fresh_db.session.remove()
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    assert run.execution_state == "failed"
    assert run.execution_completed_at is not None
    assert run.last_error_type == "RuntimeError"
    assert sorted(i.status for i in run.job_intents) == sorted(
        ["failed"] + ["succeeded"] * len(run.job_intents[1:])
    )


def _add_finished_runs(db, automation: Automation, count: int) -> None:
    """Give an automation a run history, each run with one attempt and three jobs."""
    first_scheduled_at = datetime(2026, 8, 5, 1, 0, tzinfo=timezone.utc)
    for index in range(count):
        run = AutomationRun(
            automation=automation,
            scheduled_at=first_scheduled_at + timedelta(minutes=index),
            revision=automation.revision,
            automation_type="forecasting",
            generator_id=automation.generator_id,
            dispatch_state="queued" if index % 2 else "failed",
            execution_state="succeeded" if index % 2 else "pending",
            attempt_count=1,
            parameters=dict(automation.parameters),
            plan={},
        )
        db.session.add(run)
        db.session.flush()
        db.session.add(
            AutomationRunAttempt(
                run=run,
                attempt_no=1,
                owner="runner:1",
                outcome="queued",
                queued_job_count=3,
            )
        )
        for logical_job_key in ("cycle-001", "cycle-002", "wrap-up"):
            db.session.add(
                AutomationRunJob(
                    run=run,
                    logical_job_key=logical_job_key,
                    rq_job_id=f"automation-run-{run.id}-{logical_job_key}",
                    queue="forecasting",
                    kind="forecast-cycle",
                    status="succeeded",
                    depends_on=[],
                    payload={},
                )
            )
    db.session.commit()


def test_run_stats_do_not_load_the_whole_run_history(fresh_db, due_forecast_automation):
    """The status summary counts runs in the database and reads only the most recent ones.

    An automation keeps one run record per scheduled run, so its history grows without bound,
    and loading all of it to render a panel would get slower for the automations that run most often.
    """
    from flexmeasures.data.services.automations import (
        AUTOMATION_RUN_STATS_RECENT_LIMIT,
        get_automation_run_stats,
    )

    history_size = AUTOMATION_RUN_STATS_RECENT_LIMIT * 5
    _add_finished_runs(fresh_db, due_forecast_automation, history_size)
    fresh_db.session.remove()
    automation = fresh_db.session.scalars(select(Automation)).one()

    statements: list[str] = []

    def record_statement(conn, cursor, statement, parameters, context, executemany):
        statements.append(" ".join(statement.split()))

    event.listen(Engine, "before_cursor_execute", record_statement)
    try:
        stats = get_automation_run_stats(automation)
    finally:
        event.remove(Engine, "before_cursor_execute", record_statement)

    # The counts cover the whole history, even though it was never all loaded.
    assert stats["total"] == history_size
    assert stats["dispatch"] == {
        "queued": history_size // 2,
        "failed": history_size // 2,
    }
    assert stats["execution"] == {
        "succeeded": history_size // 2,
        "pending": history_size // 2,
    }
    assert len(stats["recent-runs"]) == AUTOMATION_RUN_STATS_RECENT_LIMIT
    assert stats["latest-run"] == stats["recent-runs"][0]
    # The most recent runs are the ones described, newest first.
    scheduled_times = [run["scheduled-at"] for run in stats["recent-runs"]]
    assert scheduled_times == sorted(scheduled_times, reverse=True)

    # Counting happens in the database, and the runs that are read are limited,
    # so no query may select whole run rows without a limit on how many.
    run_selects = [s for s in statements if "FROM automation_run " in s]
    unbounded = [s for s in run_selects if "count(" not in s and "LIMIT" not in s]
    assert not unbounded, f"a query reads the whole run history: {unbounded}"
    # Two aggregates, the limited read of recent runs, and one eager load per child relationship.
    assert len(statements) <= 6, f"{len(statements)} queries: {statements}"


def _add_partially_queued_run(
    db, automation: Automation, automation_type: str, scheduled_at: datetime
) -> AutomationRun:
    """Give an automation a run whose previous dispatch stopped halfway, with its claim released."""
    run = AutomationRun(
        automation=automation,
        scheduled_at=scheduled_at,
        revision=automation.revision,
        automation_type=automation_type,
        generator_id=automation.generator_id,
        dispatch_state="partially_queued",
        execution_state="pending",
        attempt_count=1,
        parameters=dict(automation.parameters),
        plan={},
    )
    db.session.add(run)
    db.session.commit()
    return run


def test_a_schedule_run_is_dispatched_a_second_time_as_a_forecast_run_is(
    fresh_db, due_forecast_automation, freeze_server_now
):
    """Both kinds of run resume where they stopped, now that a schedule run's jobs carry IDs derived from the run.

    They used to differ: a schedule run's jobs got a fresh ID on every dispatch, so a retry could not tell
    an already queued schedule from a missing one, and such a run was recorded and reported but left where it failed.
    """
    from flexmeasures.data.services.automations import (
        get_dispatchable_automation_runs,
    )

    freeze_server_now(datetime(2026, 8, 5, 2, 0, tzinfo=timezone.utc))
    forecast_run = _add_partially_queued_run(
        fresh_db,
        due_forecast_automation,
        "forecasting",
        datetime(2026, 8, 5, 1, 15, tzinfo=timezone.utc),
    )
    schedule_run = _add_partially_queued_run(
        fresh_db,
        due_forecast_automation,
        "scheduling",
        datetime(2026, 8, 5, 1, 30, tzinfo=timezone.utc),
    )

    claimed_ids = {
        claimed.run.id for claimed in get_dispatchable_automation_runs(owner="runner:1")
    }

    assert forecast_run.id in claimed_ids
    assert schedule_run.id in claimed_ids


@pytest.mark.parametrize(
    "automation_type, expect_retried", [("reporting", True), ("gone-plugin", False)]
)
def test_a_run_of_another_type_is_dispatched_a_second_time_if_its_type_is_installed(
    fresh_db,
    due_forecast_automation,
    freeze_server_now,
    automation_type,
    expect_retried,
):
    """A report run is dispatched again as a forecast run is, and a run of a type whose plugin is gone is left where it failed."""
    from flexmeasures.data.services.automations import (
        get_dispatchable_automation_runs,
    )

    freeze_server_now(datetime(2026, 8, 5, 2, 0, tzinfo=timezone.utc))
    run = _add_partially_queued_run(
        fresh_db,
        due_forecast_automation,
        automation_type,
        datetime(2026, 8, 5, 1, 15, tzinfo=timezone.utc),
    )

    claimed_ids = {
        claimed.run.id for claimed in get_dispatchable_automation_runs(owner="runner:1")
    }

    assert (run.id in claimed_ids) == expect_retried


def test_report_runs_that_failed_before_the_upgrade_are_not_dispatched_again(
    fresh_db, due_forecast_automation, freeze_server_now
):
    """The migration counts their attempts as used up, as they may be old, and leaves forecast runs and waiting runs alone."""
    from importlib import util
    from pathlib import Path

    import flexmeasures
    from flexmeasures.data.services.automations import (
        get_dispatchable_automation_runs,
    )

    path = (
        Path(flexmeasures.__file__).parent
        / "data/migrations/versions/c4b8e1f72a96_leave_failed_report_and_plugin_runs_as_they_are.py"
    )
    spec = util.spec_from_file_location("use_up_attempts_migration", path)
    migration = util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    freeze_server_now(datetime(2026, 8, 5, 2, 0, tzinfo=timezone.utc))
    runs = {
        name: _add_partially_queued_run(
            fresh_db,
            due_forecast_automation,
            automation_type,
            datetime(2026, 8, 5, 1, minute, tzinfo=timezone.utc),
        )
        for name, automation_type, minute in [
            ("report", "reporting", 15),
            ("waiting report", "reporting", 20),
            ("forecast", "forecasting", 25),
        ]
    }
    runs["waiting report"].dispatch_state = "waiting"
    fresh_db.session.commit()

    migration.use_up_dispatch_attempts(fresh_db.session.connection())
    fresh_db.session.commit()
    fresh_db.session.expire_all()

    assert {name: run.attempt_count for name, run in runs.items()} == {
        "report": 20,
        "waiting report": 1,
        "forecast": 1,
    }
    claimed_ids = {
        claimed.run.id for claimed in get_dispatchable_automation_runs(owner="runner:1")
    }
    assert runs["report"].id not in claimed_ids
    assert runs["forecast"].id in claimed_ids


def test_a_dispatch_that_keeps_failing_is_given_up_on(
    app, fresh_db, clean_redis, due_forecast_automation, mocker, freeze_server_now
):
    """A run whose dispatch keeps failing is attempted a few times, further apart each time, and then left alone.

    A dispatch which fails again on every attempt fails for a reason no retry fixes,
    so retrying it every minute would only record an attempt and an error every minute, for as long as the automation is active.
    """
    from flexmeasures.cli.jobs import run_automations
    from flexmeasures.data.services.automations import (
        AUTOMATION_RUN_MAX_DISPATCH_ATTEMPTS,
    )

    queue = app.queues["forecasting"]
    mocker.patch.object(
        queue, "enqueue_job", side_effect=RuntimeError("redis unavailable")
    )
    runner = app.test_cli_runner()
    now = datetime(2026, 8, 5, 1, 0, tzinfo=timezone.utc)

    runner.invoke(run_automations)
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    assert run.attempt_count == 1

    # A first failure is often a passing one, so the next runner picks the run straight up.
    freeze_server_now(now + timedelta(minutes=1))
    runner.invoke(run_automations)
    fresh_db.session.refresh(run)
    assert run.attempt_count == 2

    # From there on it waits out the delay each attempt earned, so half a minute later is too soon.
    freeze_server_now(now + timedelta(minutes=1, seconds=30))
    runner.invoke(run_automations)
    fresh_db.session.refresh(run)
    assert run.attempt_count == 2

    # Each attempt waits longer than the last, so stepping an hour ahead each time takes them all.
    for attempt_no in range(3, AUTOMATION_RUN_MAX_DISPATCH_ATTEMPTS + 1):
        freeze_server_now(now + timedelta(hours=attempt_no))
        runner.invoke(run_automations)
        fresh_db.session.refresh(run)
        assert run.attempt_count == attempt_no

    # Its attempts are used up, so a later runner leaves it where it is.
    freeze_server_now(now + timedelta(hours=12))
    runner.invoke(run_automations)
    fresh_db.session.refresh(run)
    assert run.attempt_count == AUTOMATION_RUN_MAX_DISPATCH_ATTEMPTS
    assert run.dispatch_state == "failed"


def test_a_job_that_left_redis_is_not_queued_again(
    app, fresh_db, clean_redis, due_forecast_automation, mocker
):
    """A retry leaves a job the run already queued alone, also once Redis no longer holds it.

    Redis drops a job's hash once it has run, so asking Redis alone would have a retry create the same job again,
    under the same ID, and so compute the same forecast twice.
    """
    from flexmeasures.cli.jobs import run_automations
    from flexmeasures.data.models.automations import AutomationRunJob

    queue = app.queues["forecasting"]
    original_enqueue_job = queue.enqueue_job
    calls: list[str] = []

    def enqueue_once_then_fail(job):
        calls.append(job.id)
        if len(calls) == 1:
            return original_enqueue_job(job)
        raise RuntimeError("redis unavailable")

    patched = mocker.patch.object(
        queue, "enqueue_job", side_effect=enqueue_once_then_fail
    )
    runner = app.test_cli_runner()
    runner.invoke(run_automations)

    run = fresh_db.session.scalars(select(AutomationRun)).one()
    assert run.dispatch_state == "partially_queued"
    queued_intents = [
        intent for intent in run.job_intents if intent.status != "pending"
    ]
    assert queued_intents, "the first attempt queued nothing to hold on to"
    queued_job_id = queued_intents[0].rq_job_id

    # The job it queued has run since, so Redis no longer holds it.
    queue.connection.delete(f"rq:job:{queued_job_id}")
    assert not Job.exists(queued_job_id, connection=queue.connection)

    def enqueue_and_record(job):
        calls.append(job.id)
        return original_enqueue_job(job)

    patched.side_effect = enqueue_and_record
    calls.clear()
    runner.invoke(run_automations)

    assert (
        calls
    ), "the retry queued nothing at all, so it proves nothing about what it left alone"
    assert queued_job_id not in calls, "a job that had already run was queued again"
    fresh_db.session.refresh(run)
    assert run.dispatch_state == "queued"
    still_recorded = fresh_db.session.scalars(
        select(AutomationRunJob).filter_by(rq_job_id=queued_job_id)
    ).one()
    assert still_recorded.status != "pending"


def test_a_retry_that_plans_other_jobs_says_so(fresh_db, due_forecast_automation):
    """A retry has to plan the jobs the run was planned with, or its deterministic IDs say nothing about it."""
    from flexmeasures.data.services.automations import (
        AutomationRunPlanChanged,
        ensure_automation_run_job_intents,
    )

    run = _add_partially_queued_run(
        fresh_db,
        due_forecast_automation,
        "forecasting",
        datetime(2026, 8, 5, 1, 15, tzinfo=timezone.utc),
    )
    planned = [
        {
            "logical_job_key": "cycle-001",
            "rq_job_id": f"automation-run-{run.id}-cycle-001",
            "kind": "cycle",
            "queue": "forecasting",
        },
        {
            "logical_job_key": "cycle-002",
            "rq_job_id": f"automation-run-{run.id}-cycle-002",
            "kind": "cycle",
            "queue": "forecasting",
        },
    ]
    ensure_automation_run_job_intents(run.id, planned)

    # A job the run never had, as a shorter retrain frequency would plan.
    with pytest.raises(AutomationRunPlanChanged, match="cycle-003"):
        ensure_automation_run_job_intents(
            run.id,
            planned
            + [
                {
                    "logical_job_key": "cycle-003",
                    "rq_job_id": f"automation-run-{run.id}-cycle-003",
                    "kind": "cycle",
                    "queue": "forecasting",
                },
            ],
        )

    # And one of the run's jobs left out, which would stay pending for good while the run reports itself queued.
    with pytest.raises(AutomationRunPlanChanged, match="cycle-002"):
        ensure_automation_run_job_intents(run.id, planned[:1])


def test_a_claim_that_expired_while_waiting_its_turn_is_not_dispatched(
    fresh_db, due_forecast_automation, freeze_server_now
):
    """A runner working through a long batch checks its claim is still its own before dispatching a run.

    Every run of a batch is claimed up front, so the claim on the last of them can expire before its turn comes,
    and another runner may have taken it over by then.
    """
    from flexmeasures.data.services.automations import (
        AutomationRunClaimLost,
        ClaimedAutomationRun,
        claim_existing_automation_run,
        dispatch_automation_run,
    )

    freeze_server_now(datetime(2026, 8, 5, 2, 0, tzinfo=timezone.utc))
    run = _add_partially_queued_run(
        fresh_db,
        due_forecast_automation,
        "forecasting",
        datetime(2026, 8, 5, 1, 15, tzinfo=timezone.utc),
    )
    claimed = claim_existing_automation_run(run, owner="runner:1")
    assert claimed is not None
    first_owner = claimed.run.claim_owner

    # The batch took longer than the lease, and the next runner took this run over.
    freeze_server_now(datetime(2026, 8, 5, 2, 30, tzinfo=timezone.utc))
    taken_over = claim_existing_automation_run(claimed.run, owner="runner:2")
    assert taken_over is not None

    assert first_owner == "runner:1" and claimed.attempt.owner == "runner:1"

    # The first runner gets to this run at last, with the attempt it opened when it claimed it.
    with pytest.raises(AutomationRunClaimLost):
        dispatch_automation_run(
            ClaimedAutomationRun(run=claimed.run, attempt=claimed.attempt)
        )


def test_execution_ends_when_the_last_job_does(fresh_db, due_forecast_automation):
    """A run with a job still running has not ended yet, also when another of its jobs failed already."""
    from flexmeasures.data.services.automations import (
        ensure_automation_run_job_intents,
        mark_automation_job_queued,
        record_automation_job_failed,
        record_automation_job_started,
        record_automation_job_succeeded,
    )

    run = _add_partially_queued_run(
        fresh_db,
        due_forecast_automation,
        "forecasting",
        datetime(2026, 8, 5, 1, 15, tzinfo=timezone.utc),
    )
    specs = [
        {
            "logical_job_key": key,
            "rq_job_id": f"automation-run-{run.id}-{key}",
            "kind": "cycle",
            "queue": "forecasting",
        }
        for key in ("cycle-001", "cycle-002")
    ]
    ensure_automation_run_job_intents(run.id, specs)
    for spec in specs:
        mark_automation_job_queued(run.id, spec["logical_job_key"], spec["rq_job_id"])

    record_automation_job_started(run.id, "cycle-002")
    record_automation_job_failed(run.id, "cycle-001", RuntimeError("no prices"))
    fresh_db.session.refresh(run)
    assert run.execution_state == "failed"
    assert run.execution_completed_at is None, "the second cycle is still running"

    record_automation_job_succeeded(run.id, "cycle-002")
    fresh_db.session.refresh(run)
    assert run.execution_completed_at is not None


def test_a_job_failure_is_recorded_once(fresh_db, due_forecast_automation):
    """A job's failure reaches the run once, although both the job and its queue's exception handler report it."""
    from flexmeasures.data.services.automations import (
        ensure_automation_run_job_intents,
        mark_automation_job_queued,
        record_automation_job_failed,
    )

    run = _add_partially_queued_run(
        fresh_db,
        due_forecast_automation,
        "forecasting",
        datetime(2026, 8, 5, 1, 15, tzinfo=timezone.utc),
    )
    spec = {
        "logical_job_key": "cycle-001",
        "rq_job_id": f"automation-run-{run.id}-cycle-001",
        "kind": "cycle",
        "queue": "forecasting",
    }
    ensure_automation_run_job_intents(run.id, [spec])
    mark_automation_job_queued(run.id, spec["logical_job_key"], spec["rq_job_id"])

    record_automation_job_failed(run.id, "cycle-001", RuntimeError("no prices"))
    intent = next(i for i in run.job_intents if i.logical_job_key == "cycle-001")
    fresh_db.session.refresh(intent)
    failed_at, error = intent.finished_at, intent.last_error_message

    # The queue's exception handler reports the same failure afterwards.
    record_automation_job_failed(run.id, "cycle-001", RuntimeError("something else"))
    fresh_db.session.refresh(intent)
    assert intent.finished_at == failed_at
    assert intent.last_error_message == error


@pytest.mark.parametrize("checked", [True, False])
def test_a_forecast_cycle_records_only_on_the_sensors_its_automation_was_checked_against(
    app,
    fresh_db,
    clean_redis,
    due_forecast_automation,
    setup_fresh_test_forecast_data,
    monkeypatch,
    tmp_path,
    checked,
):
    """A cycle job queued by a forecast automation is refused before saving, when the sensor it records on was not checked.

    The computation itself is stubbed out, since what is under test is the check between computing and saving.
    Narrowing the automation's output sensors to none stands in for a sensor nobody was checked against.
    """
    import pandas as pd
    import timely_beliefs as tb

    from flexmeasures.cli.jobs import run_automations
    from flexmeasures.data.models.forecasting.pipelines.train_predict import (
        ForecastCycleResult,
        TrainPredictPipeline,
    )
    from flexmeasures.data.models.time_series import TimedBelief
    from flexmeasures.data.services import automations as automations_service
    from flexmeasures.data.services.forecasting import handle_forecasting_exception
    from flexmeasures.utils.job_utils import work_on_rq

    def compute_two_beliefs(pipeline, *args, **kwargs):
        sensor = pipeline._parameters["sensor_to_save"]
        model_path = tmp_path / "model.pkl"
        model_path.touch()
        data = tb.BeliefsDataFrame(
            [
                tb.TimedBelief(
                    sensor=sensor,
                    source=pipeline.forecast_source(),
                    event_start=pd.Timestamp("2026-08-05T01:00:00+00:00")
                    + i * sensor.event_resolution,
                    belief_time=pd.Timestamp("2026-08-05T01:00:00+00:00"),
                    event_value=float(i + 1),
                )
                for i in range(2)
            ]
        )
        return ForecastCycleResult(
            data=data, runtime=0.0, output_path=None, model_path=str(model_path)
        )

    monkeypatch.setattr(TrainPredictPipeline, "compute_cycle", compute_two_beliefs)
    if not checked:
        resolve = automations_service.resolve_automation_sensors

        def resolve_without_outputs(automation, automation_run=None):
            return {**resolve(automation, automation_run), "output_sensors": []}

        monkeypatch.setattr(
            automations_service, "resolve_automation_sensors", resolve_without_outputs
        )

    assert app.test_cli_runner().invoke(run_automations).exit_code == 0
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    cycle = next(i for i in run.job_intents if i.kind == "forecast-cycle")
    sensor_id = setup_fresh_test_forecast_data["solar-sensor"].id
    beliefs_before = fresh_db.session.scalars(
        select(TimedBelief).filter(TimedBelief.sensor_id == sensor_id)
    ).all()

    queue = app.queues["forecasting"]
    work_on_rq(queue, exc_handler=handle_forecasting_exception, job=cycle.rq_job_id)
    job = Job.fetch(cycle.rq_job_id, connection=queue.connection)
    beliefs_after = fresh_db.session.scalars(
        select(TimedBelief).filter(TimedBelief.sensor_id == sensor_id)
    ).all()

    if checked:
        assert job.is_finished, job.meta.get("exception")
        assert len(beliefs_after) == len(beliefs_before) + 2
    else:
        assert job.is_failed
        assert job.meta["exception"]["type"] == "GeneratorWritesUncheckedSensor"
        assert (
            f"automation {due_forecast_automation.id}"
            in job.meta["exception"]["message"]
        )
        assert str(sensor_id) in job.meta["exception"]["message"]
        assert len(beliefs_after) == len(beliefs_before)
