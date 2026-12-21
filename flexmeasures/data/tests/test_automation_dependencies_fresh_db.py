"""Automations that wait for the runs of other automations: validation, and how the runner holds, releases and skips their runs."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from marshmallow import ValidationError
from redis.exceptions import RedisError
from rq.job import Job, JobStatus
from sqlalchemy import select

from flexmeasures.data.automations import RunsRefused, register_automation_handler
from flexmeasures.data.models.automations import Automation, AutomationRun
from flexmeasures.data.models.user import Account, User
from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType
from flexmeasures.data.models.time_series import Sensor
from flexmeasures.data.services import automations as automation_services
from flexmeasures.data.services.automation_status import refresh_automation_status
from flexmeasures.data.services.automations import (
    create_automation,
    dispatch_automation_run,
    get_dispatchable_automation_runs,
    run_automation,
    get_chain_automations,
    get_upstream_ids_to_warn_about,
    get_upstream_warnings,
    plan_automation_chain,
    run_automation_chain,
    skip_stale_automation_runs,
    update_automation,
)
from flexmeasures.data.tests.plugins.mock_ingestion import (
    MockIngestionGenerator,
    __automation_types__,
)
from flexmeasures.utils.job_utils import work_on_rq

# Every automation here recurs hourly and was created well before the run at 01:00, which a runner ticking at 01:00 dispatches.
CREATED_AT = datetime(2026, 8, 5, 0, 0, tzinfo=timezone.utc)
SCHEDULED_AT = datetime(2026, 8, 5, 1, 0, tzinfo=timezone.utc)
TICK = datetime(2026, 8, 5, 1, 0, 30, tzinfo=timezone.utc)


@pytest.fixture
def ingestion_plugin(app, monkeypatch):
    monkeypatch.setattr(app, "automation_handlers", dict(app.automation_handlers))
    monkeypatch.setattr(
        app,
        "data_generators",
        {key: dict(value) for key, value in app.data_generators.items()},
    )
    register_automation_handler(app, __automation_types__[0])
    app.redis_connection.flushdb()
    yield
    app.redis_connection.flushdb()


@pytest.fixture
def failing_value(monkeypatch):
    """Have an ingestion job fail when its automation's parameters ask for a negative value."""
    compute = MockIngestionGenerator._compute

    def _compute(self, value):
        if value < 0:
            raise ValueError("The external system was unreachable.")
        return compute(self, value)

    monkeypatch.setattr(MockIngestionGenerator, "_compute", _compute)


@pytest.fixture
def make_automation(fresh_db, ingestion_plugin):
    """Create hourly ingestion automations on one asset, each due at 01:00, optionally waiting for others."""
    asset = GenericAsset(
        name="Dependency site",
        generic_asset_type=GenericAssetType(name="Dependency asset type"),
    )
    sensor = Sensor(name="measurement", generic_asset=asset, unit="kWh")
    fresh_db.session.add(sensor)
    fresh_db.session.commit()

    def _make_automation(
        name: str,
        depends_on: list[Automation] = (),
        allow_failure: bool = False,
        value: float = 1.0,
        cronstr: str = "0 * * * *",
        tz: str = "UTC",
    ) -> Automation:
        automation, _ = create_automation(
            asset=asset,
            name=name,
            cronstr=cronstr,
            timezone=tz,
            automation_type="mock-ingestion",
            config={"sensor": sensor.id},
            parameters={"value": value},
            dependencies=[
                {"upstream": upstream, "allow_failure": allow_failure}
                for upstream in depends_on
            ],
        )
        automation.created_at = CREATED_AT
        automation.revision_started_at = CREATED_AT
        automation.cursor = CREATED_AT
        fresh_db.session.commit()
        return automation

    return _make_automation


def _tick(now: datetime = TICK) -> dict[int, dict]:
    """Claim and dispatch what a runner would at this moment, dependents first, which is the order that makes them wait."""
    claimed_runs = get_dispatchable_automation_runs(now)
    claimed_runs.sort(key=lambda claimed: -claimed.run.automation_id)
    return {
        claimed.run.automation_id: dispatch_automation_run(claimed)
        for claimed in claimed_runs
    }


def _run_of(db, automation: Automation) -> AutomationRun:
    db.session.expire_all()
    return db.session.scalars(
        select(AutomationRun).where(AutomationRun.automation_id == automation.id)
    ).one()


def _work(app, run: AutomationRun) -> None:
    """Have a worker run the jobs a run recorded."""
    for intent in run.job_intents:
        work_on_rq(
            app.queues[intent.queue],
            job=Job.fetch(intent.rq_job_id, connection=app.redis_connection),
        )


def test_a_dependent_run_waits_and_then_runs_once_its_upstream_run_succeeded(
    fresh_db, app, make_automation
):
    """The dependent run queues nothing while the upstream job runs, and its job is queued as soon as that job succeeded."""
    snapper = make_automation("Snap meter readings")
    flows = make_automation("Compute flows", depends_on=[snapper])

    returns = _tick()

    assert returns[flows.id]["dispatch_state"] == "waiting"
    flows_run = _run_of(fresh_db, flows)
    assert flows_run.dispatch_state == "waiting"
    assert flows_run.job_intents == []
    assert flows_run.claim_owner is None
    snapper_run = _run_of(fresh_db, snapper)
    assert flows_run.plan["upstream-runs"] == [
        {
            "automation": snapper.id,
            "allow-failure": False,
            "due-at": SCHEDULED_AT.isoformat(),
            "run": snapper_run.id,
            "state": "pending",
            "summary": f"Snap meter readings (automation {snapper.id}, run {snapper_run.id}) has yet to end.",
        }
    ]

    _work(app, snapper_run)

    flows_run = _run_of(fresh_db, flows)
    assert flows_run.dispatch_state == "queued"
    assert [intent.status for intent in flows_run.job_intents] == ["queued"]
    assert [attempt.outcome for attempt in flows_run.attempts] == ["waiting", "queued"]
    _work(app, flows_run)
    assert _run_of(fresh_db, flows).execution_state == "succeeded"


def test_a_dependent_run_is_skipped_when_its_upstream_run_failed(
    fresh_db, app, make_automation, failing_value
):
    """Without allowing for failure, a failed upstream run ends the dependent run without queueing anything, and says why."""
    snapper = make_automation("Snap meter readings", value=-1)
    flows = make_automation("Compute flows", depends_on=[snapper])
    _tick()

    _work(app, _run_of(fresh_db, snapper))

    flows_run = _run_of(fresh_db, flows)
    assert flows_run.execution_state == "skipped"
    assert flows_run.execution_completed_at is not None
    assert flows_run.dispatch_completed_at is not None
    assert flows_run.job_intents == []
    assert flows_run.last_error_type == "UpstreamRunFailed"
    assert flows_run.last_error_message == (
        f"Skipped: Snap meter readings (automation {snapper.id}, run {_run_of(fresh_db, snapper).id}) failed."
    )
    queued_for = {
        Job.fetch(job_id, connection=app.redis_connection).meta["trigger"][
            "automation_id"
        ]
        for job_id in app.queues["ingestion"].job_ids
    }
    assert flows.id not in queued_for


def test_a_dependent_run_that_allows_for_failure_runs_anyway(
    fresh_db, app, make_automation, failing_value
):
    """Allowing for failure, the dependent run still waits for the upstream run, and then goes ahead although it failed."""
    snapper = make_automation("Snap meter readings", value=-1)
    flows = make_automation("Compute flows", depends_on=[snapper], allow_failure=True)
    assert _tick()[flows.id]["dispatch_state"] == "waiting"

    _work(app, _run_of(fresh_db, snapper))

    flows_run = _run_of(fresh_db, flows)
    assert flows_run.dispatch_state == "queued"
    assert len(flows_run.job_intents) == 1


def test_a_skip_cascades_down_a_chain(fresh_db, app, make_automation, failing_value):
    """A run skipped for a failed upstream run did not deliver its own results, so what waits for it is skipped, too."""
    snapper = make_automation("Snap meter readings", value=-1)
    flows = make_automation("Compute flows", depends_on=[snapper])
    totals = make_automation("Sum flows", depends_on=[flows])
    returns = _tick()
    assert returns[totals.id]["dispatch_state"] == "waiting"

    _work(app, _run_of(fresh_db, snapper))

    assert _run_of(fresh_db, flows).execution_state == "skipped"
    assert _run_of(fresh_db, totals).execution_state == "skipped"


def _kill_job_as_rq_finds_it(app, job: Job) -> None:
    """Leave a job as RQ does when the work-horse running it was killed, so that it never got to report."""
    job.set_status(JobStatus.FAILED)


def _lose_job(app, job: Job) -> None:
    """Have a job leave Redis without a trace, as when its hash expired."""
    job.delete()


def _abandon_job(app, job: Job) -> None:
    """Leave a job as a worker does that disappeared altogether: started, with a heartbeat that lapsed long ago."""
    job.set_status(JobStatus.STARTED)
    app.queues["ingestion"].remove(job.id)
    app.redis_connection.zadd(
        app.queues["ingestion"].started_job_registry.key,
        {f"{job.id}:execution": 1},
    )


@pytest.mark.parametrize(
    "end_job, error_type",
    [(_kill_job_as_rq_finds_it, None), (_lose_job, "JobLost"), (_abandon_job, None)],
)
@pytest.mark.parametrize("on_demand", [False, True])
def test_a_killed_job_ends_its_run_and_what_waits_for_it(
    fresh_db, app, make_automation, end_job, error_type, on_demand
):
    """A job that gets killed cannot say so, so the runner finds out, and what waits for its run is not left waiting forever."""
    snapper = make_automation("Snap meter readings")
    flows = make_automation("Compute flows", depends_on=[snapper])
    totals = make_automation("Sum flows", depends_on=[flows])
    if on_demand:
        runs, returns, _ = run_automation_chain(snapper, "downstream", now=TICK)
        dependent_runs = runs[1:]
        snapper_run = fresh_db.session.get(AutomationRun, returns["run_id"])
    else:
        _tick()
        snapper_run = _run_of(fresh_db, snapper)
        dependent_runs = [_run_of(fresh_db, flows), _run_of(fresh_db, totals)]
    run_id, dependent_run_ids = snapper_run.id, [run.id for run in dependent_runs]
    intent = snapper_run.job_intents[0]
    # The worker got this far before it died.
    automation_services.record_automation_job_started(run_id, intent.logical_job_key)
    end_job(app, Job.fetch(intent.rq_job_id, connection=app.redis_connection))

    # The next tick finds out, before any scheduled run is due again.
    report = []
    get_dispatchable_automation_runs(
        datetime(2026, 8, 5, 0, 30, tzinfo=timezone.utc) if on_demand else TICK,
        report=report,
    )

    # Which it reports, so a runner's log does not say that nothing happened.
    assert [(event["run"].id, event["event"]) for event in report] == [
        (run_id, "reconciled"),
        *[(dependent_run_id, "released") for dependent_run_id in dependent_run_ids],
    ]
    assert report[1]["message"].startswith("Skipped: Snap meter readings")
    fresh_db.session.expire_all()
    snapper_run = fresh_db.session.get(AutomationRun, run_id)
    assert snapper_run.execution_state == "failed"
    assert snapper_run.execution_completed_at is not None
    if error_type is not None:
        assert snapper_run.last_error_type == error_type
    for dependent_run_id in dependent_run_ids:
        assert (
            fresh_db.session.get(AutomationRun, dependent_run_id).execution_state
            == "skipped"
        )


def test_a_job_that_times_out_after_recording_its_success_still_succeeded(
    fresh_db, app, make_automation, monkeypatch
):
    """Releasing what waits for a run happens in the job that ended it, and failing there, as on a timeout, keeps the run's success."""
    snapper = make_automation("Snap meter readings")
    flows = make_automation("Compute flows", depends_on=[snapper])
    _tick()
    snapper_run = _run_of(fresh_db, snapper)
    intent = snapper_run.job_intents[0]
    with monkeypatch.context() as patch:
        # The job's time runs out while it releases what waits for its run.
        patch.setattr(
            automation_services,
            "release_automation_runs_waiting_for",
            lambda run: None,
        )
        automation_services.record_automation_job_succeeded(
            snapper_run.id, intent.logical_job_key
        )
    automation_services._record_automation_job_failure(
        snapper_run.id, intent.logical_job_key, "JobTimeoutException", "Timed out."
    )

    assert _run_of(fresh_db, snapper).execution_state == "succeeded"
    _tick(datetime(2026, 8, 5, 1, 1, 30, tzinfo=timezone.utc))
    assert _run_of(fresh_db, flows).dispatch_state == "queued"


def test_an_abandoned_run_on_demand_ends_and_so_does_what_waits_for_it(
    fresh_db, app, make_automation
):
    """A chain recorded on demand, whose first run nobody went on to queue, is ended by the runner once the claim on it expires."""
    snapper = make_automation("Snap meter readings")
    flows = make_automation("Compute flows", depends_on=[snapper])
    # Whoever asked for the chain went down between recording its runs and queueing the first one.
    runs, _ = automation_services._start_on_demand_runs(
        [snapper, flows], SCHEDULED_AT, "api-process", TICK
    )
    snapper_run, flows_run = runs[snapper.id], runs[flows.id]

    report = []
    get_dispatchable_automation_runs(TICK + timedelta(minutes=5), report=report)
    assert report == []
    assert _states(fresh_db, [snapper_run])[snapper.id] == ("claimed", "pending")

    get_dispatchable_automation_runs(TICK + timedelta(minutes=11), report=report)

    assert [(event["run"].id, event["event"]) for event in report] == [
        (snapper_run.id, "abandoned"),
        (flows_run.id, "released"),
    ]
    assert _states(fresh_db, [snapper_run, flows_run]) == {
        snapper.id: ("failed", "pending"),
        flows.id: ("queued", "skipped"),
    }


@pytest.mark.parametrize(
    "status", [JobStatus.QUEUED, JobStatus.STARTED, JobStatus.DEFERRED]
)
def test_a_job_that_has_yet_to_end_is_left_alone(
    fresh_db, app, make_automation, status
):
    """However long a job takes, the runner does not call it over, and what waits for its run goes on waiting."""
    snapper = make_automation("Snap meter readings")
    flows = make_automation("Compute flows", depends_on=[snapper])
    _tick()
    snapper_run = _run_of(fresh_db, snapper)
    job = Job.fetch(
        snapper_run.job_intents[0].rq_job_id, connection=app.redis_connection
    )
    job.set_status(status)

    _tick(datetime(2026, 8, 5, 6, 0, 30, tzinfo=timezone.utc))

    fresh_db.session.expire_all()
    assert _run_at(fresh_db, snapper, SCHEDULED_AT).execution_completed_at is None
    assert _run_at(fresh_db, flows, SCHEDULED_AT).dispatch_state == "waiting"


def test_the_runner_looks_up_unfinished_jobs_on_each_tick(
    fresh_db, app, make_automation
):
    """Nothing else would notice that a job was killed, so a tick has to."""
    snapper = make_automation("Snap meter readings")
    flows = make_automation("Compute flows", depends_on=[snapper])
    _tick()
    Job.fetch(
        _run_of(fresh_db, snapper).job_intents[0].rq_job_id,
        connection=app.redis_connection,
    ).set_status(JobStatus.FAILED)

    _tick(datetime(2026, 8, 5, 1, 1, 30, tzinfo=timezone.utc))

    assert _run_of(fresh_db, snapper).execution_state == "failed"
    assert _run_of(fresh_db, flows).execution_state == "skipped"


def test_a_job_that_finished_without_reporting_counts_as_succeeded(
    fresh_db, app, make_automation
):
    """A worker can go down between a job finishing and its report, which is no reason to skip what waits for it."""
    snapper = make_automation("Snap meter readings")
    flows = make_automation("Compute flows", depends_on=[snapper])
    _tick()
    snapper_run = _run_of(fresh_db, snapper)
    Job.fetch(
        snapper_run.job_intents[0].rq_job_id, connection=app.redis_connection
    ).set_status(JobStatus.FINISHED)

    _tick(datetime(2026, 8, 5, 1, 1, 30, tzinfo=timezone.utc))

    assert _run_of(fresh_db, snapper).execution_state == "succeeded"
    assert _run_of(fresh_db, flows).dispatch_state == "queued"


def test_a_runner_goes_on_without_redis_when_looking_up_unfinished_jobs(
    fresh_db, app, make_automation, monkeypatch
):
    """Not being able to reach Redis says nothing about a job, so its run stays as it is, for the next tick to look at."""
    snapper = make_automation("Snap meter readings")
    _tick()

    def unreachable(*args, **kwargs):
        raise RedisError("Connection refused")

    monkeypatch.setattr(Job, "fetch_many", unreachable)
    automation_services.reconcile_unfinished_automation_jobs()

    assert _run_of(fresh_db, snapper).execution_completed_at is None


def test_a_waiting_run_whose_release_was_missed_is_picked_up_by_the_next_tick(
    fresh_db, app, make_automation, monkeypatch
):
    """Should the upstream run end without releasing its dependents, the runner dispatches them on its next tick."""
    snapper = make_automation("Snap meter readings")
    flows = make_automation("Compute flows", depends_on=[snapper])
    _tick()
    with monkeypatch.context() as patch:
        patch.setattr(
            automation_services,
            "release_automation_runs_waiting_for",
            lambda run: None,
        )
        _work(app, _run_of(fresh_db, snapper))
    assert _run_of(fresh_db, flows).dispatch_state == "waiting"

    returns = _tick(datetime(2026, 8, 5, 1, 1, 30, tzinfo=timezone.utc))

    assert returns[flows.id]["dispatch_state"] == "queued"
    assert _run_of(fresh_db, flows).dispatch_state == "queued"


def test_a_waiting_run_stays_waiting_on_a_tick_while_its_upstream_run_is_pending(
    fresh_db, app, make_automation
):
    """The runner leaves a waiting run alone for as long as the run it waits for has not ended."""
    snapper = make_automation("Snap meter readings")
    flows = make_automation("Compute flows", depends_on=[snapper])
    _tick()

    assert _tick(datetime(2026, 8, 5, 1, 1, 30, tzinfo=timezone.utc)) == {}
    assert _run_of(fresh_db, flows).dispatch_state == "waiting"


def test_a_run_whose_upstream_automation_passed_over_that_time_is_skipped(
    fresh_db, make_automation
):
    """An upstream automation that moved past the scheduled time without a run there will never produce the input, so the run is skipped."""
    snapper = make_automation("Snap meter readings")
    flows = make_automation("Compute flows", depends_on=[snapper])
    # As if the upstream automation's missed run at 01:00 were left out by a bounded catch-up.
    snapper.cursor = SCHEDULED_AT
    fresh_db.session.commit()

    returns = _tick()

    assert returns[flows.id]["dispatch_state"] == "skipped"
    assert _run_of(fresh_db, flows).plan["upstream-runs"][0]["state"] == "passed-over"
    assert returns[flows.id]["message"] == (
        f"Skipped: Snap meter readings (automation {snapper.id}) did not run at 2026-08-05 01:00 UTC."
    )


@pytest.mark.parametrize("reset", ["reactivated", "new cron string"])
def test_a_run_goes_ahead_when_its_upstream_automation_was_reset_after_that_time(
    fresh_db, make_automation, freeze_server_now, reset
):
    """A reset recurrence is not due at the times before the reset, so what waits for it goes ahead, rather than being skipped until its next run."""
    snapper = make_automation("Snap meter readings", cronstr="0 0 * * *")
    flows = make_automation("Compute flows", depends_on=[snapper])
    if reset == "reactivated":
        snapper.active = False
        fresh_db.session.commit()
    freeze_server_now(datetime(2026, 8, 5, 0, 30, tzinfo=timezone.utc))
    if reset == "reactivated":
        update_automation(snapper, active=True)
    else:
        update_automation(snapper, cronstr="1 0 * * *")
    fresh_db.session.commit()

    returns = _tick()

    assert returns[flows.id]["dispatch_state"] == "queued"
    upstream = _run_of(fresh_db, flows).plan["upstream-runs"][0]
    assert upstream["state"] == "not-scheduled"
    due = "00:00" if reset == "reactivated" else "00:01"
    assert upstream["summary"].endswith(
        f"was not due at 2026-08-05 {due} UTC, as its recurrence was reset after that."
    )


@pytest.mark.parametrize("upstream_fails", [False, True])
def test_a_run_waits_for_the_run_its_upstream_automation_caught_up_with(
    fresh_db, app, make_automation, failing_value, upstream_fails
):
    """After an outage, missed upstream runs are coalesced into the latest one, which a run waiting for an earlier one waits for instead."""
    puller = make_automation(
        "Pull meter data", cronstr="*/15 * * * *", value=-1 if upstream_fails else 1
    )
    puller.cursor = datetime(2026, 8, 5, 0, 45, tzinfo=timezone.utc)
    fresh_db.session.commit()
    forecast = make_automation("Forecast", depends_on=[puller])

    # The runner comes back at 01:16, so the puller's run at 01:00 is coalesced into the one at 01:15.
    returns = _tick(datetime(2026, 8, 5, 1, 16, 30, tzinfo=timezone.utc))
    assert returns[forecast.id]["dispatch_state"] == "waiting"
    catch_up_run = _run_at(
        fresh_db, puller, datetime(2026, 8, 5, 1, 15, tzinfo=timezone.utc)
    )
    _tick(datetime(2026, 8, 5, 1, 17, 30, tzinfo=timezone.utc))
    assert _run_at(fresh_db, forecast, SCHEDULED_AT).plan["upstream-runs"][0][
        "summary"
    ] == (
        f"Pull meter data (automation {puller.id}, run {catch_up_run.id}), which caught up with its run due at 2026-08-05 01:00 UTC, has yet to end."
    )

    _work(app, catch_up_run)

    forecast_run = _run_at(fresh_db, forecast, SCHEDULED_AT)
    if upstream_fails:
        assert forecast_run.execution_state == "skipped"
    else:
        assert forecast_run.dispatch_state == "queued"
        _work(app, forecast_run)
        assert _run_at(fresh_db, forecast, SCHEDULED_AT).execution_state == (
            "succeeded"
        )


def test_a_run_goes_ahead_without_an_inactive_upstream_automation(
    fresh_db, make_automation
):
    """An upstream automation that was never going to run at that time is left out, and the record says so."""
    snapper = make_automation("Snap meter readings")
    flows = make_automation("Compute flows", depends_on=[snapper])
    snapper.active = False
    fresh_db.session.commit()

    returns = _tick()

    assert returns[flows.id]["dispatch_state"] == "queued"
    assert _run_of(fresh_db, flows).plan["upstream-runs"] == [
        {
            "automation": snapper.id,
            "allow-failure": False,
            "due-at": SCHEDULED_AT.isoformat(),
            "run": None,
            "state": "not-scheduled",
            "summary": f"Snap meter readings (automation {snapper.id}) is inactive, so it was not due at 2026-08-05 01:00 UTC.",
        }
    ]


def test_a_run_on_demand_does_not_wait(fresh_db, app, make_automation):
    """Running an automation on demand means running it now, so it does not wait for the automations it depends on."""
    snapper = make_automation("Snap meter readings")
    flows = make_automation("Compute flows", depends_on=[snapper])

    returns = run_automation(flows)

    assert returns["n_jobs"] == 1
    assert app.queues["ingestion"].count == 1


def _run_at(db, automation: Automation, scheduled_at: datetime) -> AutomationRun:
    db.session.expire_all()
    return db.session.scalars(
        select(AutomationRun).where(
            AutomationRun.automation_id == automation.id,
            AutomationRun.scheduled_at == scheduled_at,
        )
    ).one()


def test_an_hourly_run_waits_for_the_upstream_run_due_at_its_own_time(
    fresh_db, app, make_automation
):
    """An hourly automation can wait for one that recurs every 15 minutes, and its run at 01:00 waits for the upstream run due at 01:00."""
    puller = make_automation("Pull meter data", cronstr="*/15 * * * *")
    # Only the upstream run at 01:00 is due, rather than those at 00:15, 00:30 and 00:45, too.
    puller.cursor = datetime(2026, 8, 5, 0, 45, tzinfo=timezone.utc)
    fresh_db.session.commit()
    forecast = make_automation("Forecast", depends_on=[puller])

    returns = _tick()

    assert returns[forecast.id]["dispatch_state"] == "waiting"
    puller_run = _run_at(fresh_db, puller, SCHEDULED_AT)
    upstream = _run_at(fresh_db, forecast, SCHEDULED_AT).plan["upstream-runs"][0]
    assert (upstream["due-at"], upstream["run"]) == (
        SCHEDULED_AT.isoformat(),
        puller_run.id,
    )

    _work(app, puller_run)

    assert _run_at(fresh_db, forecast, SCHEDULED_AT).dispatch_state == "queued"


@pytest.mark.parametrize("upstream_fails", [False, True])
def test_a_quarter_hourly_run_waits_for_the_latest_hourly_upstream_run(
    fresh_db, app, make_automation, failing_value, upstream_fails
):
    """A run every 15 minutes waits for the latest run of an hourly upstream automation.

    Its runs at 01:00 and 01:15 both wait for the upstream run due at 01:00, and both are released once that one ended.
    """
    quarter_past = datetime(2026, 8, 5, 1, 15, tzinfo=timezone.utc)
    puller = make_automation("Pull meter data", value=-1 if upstream_fails else 1)
    forecast = make_automation("Forecast", depends_on=[puller], cronstr="*/15 * * * *")
    forecast.cursor = datetime(2026, 8, 5, 0, 45, tzinfo=timezone.utc)
    fresh_db.session.commit()

    _tick()
    returns = _tick(datetime(2026, 8, 5, 1, 15, 30, tzinfo=timezone.utc))

    assert returns[forecast.id]["dispatch_state"] == "waiting"
    later_run = _run_at(fresh_db, forecast, quarter_past)
    assert later_run.plan["upstream-runs"][0]["due-at"] == SCHEDULED_AT.isoformat()

    _work(app, _run_at(fresh_db, puller, SCHEDULED_AT))

    expected = "skipped" if upstream_fails else "succeeded"
    for scheduled_at in (SCHEDULED_AT, quarter_past):
        run = _run_at(fresh_db, forecast, scheduled_at)
        if not upstream_fails:
            assert run.dispatch_state == "queued"
            _work(app, run)
            run = _run_at(fresh_db, forecast, scheduled_at)
        assert run.execution_state == expected


@pytest.mark.parametrize("upstream_fails", [False, True])
def test_running_a_chain_on_demand(
    fresh_db, app, make_automation, failing_value, upstream_fails
):
    """Run an automation on demand along with what waits for it: each run waits for the one before it, and a failure skips the rest."""
    snapper = make_automation("Snap meter readings", value=-1 if upstream_fails else 1)
    flows = make_automation("Compute flows", depends_on=[snapper])
    totals = make_automation("Sum flows", depends_on=[flows])
    # An inactive automation does not run, and neither does what only waits for it.
    paused = make_automation("Paused", depends_on=[snapper])
    paused.active = False
    waits_for_paused = make_automation("Waits for paused", depends_on=[paused])
    fresh_db.session.commit()

    runs, returns, excluded = run_automation_chain(snapper, "downstream", now=TICK)
    dependent_runs = runs[1:]

    assert [(step.id, reason) for step, reason in excluded] == [
        (paused.id, "It is inactive."),
        (waits_for_paused.id, "Waits for Paused, which does not run."),
    ]
    assert [run.automation_id for run in dependent_runs] == [flows.id, totals.id]
    assert [run.dispatch_state for run in dependent_runs] == ["waiting", "waiting"]
    snapper_run = fresh_db.session.get(AutomationRun, returns["run_id"])
    assert snapper_run.trigger == "on-demand"
    assert dependent_runs[1].plan["chain-upstream-runs"] == [
        {"automation": flows.id, "run": dependent_runs[0].id}
    ]
    # Their recurrence is left alone.
    assert {snapper.cursor, flows.cursor, totals.cursor} == {CREATED_AT}

    _work(app, snapper_run)
    if upstream_fails:
        for run in dependent_runs:
            assert _run_at(fresh_db, run.automation, SCHEDULED_AT).execution_state == (
                "skipped"
            )
        return
    flows_run = _run_at(fresh_db, flows, SCHEDULED_AT)
    assert flows_run.dispatch_state == "queued"
    assert _run_at(fresh_db, totals, SCHEDULED_AT).dispatch_state == "waiting"
    _work(app, flows_run)
    totals_run = _run_at(fresh_db, totals, SCHEDULED_AT)
    assert totals_run.dispatch_state == "queued"
    _work(app, totals_run)
    assert _run_at(fresh_db, totals, SCHEDULED_AT).execution_state == "succeeded"


def _states(fresh_db, runs: list[AutomationRun]) -> dict[int, tuple[str, str]]:
    fresh_db.session.expire_all()
    return {
        run.automation_id: (run.dispatch_state, run.execution_state) for run in runs
    }


def test_running_with_upstream_works_its_way_down_and_stops_at_the_automation(
    fresh_db, app, make_automation
):
    """What an automation waits for runs first, what waits for it does not run, and neither does a branch next to it."""
    snapper = make_automation("Snap meter readings")
    flows = make_automation("Compute flows", depends_on=[snapper])
    totals = make_automation("Sum flows", depends_on=[flows])
    make_automation("Sum further", depends_on=[totals])
    make_automation("Side branch", depends_on=[snapper])

    runs, _, not_running = run_automation_chain(totals, "upstream", now=TICK)

    assert [run.automation_id for run in runs] == [snapper.id, flows.id, totals.id]
    assert not_running == []
    assert [run.trigger for run in runs] == ["on-demand"] * 3
    assert _states(fresh_db, runs) == {
        snapper.id: ("queued", "pending"),
        flows.id: ("waiting", "pending"),
        totals.id: ("waiting", "pending"),
    }
    assert {snapper.cursor, flows.cursor, totals.cursor} == {CREATED_AT}
    _work(app, runs[0])
    assert _states(fresh_db, runs)[flows.id][0] == "queued"
    assert _states(fresh_db, runs)[totals.id][0] == "waiting"
    _work(app, runs[1])
    _work(app, runs[2])
    assert _states(fresh_db, runs)[totals.id] == ("queued", "succeeded")


def test_running_with_upstream_starts_every_branch_and_waits_for_all_of_them(
    fresh_db, app, make_automation
):
    """Several branches lead up to an automation, each starting right away, and it runs once the last of them ended."""
    prices = make_automation("Pull prices")
    meters = make_automation("Pull meters")
    forecast = make_automation("Forecast", depends_on=[prices, meters])

    runs, _, _ = run_automation_chain(forecast, "upstream", now=TICK)

    assert _states(fresh_db, runs) == {
        prices.id: ("queued", "pending"),
        meters.id: ("queued", "pending"),
        forecast.id: ("waiting", "pending"),
    }
    by_automation = {run.automation_id: run for run in runs}
    _work(app, by_automation[prices.id])
    assert _states(fresh_db, runs)[forecast.id][0] == "waiting"
    _work(app, by_automation[meters.id])
    assert _states(fresh_db, runs)[forecast.id][0] == "queued"


@pytest.mark.parametrize("allow_failure", [False, True])
def test_a_failure_above_stops_an_automation_run_with_upstream(
    fresh_db, app, make_automation, failing_value, allow_failure
):
    """The automation is skipped if what it waits for failed, unless its dependency allows for that."""
    snapper = make_automation("Snap meter readings", value=-1)
    flows = make_automation(
        "Compute flows", depends_on=[snapper], allow_failure=allow_failure
    )

    runs, _, _ = run_automation_chain(flows, "upstream", now=TICK)
    _work(app, runs[0])

    assert _states(fresh_db, runs)[snapper.id][1] == "failed"
    assert _states(fresh_db, runs)[flows.id] == (
        ("queued", "pending") if allow_failure else ("queued", "skipped")
    )


def test_a_branch_can_be_excluded_from_a_run_with_upstream(
    fresh_db, app, make_automation
):
    """Leaving out an automation takes along what only it needs, which is said, and what waits for it goes ahead without it."""
    tariffs = make_automation("Pull tariffs")
    prices = make_automation("Compute prices", depends_on=[tariffs])
    meters = make_automation("Pull meters")
    forecast = make_automation("Forecast", depends_on=[prices, meters])

    runs, _, excluded = run_automation_chain(
        forecast, "upstream", exclude=[prices.id], now=TICK
    )

    assert [run.automation_id for run in runs] == [meters.id, forecast.id]
    assert [(step.id, reason) for step, reason in excluded] == [
        (prices.id, "You left it out."),
        (tariffs.id, "Only runs for Compute prices, which you left out."),
    ]
    _work(app, runs[0])
    assert _states(fresh_db, runs)[forecast.id][0] == "queued"


def test_what_may_not_run_is_reported_and_takes_along_what_is_above_it(
    fresh_db, make_automation
):
    """An automation that is inactive or not allowed does not run, and nothing would use the results of what is above it."""
    tariffs = make_automation("Pull tariffs")
    public = make_automation("Public prices", depends_on=[tariffs])
    paused = make_automation("Paused")
    paused.active = False
    meters = make_automation("Pull meters")
    forecast = make_automation("Forecast", depends_on=[public, paused, meters])

    chain, excluded = get_chain_automations(
        forecast, "upstream", may_run=lambda automation: automation.id != public.id
    )

    assert chain == [meters, forecast]
    assert {(step.id, reason) for step, reason in excluded} == {
        (public.id, "You may not run this automation."),
        (paused.id, "It is inactive."),
        (tariffs.id, "Only runs for Public prices, which does not run."),
    }


@pytest.mark.parametrize("released_by", ["upstream job", "runner tick"])
def test_an_inactive_automation_run_with_upstream_runs_once_they_ended(
    fresh_db, app, make_automation, monkeypatch, released_by
):
    """Inactive automations can be run on demand, which goes for one run with what is upstream of it, too."""
    snapper = make_automation("Snap meter readings")
    flows = make_automation("Compute flows", depends_on=[snapper])
    flows.active = False
    fresh_db.session.commit()

    runs, _, _ = run_automation_chain(flows, "upstream", now=TICK)
    with monkeypatch.context() as patch:
        if released_by == "runner tick":
            patch.setattr(
                automation_services,
                "release_automation_runs_waiting_for",
                lambda run: None,
            )
        _work(app, runs[0])
    if released_by == "runner tick":
        assert _states(fresh_db, runs)[flows.id][0] == "waiting"
        _tick(datetime(2026, 8, 5, 1, 1, 30, tzinfo=timezone.utc))

    assert _states(fresh_db, runs)[flows.id] == ("queued", "pending")


def test_deactivating_an_automation_cancels_its_waiting_runs(
    fresh_db, app, make_automation
):
    """A waiting run of a deactivated automation would go ahead late once it is reactivated, so it is canceled, and what waits for it goes ahead."""
    snapper = make_automation("Snap meter readings")
    flows = make_automation("Compute flows", depends_on=[snapper])
    totals = make_automation("Sum flows", depends_on=[flows])
    _tick()
    assert _run_of(fresh_db, flows).dispatch_state == "waiting"

    update_automation(flows, active=False)
    fresh_db.session.commit()
    _work(app, _run_of(fresh_db, snapper))

    flows_run = _run_of(fresh_db, flows)
    assert (flows_run.dispatch_state, flows_run.execution_state) == (
        "queued",
        "canceled",
    )
    assert "deactivated" in flows_run.last_error_message
    _tick(datetime(2026, 8, 5, 1, 1, 30, tzinfo=timezone.utc))
    totals_run = _run_of(fresh_db, totals)
    assert totals_run.dispatch_state == "queued"
    assert totals_run.plan["upstream-runs"][0]["state"] == "not-scheduled"


def test_a_run_skipped_by_the_catch_up_bound_does_not_stop_what_waits_for_it(
    fresh_db, app, make_automation
):
    """After a restart with a catch-up bound, a run waiting for an upstream run that the bound skipped goes ahead.

    The operator chose not to catch up on the upstream run, so the waiting run uses the results the upstream automation already has,
    as for an upstream automation that was deactivated, rather than being skipped as for one that failed.
    """
    prices = make_automation("Morning price check", cronstr="0 6 * * *")
    battery = make_automation("Battery schedule", depends_on=[prices])
    restart = datetime(2026, 8, 5, 8, 30, 30, tzinfo=timezone.utc)

    skipped = skip_stale_automation_runs(timedelta(minutes=60), restart)
    assert [run.automation_id for run in skipped] == [prices.id]
    _tick(restart)

    battery_run = _run_of(fresh_db, battery)
    assert battery_run.scheduled_at == datetime(2026, 8, 5, 8, tzinfo=timezone.utc)
    assert battery_run.dispatch_state == "queued"
    upstream = battery_run.plan["upstream-runs"][0]
    assert upstream["state"] == "not-scheduled"
    assert "catch-up bound" in upstream["summary"]


def test_a_chain_run_leaves_out_what_may_not_be_read(fresh_db, make_automation):
    """Another organisation's automation that waits for this one does not run, and its ID is not given away."""
    snapper = make_automation("Snap meter readings")
    flows = make_automation("Compute flows", depends_on=[snapper])
    operator_copy = make_automation("Operator's copy", depends_on=[snapper])

    runs, _, excluded = run_automation_chain(
        snapper,
        "downstream",
        now=TICK,
        may_run=lambda automation: automation.id != operator_copy.id,
        may_read=lambda automation: automation.id != operator_copy.id,
    )

    assert [run.automation_id for run in runs] == [snapper.id, flows.id]
    assert excluded == []


def test_an_automation_without_upstream_automations_just_runs(
    fresh_db, app, make_automation
):
    snapper = make_automation("Snap meter readings")

    runs, _, _ = run_automation_chain(snapper, "upstream", now=TICK)

    assert [run.automation_id for run in runs] == [snapper.id]
    assert _states(fresh_db, runs)[snapper.id][0] == "queued"


def test_the_plan_of_a_run_says_what_will_and_what_will_not_run(
    fresh_db, make_automation
):
    """A plan lists the automations in the order they run, and says why one does not, leaving out one that may not be read."""
    public = make_automation("Public prices")
    meters = make_automation("Pull meters")
    forecast = make_automation("Forecast", depends_on=[public, meters])
    schedule = make_automation("Schedule", depends_on=[forecast])

    plan = plan_automation_chain(
        forecast,
        "upstream",
        may_read=lambda automation: automation.id != public.id,
        may_run=lambda automation: automation.id != public.id,
    )

    assert plan["excluded"] == []
    assert [step["automation"] for step in plan["steps"]] == [meters.id, forecast.id]
    assert plan["steps"][1]["waits-for"] == [meters.id]
    assert plan["steps"][1]["name"] == "Forecast"

    downwards = plan_automation_chain(
        forecast,
        "downstream",
        may_read=lambda automation: True,
        may_run=lambda automation: automation.id != schedule.id,
    )
    assert [step["automation"] for step in downwards["steps"]] == [forecast.id]
    assert [step["automation"] for step in downwards["excluded"]] == [schedule.id]
    # What the user may read says when it last succeeded, which it has not yet.
    assert downwards["excluded"][0]["last-succeeded-at"] is None
    assert downwards["excluded"][0]["waited-for-by"] == []


def test_a_plan_says_how_what_does_not_run_relates_to_the_steps(
    fresh_db, make_automation
):
    """A step lists what it waits for that does not run, too, and what is left out along with it is listed, naming only what may be read."""
    snapper = make_automation("Snap meter readings")
    solar = make_automation("Solar forecast", depends_on=[snapper])
    prices = make_automation("Check day-ahead prices")
    other = make_automation("Operator's prices")
    schedule = make_automation("Battery schedule", depends_on=[solar, prices, other])

    plan = plan_automation_chain(
        schedule,
        "upstream",
        exclude=[solar.id],
        may_read=lambda automation: automation.id != other.id,
        may_run=lambda automation: automation.id not in (prices.id, other.id),
    )

    assert [step["automation"] for step in plan["steps"]] == [schedule.id]
    # The operator's automation may not be read, so it shows nowhere.
    assert plan["steps"][0]["waits-for"] == [solar.id, prices.id]
    assert [
        (step["automation"], step["reason"], step["waited-for-by"])
        for step in plan["excluded"]
    ] == [
        (solar.id, "You left it out.", [schedule.id]),
        (prices.id, "You may not run this automation.", [schedule.id]),
        (snapper.id, "Only runs for Solar forecast, which you left out.", []),
    ]

    # Downstream, what only waits for an automation that does not run is taken along, too.
    report = make_automation("Battery report", depends_on=[schedule])
    downwards = plan_automation_chain(
        prices, "downstream", may_run=lambda automation: automation.id != schedule.id
    )
    assert [(step["automation"], step["reason"]) for step in downwards["excluded"]] == [
        (schedule.id, "You may not run this automation."),
        (report.id, "Waits for Battery schedule, which does not run."),
    ]


def test_a_plan_says_when_an_excluded_automation_last_succeeded(
    fresh_db, app, make_automation
):
    """What waits for an excluded automation goes by the results it last produced, so the plan says when that was."""
    snapper = make_automation("Snap meter readings")
    flows = make_automation("Compute flows", depends_on=[snapper])
    _tick()
    _work(app, _run_of(fresh_db, snapper))
    snapper_run = _run_of(fresh_db, snapper)
    assert snapper_run.execution_state == "succeeded"

    plan = plan_automation_chain(flows, "upstream", exclude=[snapper.id])

    assert plan["excluded"][0]["last-succeeded-at"] == (
        snapper_run.execution_completed_at.isoformat()
    )
    assert plan["excluded"][0]["waited-for-by"] == [flows.id]


def test_a_plan_lists_a_diamond_in_the_order_it_runs(fresh_db, make_automation):
    """An automation comes after everything it waits for, also where it is reached sooner along another path."""
    prices = make_automation("Pull prices")
    tariffs = make_automation("Compute tariffs", depends_on=[prices])
    # Forecast reaches prices directly and through tariffs, so prices and tariffs are equally near to it.
    forecast = make_automation("Forecast", depends_on=[prices, tariffs])

    plan = plan_automation_chain(forecast, "upstream")
    assert [step["automation"] for step in plan["steps"]] == [
        prices.id,
        tariffs.id,
        forecast.id,
    ]
    plan = plan_automation_chain(prices, "downstream")
    assert [step["automation"] for step in plan["steps"]] == [
        prices.id,
        tariffs.id,
        forecast.id,
    ]


def test_a_chain_run_on_demand_and_a_scheduled_run_keep_apart(
    fresh_db, app, make_automation
):
    """Runs on demand can share a minute with the scheduled runs, and a scheduled run only ever waits for a scheduled upstream run."""
    snapper = make_automation("Snap meter readings")
    flows = make_automation("Compute flows", depends_on=[snapper])
    _tick()

    _, returns, _ = run_automation_chain(snapper, "downstream", now=TICK)
    on_demand_snapper_run = fresh_db.session.get(AutomationRun, returns["run_id"])
    _work(app, on_demand_snapper_run)

    fresh_db.session.expire_all()
    runs = fresh_db.session.scalars(
        select(AutomationRun).where(AutomationRun.automation_id == flows.id)
    ).all()
    states = {run.trigger: run.dispatch_state for run in runs}
    assert states == {"schedule": "waiting", "on-demand": "queued"}


def test_automations_waiting_for_each_other_can_change_their_schedules(
    fresh_db, make_automation
):
    """Runs wait for the latest upstream run due at or before their own time, so either automation can move to another schedule."""
    snapper = make_automation("Snap meter readings")
    flows = make_automation("Compute flows", depends_on=[snapper])

    update_automation(snapper, cronstr="*/15 * * * *")
    update_automation(flows, cronstr="5 * * * *")
    fresh_db.session.commit()

    assert (snapper.cronstr, flows.cronstr) == ("*/15 * * * *", "5 * * * *")
    assert _dependency_ids(fresh_db, flows) == [snapper.id]


def test_cycles_and_self_dependencies_are_refused(fresh_db, make_automation):
    """An automation that ends up waiting for itself would never run."""
    snapper = make_automation("Snap meter readings")
    flows = make_automation("Compute flows", depends_on=[snapper])
    totals = make_automation("Sum flows", depends_on=[flows])

    with pytest.raises(ValidationError) as e:
        update_automation(snapper, dependencies=[{"upstream": totals}])
    assert "waiting for itself" in str(e.value.messages["depends-on"])
    with pytest.raises(ValidationError):
        update_automation(snapper, dependencies=[{"upstream": snapper}])
    fresh_db.session.rollback()
    assert _dependency_ids(fresh_db, snapper) == []


def test_deleting_an_upstream_automation_drops_the_dependency(
    fresh_db, make_automation
):
    snapper = make_automation("Snap meter readings")
    flows = make_automation("Compute flows", depends_on=[snapper])

    fresh_db.session.delete(snapper)
    fresh_db.session.commit()

    assert _dependency_ids(fresh_db, flows) == []


def _dependency_ids(db, automation: Automation) -> list[int]:
    db.session.expire_all()
    return [
        dependency.upstream_id
        for dependency in db.session.get(Automation, automation.id).dependencies
    ]


def test_upstream_warnings_for_upstream_automations_that_did_not_run(
    fresh_db, make_automation
):
    """One that has yet to run leaves the runs waiting for it without its results, and so does an inactive one, which the warning tells apart."""
    snapper = make_automation("Snap meter readings")
    prices = make_automation("Pull prices")
    prices.active = False
    flows = make_automation("Compute flows", depends_on=[snapper, prices])

    warnings = get_upstream_warnings(flows, [snapper.id, prices.id])

    assert [(w["automation"], w["problem"]) for w in warnings] == [
        (snapper.id, "never-succeeded"),
        (prices.id, "inactive"),
    ]
    assert warnings[0]["last-succeeded-at"] is None
    assert warnings[0]["message"] == (
        f"Snap meter readings (automation {snapper.id}) has not run yet,"
        " so this automation's runs go ahead without its results until it first runs."
    )
    assert warnings[1]["message"] == (
        f"Pull prices (automation {prices.id}) is inactive, so this automation's runs go ahead without its results."
    )
    # Only the upstream automations asked about are looked at, such as the ones just added.
    assert get_upstream_warnings(flows, [prices.id]) == [warnings[1]]
    assert get_upstream_warnings(flows, []) == []


@pytest.mark.parametrize(
    "allow_failure, problem, message",
    [
        (
            False,
            "latest-run-failed",
            "The latest run of Snap meter readings (automation {id}) failed."
            " Until it succeeds, the runs of this automation are skipped.",
        ),
        (
            True,
            "never-succeeded",
            "Snap meter readings (automation {id}) has not succeeded yet,"
            " so this automation's runs go ahead without its results until it does.",
        ),
    ],
)
def test_upstream_warning_for_an_upstream_automation_whose_run_failed(
    fresh_db, app, make_automation, failing_value, allow_failure, problem, message
):
    """A failed latest run gets the runs waiting for it skipped, unless its failure is allowed for, in which case they go ahead without its results."""
    snapper = make_automation("Snap meter readings", value=-1)
    _tick()
    _work(app, _run_of(fresh_db, snapper))
    assert _run_of(fresh_db, snapper).execution_state == "failed"
    flows = make_automation(
        "Compute flows", depends_on=[snapper], allow_failure=allow_failure
    )

    warnings = get_upstream_warnings(flows, [snapper.id])

    assert [(w["problem"], w["message"]) for w in warnings] == [
        (problem, message.format(id=snapper.id))
    ]


@pytest.mark.parametrize("allow_failure", [False, True])
def test_upstream_warning_after_an_upstream_automation_succeeded(
    fresh_db, app, make_automation, failing_value, allow_failure
):
    """Once it succeeded, only a failed latest run is warned about, and not where its failure is allowed for, which is what that asks for."""
    snapper = make_automation("Snap meter readings")
    _tick()
    _work(app, _run_of(fresh_db, snapper))
    flows = make_automation(
        "Compute flows", depends_on=[snapper], allow_failure=allow_failure
    )
    assert get_upstream_warnings(flows, [snapper.id]) == []

    snapper.parameters = {"value": -1}
    fresh_db.session.commit()
    _tick(TICK + timedelta(hours=1))
    latest_run = fresh_db.session.scalars(
        select(AutomationRun)
        .where(AutomationRun.automation_id == snapper.id)
        .order_by(AutomationRun.scheduled_at.desc())
    ).first()
    _work(app, latest_run)
    assert latest_run.execution_state == "failed"

    warnings = get_upstream_warnings(flows, [snapper.id])

    if allow_failure:
        assert warnings == []
    else:
        assert [w["problem"] for w in warnings] == ["latest-run-failed"]
        assert warnings[0]["last-succeeded-at"] is not None


def test_an_edit_warns_about_an_upstream_automation_whose_failure_it_no_longer_allows_for(
    fresh_db, app, make_automation, failing_value
):
    """No longer allowing for the failure of an upstream automation whose latest run failed gets the runs waiting for it skipped, so that is warned about, too."""
    snapper = make_automation("Snap meter readings", value=-1)
    _tick()
    _work(app, _run_of(fresh_db, snapper))
    other = make_automation("Pull prices")
    flows = make_automation("Compute flows", depends_on=[snapper], allow_failure=True)

    def edit(dependencies: list[dict]) -> list[int]:
        waited_for = {d.upstream_id: d.allow_failure for d in flows.dependencies}
        update_automation(flows, dependencies=dependencies)
        return get_upstream_ids_to_warn_about(flows, waited_for)

    # Leaving the dependency as it is, or adding another one, does not repeat the warning about it.
    assert edit([{"upstream": snapper, "allow_failure": True}]) == []
    assert edit(
        [
            {"upstream": snapper, "allow_failure": True},
            {"upstream": other, "allow_failure": True},
        ]
    ) == [other.id]
    # No longer allowing for its failure does warn, as its failed run now gets the runs waiting for it skipped.
    assert edit([{"upstream": snapper, "allow_failure": False}]) == [snapper.id]
    assert [w["problem"] for w in get_upstream_warnings(flows, [snapper.id])] == [
        "latest-run-failed"
    ]
    # Allowing for it again calls for no warning.
    assert edit([{"upstream": snapper, "allow_failure": True}]) == []


@pytest.mark.parametrize("prior_success", [False, True])
def test_no_failed_run_warning_for_a_run_skipped_by_the_catch_up_bound(
    fresh_db, app, make_automation, prior_success
):
    """A run skipped for being older than a runner's catch-up bound does not stop what waits for it, so it is not warned about as a failed run.

    The runs waiting for it go ahead on the results the upstream automation already has
    (see `test_a_run_skipped_by_the_catch_up_bound_does_not_stop_what_waits_for_it`).
    """
    prices = make_automation("Pull prices")
    if prior_success:
        _tick()
        _work(app, _run_of(fresh_db, prices))
        assert _run_of(fresh_db, prices).execution_state == "succeeded"
    restart = datetime(2026, 8, 5, 8, 30, 30, tzinfo=timezone.utc)
    skipped = skip_stale_automation_runs(timedelta(minutes=10), restart)
    assert [run.automation_id for run in skipped] == [prices.id]
    assert skipped[0].execution_state == "skipped"
    battery = make_automation("Battery schedule", depends_on=[prices])

    warnings = get_upstream_warnings(battery, [prices.id])

    assert [w["problem"] for w in warnings] == (
        [] if prior_success else ["never-succeeded"]
    )


def test_no_failed_run_warning_for_a_failed_run_on_demand(
    fresh_db, app, make_automation, failing_value
):
    """A scheduled run waits for the scheduled runs of the automations it depends on, so a failed run on demand of one of those is not warned about."""
    snapper = make_automation("Snap meter readings")
    _tick()
    _work(app, _run_of(fresh_db, snapper))
    snapper.parameters = {"value": -1}
    fresh_db.session.commit()
    _, returns, _ = run_automation_chain(
        snapper, "downstream", now=TICK + timedelta(minutes=5)
    )
    on_demand_run = fresh_db.session.get(AutomationRun, returns["run_id"])
    _work(app, on_demand_run)
    assert on_demand_run.trigger == "on-demand"
    assert on_demand_run.execution_state == "failed"
    flows = make_automation("Compute flows", depends_on=[snapper])

    assert get_upstream_warnings(flows, [snapper.id]) == []


def test_no_failed_run_warning_for_a_run_from_before_an_edit_of_the_upstream_automation(
    fresh_db, app, make_automation, failing_value
):
    """An edit starts a new revision, whose runs have yet to show whether it fixed things, so a failed run from before is not warned about as such."""
    snapper = make_automation("Snap meter readings", value=-1)
    _tick()
    _work(app, _run_of(fresh_db, snapper))
    assert _run_of(fresh_db, snapper).execution_state == "failed"
    update_automation(snapper, parameters={"value": 1})
    fresh_db.session.commit()
    flows = make_automation("Compute flows", depends_on=[snapper])

    warnings = get_upstream_warnings(flows, [snapper.id])

    assert [(w["problem"], w["message"]) for w in warnings] == [
        (
            "never-succeeded",
            f"Snap meter readings (automation {snapper.id}) has not succeeded yet,"
            " so this automation's runs go ahead without its results until it does.",
        )
    ]


def _refuse_runs_of(db, automation: Automation) -> None:
    """Have an automation run as an inactive user, so that its status says its runs are refused."""
    user = User(
        username="Gone",
        email="gone@seita.nl",
        password="secret",
        fs_uniquifier="gone",
        active=False,
        account=Account(name="Gone's organisation"),
    )
    db.session.add(user)
    db.session.flush()
    automation.execution_user_id = user.id
    refresh_automation_status(automation)
    db.session.commit()
    assert automation.status == "runs-refused"


@pytest.mark.parametrize(
    "allow_failure, consequence",
    [
        (False, "Until they can start, the runs of this automation are skipped."),
        (
            True,
            "Until they can start, the runs of this automation go ahead without its results.",
        ),
    ],
)
def test_upstream_warning_for_an_upstream_automation_whose_runs_are_refused(
    fresh_db, app, make_automation, allow_failure, consequence
):
    """An upstream automation whose runs are refused, though it has not run since, is warned about with the reason its status gives."""
    snapper = make_automation("Snap meter readings")
    _refuse_runs_of(fresh_db, snapper)
    flows = make_automation(
        "Compute flows", depends_on=[snapper], allow_failure=allow_failure
    )

    warnings = get_upstream_warnings(flows, [snapper.id])

    assert [(w["problem"], w["message"]) for w in warnings] == [
        (
            "runs-refused",
            f"The runs of Snap meter readings (automation {snapper.id}) are refused: {snapper.status_message} {consequence}",
        )
    ]
    assert "missing or inactive" in warnings[0]["message"]


@pytest.mark.parametrize("allow_failure", [False, True])
def test_upstream_warning_for_refused_runs_after_an_upstream_automation_succeeded(
    fresh_db, app, make_automation, allow_failure
):
    """Refused runs are warned about though the latest run succeeded, as the next ones cannot start, unless failure is allowed for, which they then go ahead on."""
    snapper = make_automation("Snap meter readings")
    _tick()
    _work(app, _run_of(fresh_db, snapper))
    assert _run_of(fresh_db, snapper).execution_state == "succeeded"
    _refuse_runs_of(fresh_db, snapper)
    flows = make_automation(
        "Compute flows", depends_on=[snapper], allow_failure=allow_failure
    )

    warnings = get_upstream_warnings(flows, [snapper.id])

    assert [w["problem"] for w in warnings] == (
        [] if allow_failure else ["runs-refused"]
    )


def test_a_run_waiting_for_an_automation_whose_runs_are_refused_is_skipped(
    fresh_db, app, make_automation
):
    """What the warning about refused runs says: the runs waiting for that automation are skipped."""
    snapper = make_automation("Snap meter readings")
    _refuse_runs_of(fresh_db, snapper)
    flows = make_automation("Compute flows", depends_on=[snapper])

    # Like a runner, go on with the other runs when one's dispatch is refused.
    for claimed in sorted(
        get_dispatchable_automation_runs(TICK),
        key=lambda claimed: -claimed.run.automation_id,
    ):
        try:
            dispatch_automation_run(claimed)
        except RunsRefused:
            fresh_db.session.rollback()
    _tick(TICK + timedelta(minutes=1))

    assert _run_of(fresh_db, snapper).dispatch_state == "failed"
    assert _run_of(fresh_db, snapper).last_error_type == "RunsRefused"
    assert _run_of(fresh_db, flows).execution_state == "skipped"
    assert _run_of(fresh_db, flows).last_error_type == "UpstreamRunFailed"
