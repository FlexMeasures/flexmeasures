"""
CLI commands for controlling jobs
"""

from __future__ import annotations

import os
import random
import string
import sys
import time
from datetime import datetime, timedelta
from traceback import StackSummary
from types import TracebackType
from itertools import islice
from typing import Callable, Iterable, Iterator, Type

import click
from flask import current_app as app
from flask.cli import with_appcontext
from rq import Queue, Worker, SimpleWorker
from rq.job import Job, JobStatus, NoSuchJobError
from rq.utils import str_to_date
from rq.registry import (
    BaseRegistry,
    CanceledJobRegistry,
    DeferredJobRegistry,
    FailedJobRegistry,
    FinishedJobRegistry,
    ScheduledJobRegistry,
    StartedJobRegistry,
)
from marshmallow import ValidationError
from redis import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import configure_mappers
from tabulate import tabulate
import pandas as pd

from flexmeasures.data import db
from flexmeasures.data.models.audit_log import AssetAuditLog
from flexmeasures.data.models.automations import Automation
from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.schemas import AssetIdField, SensorIdField
from flexmeasures.data.schemas.automations import AutomationIdField
from werkzeug.exceptions import Forbidden

from flexmeasures.data.automations import RunsRefused
from flexmeasures.data.services.automations import (
    AutomationSensorsUnknown,
    AutomationRunClaimLost,
    DIRECT_RUN_OF,
    direct_run_of_automation_job,
    dispatch_automation_run,
    floor_to_minute,
    format_automation_time,
    get_dispatchable_automation_runs,
    run_automation_chain,
    skip_stale_automation_runs,
)
from flexmeasures.data.services.automation_status import (
    refresh_unknown_automation_statuses,
)
from flexmeasures.data.services.automation_pruning import (
    prune_automation_runs_if_due,
)
from flexmeasures.data.services.data_sources import (
    find_duplicate_sources,
    find_referenced_source_ids,
)
from flexmeasures.data.services.scheduling import handle_scheduling_exception
from flexmeasures.data.services.forecasting import handle_forecasting_exception
from flexmeasures.utils.job_utils import work_on_rq
from flexmeasures.cli.utils import LoggedClickExceptionGroup, MsgStyle
from flexmeasures.utils.flexmeasures_inflection import (
    join_words_into_a_list,
    pluralize,
)
from flexmeasures.utils.time_utils import server_now
from flexmeasures.data.services.utils import (
    failed_job_exc_info,
    job_status_description,
    store_job_exception,
)

REGISTRY_MAP = dict(
    canceled=CanceledJobRegistry,
    deferred=DeferredJobRegistry,
    failed=FailedJobRegistry,
    finished=FinishedJobRegistry,
    started=StartedJobRegistry,
    scheduled=ScheduledJobRegistry,
)

# Queues with an exception handler of their own; jobs on other queues use handle_worker_exception.
QUEUE_EXCEPTION_HANDLERS = dict(
    scheduling=handle_scheduling_exception,
    forecasting=handle_forecasting_exception,
)


# The largest --max-catchup, which keeps the bound within the range of a datetime.
MAX_CATCHUP_MINUTES = 60 * 24 * 366
# Jobs whose timestamps `flexmeasures jobs stats` reads from Redis in one round trip
JOB_TIMESTAMP_BATCH_SIZE = 500


@click.group("jobs", cls=LoggedClickExceptionGroup)
def fm_jobs():
    """FlexMeasures: Job queueing."""


@fm_jobs.command("run-automations")
@with_appcontext
@click.option(
    "--max-catchup",
    "max_catchup",
    type=click.IntRange(min=0, max=MAX_CATCHUP_MINUTES),
    default=None,
    help="Only catch up on a missed run scheduled at most this many minutes ago, counted in real minutes (at most a year)."
    " Older missed runs, and older runs a runner left before queueing any job, are skipped and recorded as such,"
    " and their automations resume on their next scheduled run. Critical automations are always caught up."
    " By default, missed runs are caught up however old they are.",
)
def run_automations(max_catchup: int | None):
    """
    Queue jobs for all automations that are due to run this minute.

    Each cron string is interpreted in the automation's timezone.
    Missed runs are caught up once, with several missed runs of the same automation coalesced into the latest one.
    Use --max-catchup to bound how old a missed run may be to still be caught up.
    Run this command once per minute (e.g. via cron):

    \b
        * * * * * flexmeasures jobs run-automations

    Durable automation run records claim each scheduled run and make queueing resumable.
    Failed dispatch attempts are retried safely by reusing the original run plan and deterministic job IDs.

    A run of an automation that depends on other automations waits for their latest runs due at or before its own scheduled time,
    and queues its jobs as soon as the last of them ended, or is skipped if one of them failed.
    This command also dispatches the waiting runs whose upstream runs ended without them being released.

    Once an hour, it also deletes the records of runs older than the FLEXMEASURES_AUTOMATION_DBLOGS_TTL setting allows.
    """
    now = floor_to_minute(server_now())
    if max_catchup is not None:
        for skipped in skip_stale_automation_runs(timedelta(minutes=max_catchup), now):
            automation = skipped.automation
            click.secho(
                f"Automation {automation.id} ('{automation.name}') run {skipped.id}, scheduled for {format_automation_time(automation, skipped.scheduled_at)}, is skipped, as it is more than {pluralize('minute', max_catchup, include_count=True)} old.",
                **MsgStyle.WARN,
            )
    report: list[dict] = []
    claimed_runs = get_dispatchable_automation_runs(now, report=report)
    # A killed job's run, or an abandoned run on demand, is failed here, which can skip or set off the runs waiting for it, too.
    for event in report:
        run = event["run"]
        failed = run.execution_state in ("failed", "skipped", "canceled")
        state = (
            run.execution_state
            if failed or event["event"] == "retried"
            else run.dispatch_state
        )
        click.secho(
            f"Automation {run.automation_id} ('{run.automation.name}') run {run.id}, scheduled for {format_automation_time(run.automation, run.scheduled_at)}, is {state}"
            + {
                "reconciled": ", as its job ended without saying so",
                "abandoned": ", as its dispatch was abandoned",
                "released": ", as the runs it waits for ended",
                "retried": ", as its failed jobs are retried",
                "retries-ended": ", as its failed jobs are not retried any more",
            }[event["event"]]
            + "."
            + (f" {event['message']}" if event["message"] else ""),
            **(MsgStyle.WARN if failed else MsgStyle.SUCCESS),
        )
    if not claimed_runs and not report:
        click.secho(f"No automations due at {now}.", **MsgStyle.SUCCESS)
    n_run, n_failed = _dispatch_claimed_runs(claimed_runs)
    # Once-off, after upgrading past the migration that added automation statuses: to be removed, see issue #2984.
    n_unknown = refresh_unknown_automation_statuses()
    if n_unknown:
        click.secho(
            f"Worked out the status of {pluralize('automation', n_unknown, include_count=True)} that had none yet.",
            **MsgStyle.SUCCESS,
        )
    _prune_automation_runs(now)
    if n_failed:
        click.secho(f"{n_run} automation(s) ran, {n_failed} failed.", **MsgStyle.ERROR)
        raise click.exceptions.Exit(1)


def _prune_automation_runs(now: datetime):
    """Delete the records of expired automation runs, if that is due.

    Dispatching went first, so that pruning never holds up a run;
    a pruning that fails is reported, and does not fail the command, as the runs it left are pruned on a later try.
    """
    try:
        n_pruned = prune_automation_runs_if_due(now)
    except (SQLAlchemyError, RedisError) as e:
        db.session.rollback()
        click.secho(f"Could not prune old automation runs: {e}", **MsgStyle.WARN)
        return
    if n_pruned:
        click.secho(
            f"Deleted the records of {n_pruned} automation run(s) older than their time-to-live.",
            **MsgStyle.SUCCESS,
        )


def _dispatch_claimed_runs(claimed_runs) -> tuple[int, int]:
    """Queue the jobs of each claimed run, and return how many runs were queued and how many failed."""
    n_run = 0
    n_failed = 0
    for claimed_run in claimed_runs:
        automation = claimed_run.run.automation
        try:
            returns = dispatch_automation_run(claimed_run)
            n_jobs = returns["n_jobs"]
            if returns.get("dispatch_state") in ("waiting", "skipped"):
                click.secho(
                    f"Automation {automation.id} ('{automation.name}') run {claimed_run.run.id}, scheduled for {format_automation_time(automation, claimed_run.run.scheduled_at)}, queued no jobs. {returns['message']}",
                    **(
                        MsgStyle.WARN
                        if returns["dispatch_state"] == "skipped"
                        else MsgStyle.SUCCESS
                    ),
                )
                n_run += 1
                continue
            n_already_queued = returns.get("n_jobs_already_queued", 0)
            already_queued = ""
            if n_already_queued and n_jobs:
                n_jobs -= n_already_queued
                already_queued = (
                    f" (an earlier attempt already queued {n_already_queued})"
                )
            click.secho(
                f"Automation {automation.id} ('{automation.name}') run {claimed_run.run.id} queued {n_jobs} {automation.type} job(s) for asset {automation.asset_id}{already_queued}, scheduled for {format_automation_time(automation, claimed_run.run.scheduled_at)}.",
                **MsgStyle.SUCCESS,
            )
            n_run += 1
        except AutomationRunClaimLost as e:
            # Another runner took this run over, which is how a long batch hands its tail on. Not this runner's failure.
            db.session.rollback()
            click.secho(str(e), **MsgStyle.WARN)
        except Exception as e:
            db.session.rollback()
            # The run records the refusal as it is; only this terminal hears how to take the runs over.
            reason = _with_run_as_hint(e) if isinstance(e, RunsRefused) else e
            click.secho(
                f"Automation {automation.id} ('{automation.name}') run {claimed_run.run.id} failed while dispatching attempt {claimed_run.attempt.attempt_no}: {reason}",
                **MsgStyle.ERROR,
            )
            n_failed += 1
    return n_run, n_failed


def _with_run_as_hint(refused: RunsRefused) -> str:
    """Add to a refused run how to take the runs over from the CLI, which only a terminal needs to hear."""
    return (
        f"{refused.refusal} Run it as someone who may with"
        f" `flexmeasures edit automation --id {refused.automation_id} --run-as <user id>`."
    )


@fm_jobs.command("run-automation")
@with_appcontext
@click.option(
    "--automation",
    "automation",
    type=AutomationIdField(),
    required=True,
    help="ID of the automation to run.",
)
@click.option(
    "--with-upstream",
    "with_upstream",
    is_flag=True,
    help="First run the active automations upstream of this one, which it waits for, directly or through others, and then this one,"
    " each once the runs it waits for ended, for instance to bring it up to date with what its results are based on.",
)
@click.option(
    "--with-downstream",
    "with_downstream",
    is_flag=True,
    help="Also run the active automations downstream of this one, which wait for it, directly or through others,"
    " each once the runs it waits for ended, for instance to re-run a chain after backfilling the data at its start.",
)
@click.option(
    "--exclude",
    "exclude",
    type=int,
    multiple=True,
    help="With --with-upstream or --with-downstream, the ID of an automation not to run, along with what can only be reached through it."
    " Use multiple times to exclude several.",
)
def run_one_automation(
    automation: Automation,
    with_upstream: bool = False,
    with_downstream: bool = False,
    exclude: tuple[int, ...] = (),
):
    """
    Queue the jobs for a single run of one automation, now.

    \b
        flexmeasures jobs run-automation --automation 4

    Use this to try out a new automation, to re-run one after fixing what made it fail,
    or to refresh its results after late input data arrived.
    The automation runs with the parameters it was created with,
    and the jobs it queues are recorded as its jobs, just like the jobs of a recurring run.

    This does not affect the automation's recurrence: its cursor stays where it was,
    so the next recurring run still happens as scheduled (see `flexmeasures jobs run-automations`).
    Inactive automations can be run this way, too, which is how you can try one out before activating it.
    A run on demand does not wait for the automations this one depends on, as it is meant to run now.

    With --with-upstream, the automations this one waits for run first, and this one runs once they ended;
    with --with-downstream, the automations that wait for this one run, too, once it ended.
    The included automations run in chain order: each waits for the runs asked for along with it,
    and is skipped if one of those failed, unless its dependency allows for failure:

    \b
        flexmeasures jobs run-automation --automation 4 --with-upstream
        flexmeasures jobs run-automation --automation 4 --with-upstream --exclude 2
        flexmeasures jobs run-automation --automation 4 --with-downstream
    """
    if with_upstream and with_downstream:
        raise click.UsageError("Use either --with-upstream or --with-downstream.")
    if exclude and not (with_upstream or with_downstream):
        raise click.UsageError(
            "--exclude goes along with --with-upstream or --with-downstream."
        )
    if with_upstream or with_downstream:
        _run_automation_chain(
            automation, "upstream" if with_upstream else "downstream", exclude
        )
        return
    try:
        # Recorded as a run on demand, so that it shows in the run history and counts for when the automation last succeeded.
        _, returns, _ = run_automation_chain(automation, None)
    except RunsRefused as e:
        db.session.rollback()
        click.secho(
            f"Automation {automation.id} ('{automation.name}') failed to queue jobs: {_with_run_as_hint(e)}",
            **MsgStyle.ERROR,
        )
        raise click.Abort()
    except (
        NotImplementedError,
        ValueError,
        ValidationError,
        AutomationSensorsUnknown,
        Forbidden,
    ) as e:
        db.session.rollback()
        click.secho(
            f"Automation {automation.id} ('{automation.name}') failed to queue jobs: {e}",
            **MsgStyle.ERROR,
        )
        raise click.Abort()
    if not returns or returns.get("job_id") is None:
        db.session.rollback()
        click.secho(
            (returns or {}).get("message")
            or f"Automation {automation.id} ('{automation.name}') did not queue any job.",
            **MsgStyle.ERROR,
        )
        raise click.Abort()
    n_jobs = returns.get("n_jobs")
    AssetAuditLog.add_record(
        automation.asset,
        f"Triggered a run of automation '{automation.name}' ({automation.id}) via CLI.",
    )
    db.session.commit()
    click.secho(
        f"Automation {automation.id} ('{automation.name}') queued {n_jobs} {automation.type} job(s) for asset {automation.asset_id}.",
        **MsgStyle.SUCCESS,
    )


def _run_automation_chain(
    automation: Automation, include: str, exclude: tuple[int, ...]
):
    """Run an automation along with what is upstream or downstream of it, and say what each of them does."""
    try:
        runs, returns, excluded = run_automation_chain(automation, include, exclude)
    except RunsRefused as e:
        db.session.rollback()
        click.secho(
            f"Automation {automation.id} ('{automation.name}') failed to queue jobs, so the automations waiting for it are skipped: {_with_run_as_hint(e)}",
            **MsgStyle.ERROR,
        )
        raise click.Abort()
    except (
        NotImplementedError,
        ValueError,
        ValidationError,
        AutomationSensorsUnknown,
        Forbidden,
    ) as e:
        db.session.rollback()
        click.secho(
            f"Automation {automation.id} ('{automation.name}') failed to queue jobs, so the automations waiting for it are skipped: {e}",
            **MsgStyle.ERROR,
        )
        raise click.Abort()
    for run in runs:
        AssetAuditLog.add_record(
            run.automation.asset,
            (
                f"Triggered a run of automation '{run.automation.name}' ({run.automation_id}) and of the automations {include} of it, via CLI."
                if run.automation_id == automation.id
                else f"Triggered a run of automation '{run.automation.name}' ({run.automation_id}), {include} of automation {automation.id}, via CLI."
            ),
        )
    db.session.commit()
    for run in runs:
        db.session.refresh(run)
        n_jobs = (
            f", with {pluralize('job', len(run.job_intents), include_count=True)}"
            if run.dispatch_state != "waiting"
            else ""
        )
        click.secho(
            f"Automation {run.automation_id} ('{run.automation.name}') run {run.id} is {run.dispatch_state}{n_jobs}"
            + (f" ({run.execution_state})" if run.execution_state == "skipped" else "")
            + ".",
            **(MsgStyle.WARN if run.execution_state == "skipped" else MsgStyle.SUCCESS),
        )
    if returns is not None and returns.get("job_id") is None and returns.get("message"):
        click.secho(returns["message"], **MsgStyle.WARN)
    for step, reason in excluded:
        click.secho(
            f"Automation {step.id} ('{step.name}') does not run. {reason}",
            **MsgStyle.WARN,
        )
    if len(runs) == 1 and not excluded:
        click.secho(
            f"No active automations are {include} of this one.", **MsgStyle.WARN
        )


@fm_jobs.command("stats")
@with_appcontext
@click.option(
    "--window",
    default=60,
    show_default=True,
    help="Look-back window (minutes) to estimate per-queue arrival rates, waiting times and service times.",
)
def stats(window: int):
    """
    Show estimated live statistics of the queueing system.

    Jobs are treated as customers in a multi-server queueing system.
    The averages are estimated from the recent jobs over a look-back window, using Little's law, and ignore variability.
    The jobs queued right now are shown apart from them, as a snapshot:
    a short burst of queued jobs says little about the average load, which is what decides whether more workers are needed.
    Future improvements may incorporate distributions and variability corrections for arrival and service rates.
    For example:
    - using Krämer/Langenbach-Belz to better estimate waiting times.
    - using Erlang-C to give a risk-averse overestimate of waiting times.

    \b
    Stats overall (averages over the window):
    -   ρ = utilisation, i.e. the share of the workers' time spent servicing jobs (consider scaling up the number of workers when close to or higher than 100%)
    -   L = average number of jobs in the system (being serviced or waiting in queue)
    -   m = total number of available workers (capacity to do work)

    \b
    Stats per queue (averages over the window):
    -   λ = arrival rate (estimated from enqueue timestamps)
    -   Wq = average time spent waiting in queue (measured on recently finished jobs)
    -   Ws = average time spent being serviced (measured on recently finished jobs)
    -   W = average time until a job is finished (Wq + Ws)
    -   Ls = average number of jobs being worked on at any given time, i.e. busy workers (λ·Ws)

    \b
    Stats per queue (snapshot, now):
    -   m = number of available workers listening to the queue
    -   queued = number of jobs waiting in the queue right now
    -   clear = estimated time for these workers to work through the jobs queued right now (queued·Ws/m), ignoring new arrivals and other queues

    Overall, ρ and L follow from the averages per queue:

        ρ = Σ Ls / m

        L = Σ λ·W

    """
    click.echo(
        f"Estimating averages using a {window}-minute historical window from the recent jobs on all queues & registries...  Use --help to read more."
    )

    now = server_now()
    cutoff = now - timedelta(minutes=window)

    workers = Worker.all(connection=app.redis_connection)
    m_total = len(workers)

    # FlexMeasures makes all queues available under app.queues
    Ls_i = []
    L_i = []
    average_rows = []
    snapshot_rows = []
    for queue_name, rq_queue in app.queues.items():
        # Snapshot: jobs waiting in the queue right now, and the workers listening to it
        queued_now = rq_queue.count
        m_queue = sum(1 for worker in workers if queue_name in worker.queue_names())

        # λ = jobs per second
        lambda_rate = _estimate_arrival_rate_all_registries(rq_queue, cutoff, window)
        # Average times spent waiting in queue and being serviced
        Wq, Ws = _estimate_waiting_and_service_times(rq_queue, cutoff)

        if lambda_rate > 0 and Wq is not None and Ws is not None:
            # Total time spent in system (waiting and being serviced)
            W = Wq + Ws
            # Ls = average jobs being worked on at any given time
            Ls = lambda_rate * Ws
            Ls_i.append(Ls)
            L_i.append(lambda_rate * W)
            average_rows.append(
                [
                    queue_name,
                    f"{lambda_rate:.4f}",
                    f"{Wq:.2f}",
                    f"{Ws:.2f}",
                    f"{W:.2f}",
                    f"{Ls:.2f}",
                ]
            )
        else:
            reason = (
                "no recent arrivals"
                if lambda_rate <= 0
                else "no recently finished jobs"
            )
            click.echo(f"{queue_name}: {reason} → cannot estimate timings.")
            average_rows.append([queue_name, f"{lambda_rate:.4f}", "—", "—", "—", "—"])

        if queued_now == 0:
            clear = f"{0:.2f}"
        elif m_queue == 0:
            clear = "no workers"
        elif Ws is None:
            clear = "—"
        else:
            clear = f"{queued_now * Ws / m_queue:.2f}"
        snapshot_rows.append([queue_name, str(m_queue), str(queued_now), clear])

    # Overall metrics (not per queue)
    # Busy workers, on average
    Ls_total = sum(Ls_i)
    # Jobs in the system, on average
    L_total = sum(L_i)
    # Utilisation
    rho_system = Ls_total / m_total if m_total > 0 else float("inf")

    average_headers = [
        "Queue",
        "λ (/s)\narrivals",
        "Wq (s)\nwaiting",
        "Ws (s)\nservicing",
        "W (s)\ntotal",
        "Ls\nbusy workers",
    ]
    snapshot_headers = [
        "Queue",
        "m\nworkers",
        "queued\njobs",
        "clear (s)\nestimate",
    ]

    click.secho(
        f"\nOverall: m={m_total}, L={L_total:.2f}, ρ={rho_system:.0%}\n",
        **(
            MsgStyle.SUCCESS
            if rho_system < 0.68
            else MsgStyle.WARN if rho_system < 0.95 else MsgStyle.ERROR
        ),
    )
    click.echo(f"Averages over the last {window} minutes:\n")
    # Keep the numbers as formatted above, aligned to the right
    click.echo(
        tabulate(
            average_rows,
            headers=average_headers,
            tablefmt="simple",
            disable_numparse=True,
            colalign=("left",) + ("right",) * (len(average_headers) - 1),
        )
    )
    click.echo(f"\nSnapshot at {now.isoformat(timespec='seconds')}:\n")
    click.echo(
        tabulate(
            snapshot_rows,
            headers=snapshot_headers,
            tablefmt="simple",
            disable_numparse=True,
            colalign=("left",) + ("right",) * (len(snapshot_headers) - 1),
        )
    )
    click.echo("\n")


def _estimate_arrival_rate_all_registries(
    queue: Queue, cutoff: datetime, window: int
) -> float:
    """
    Estimate arrival rate λ (jobs/sec) by counting all jobs belonging to the queue
    across all registries (waiting/deferred/scheduled/started/finished/failed/canceled).

    Only jobs with enqueued_at >= cutoff count toward recent arrivals.
    """
    registries = get_all_registries(queue)

    conn = queue.connection
    recent = 0

    for reg in registries:
        try:
            job_ids = reg.get_job_ids()
        except Exception:
            # some registries (rarely) may not implement get_job_ids cleanly
            continue

        # Scan newest → oldest
        for (enqueued_ts,) in _read_job_timestamps(
            conn, reversed(job_ids), ("enqueued_at",)
        ):
            if enqueued_ts is None:
                continue

            if enqueued_ts >= cutoff:
                recent += 1
            else:
                # Jobs only get older; stop early for this registry
                break

    return recent / float(window * 60)


def _estimate_waiting_and_service_times(
    queue: Queue, cutoff: datetime
) -> tuple[float, float] | tuple[None, None]:
    """
    Estimate the average waiting time and the average service time (seconds) using recently finished jobs.

    A job's waiting time runs from when it was enqueued until a worker started it,
    and its service time from then until it ended.
    Uses finished_job_registry and processes newest → oldest, up to the cutoff,
    so that the averages cover the whole look-back window, like the arrival rate.
    Returns (None, None) if no job finished since the cutoff.
    """
    reg = queue.finished_job_registry
    conn = queue.connection

    waiting_times = []
    service_times = []

    try:
        job_ids = reg.get_job_ids()
    except Exception:
        return None, None

    for enqueued_ts, started_ts, ended_ts in _read_job_timestamps(
        conn, reversed(job_ids), ("enqueued_at", "started_at", "ended_at")
    ):
        if started_ts is None or ended_ts is None:
            continue

        if ended_ts < cutoff:
            break

        service_time = (ended_ts - started_ts).total_seconds()
        if service_time < 0:
            continue
        service_times.append(service_time)
        if enqueued_ts is not None and enqueued_ts <= started_ts:
            waiting_times.append((started_ts - enqueued_ts).total_seconds())

    if not service_times:
        return None, None

    Ws = sum(service_times) / len(service_times)
    Wq = sum(waiting_times) / len(waiting_times) if waiting_times else 0.0
    return Wq, Ws


def _read_job_timestamps(
    conn: Redis,
    job_ids: Iterable[str],
    fields: tuple[str, ...],
    batch_size: int = JOB_TIMESTAMP_BATCH_SIZE,
) -> Iterator[tuple[datetime | None, ...]]:
    """
    Yield the given timestamp fields of each job, in the order of the job IDs.

    The fields are read in batches, with one pipeline of HMGET commands per batch,
    so a long registry costs one round trip to Redis per batch rather than one per job.
    Each timestamp is parsed as RQ itself parses it when it restores a job (see `rq.job.Job.restore`).
    A field that is missing, empty or unreadable (as for a job that expired) is yielded as None.
    The caller may stop early: batches that were not reached yet are not read.
    """
    job_ids = iter(job_ids)
    while batch := list(islice(job_ids, batch_size)):
        pipe = conn.pipeline(transaction=False)
        for job_id in batch:
            pipe.hmget(Job.key_for(job_id), fields)
        for values in pipe.execute():
            yield tuple(_parse_rq_timestamp(value) for value in values)


def _parse_rq_timestamp(value: bytes | None) -> datetime | None:
    """Parse a timestamp field of a job hash as RQ does, or return None if it is missing or unreadable."""
    if not value:
        return None
    try:
        return str_to_date(value)
    except (ValueError, UnicodeDecodeError):
        return None


@fm_jobs.command("run-job")
@with_appcontext
@click.option(
    "--job",
    "job_id",
    required=True,
    help="Job UUID of the job you want to run.",
)
@click.option(
    "--direct-run",
    "direct_run",
    is_flag=True,
    default=False,
    help="Perform the job in this process, rather than having a worker perform it, for debugging."
    " The job's function can look up its own job, so the access checks of an automation's job apply."
    " The job's status, result and registries are left as they were (so a failed job stays failed, and can be inspected again),"
    " and so are the jobs that depend on it."
    " An exception is raised here, with its traceback, rather than handed to the queue's exception handler, and the job's timeout does not apply."
    " Whatever the function itself does, such as saving a schedule, still happens."
    " For a job of an automation's run, a new run of that automation, on demand, records the direct run's start and outcome,"
    " marked as a direct run of the original run and job, while the original run is left as it was, and the runs waiting for it keep waiting."
    " That new run is not dispatched by a runner, and when it fails, it pages nobody and is left out of `flexmeasures monitor automations`.",
)
def run_job(job_id: str, direct_run: bool = False):
    """
    Run a single job, on the queue it was enqueued to.

    We use the app context to find out which redis queues to use.
    The job is performed once, by a worker on the job's own queue,
    so that the queue's exception handler applies and the job's registries are updated on that same queue.
    With --direct-run, the job is performed in this process instead, without a worker, for debugging: see the option's help.
    """
    try:
        job = Job.fetch(job_id, connection=app.redis_connection)
    except NoSuchJobError:
        click.secho(f"Job {job_id} not found.", **MsgStyle.ERROR)
        raise click.Abort()

    if direct_run:
        with direct_run_of_automation_job(job) as automation_run:
            if automation_run is not None:
                click.echo(
                    f"Recording this direct run on run {automation_run.id} of automation {automation_run.automation_id},"
                    f" leaving run {automation_run.plan[DIRECT_RUN_OF]['run']} as it was."
                )
            result = _perform_directly(job)
        click.echo(
            f"Job {job_id} finished (direct run; its status and registries are left as they were) with: {result}"
        )
        return

    try:
        queue = parse_queue_list(job.origin)[0]
    except ValueError as e:
        click.secho(
            f"{e} Job {job_id} belongs to a queue that FlexMeasures is not configured with. Available queues: {join_words_into_a_list(list(app.queues.keys()))}",
            **MsgStyle.ERROR,
        )
        raise click.Abort()

    # The worker performs the job, records its outcome and hands failures to the queue's exception handler.
    work_on_rq(queue, exc_handler=get_exception_handler(job.origin), job=job)
    click.echo(f"Job {job_id} finished with: {job.return_value(refresh=True)}")


def _perform_directly(job: Job):
    """Perform a job in this process, without a worker, and return its result.

    RQ's own `Job.perform` has the job's function find its job (see `rq.get_current_job`),
    while it leaves the job's status, result and registries alone, as only a worker records those.
    It also drops the job's expiry, which is put back afterwards, so that the job leaves Redis when it would have.
    """
    ttl = job.connection.ttl(job.key)
    started = time.monotonic()
    try:
        return job.perform()
    finally:
        if ttl > 0:
            # The job kept its key while it ran, so it expires right away if its time ran out meanwhile.
            remaining = ttl - int(time.monotonic() - started)
            job.connection.expire(job.key, max(remaining, 1))


@fm_jobs.command("inspect-job")
@with_appcontext
@click.option(
    "--job",
    "job_id",
    required=True,
    help="Job UUID of the job you want to inspect.",
)
def inspect_job(job_id: str):
    """
    Inspect a background job and print its current status, result and metadata.

    """
    try:
        job = Job.fetch(job_id, connection=app.redis_connection)
    except NoSuchJobError:
        click.secho(f"Job {job_id} not found.", fg="red")
        raise click.Abort()

    job_status = job.get_status()
    status_name = (
        job_status.name
        if isinstance(job_status, JobStatus)
        else str(job_status).upper()
    )
    try:
        result = job.return_value()
    except Exception:  # noqa: BLE001
        result = None

    exc_info = failed_job_exc_info(job)

    # Determine color for status based on job state
    if status_name == "FINISHED":
        status_style = MsgStyle.SUCCESS
    elif status_name == "FAILED":
        status_style = MsgStyle.ERROR
    elif status_name in ("QUEUED", "DEFERRED", "SCHEDULED", "STARTED"):
        status_style = MsgStyle.WARN
    elif status_name in ("STOPPED", "CANCELED"):
        status_style = MsgStyle.ERROR
    else:
        status_style = {}

    colored_status = click.style(status_name, **status_style)

    info_data = [
        ["Status", colored_status],
        ["Message", job_status_description(job)],
        ["Result", result],
        ["Function", job.func_name],
        ["Queue", job.origin],
        ["Enqueued At", job.enqueued_at.isoformat() if job.enqueued_at else "—"],
        ["Started At", job.started_at.isoformat() if job.started_at else "—"],
        ["Ended At", job.ended_at.isoformat() if job.ended_at else "—"],
    ]

    click.echo(tabulate(info_data, headers=["Field", "Value"]))

    if exc_info:
        click.echo("\nException Info:")
        click.echo(exc_info)


@fm_jobs.command("run-worker")
@with_appcontext
@click.option(
    "--queue",
    default=None,
    required=True,
    help="State which queue(s) to work on (using '|' as separator), e.g. 'forecasting', 'scheduling', 'ingestion', 'reporting' or 'forecasting|scheduling'.",
)
@click.option(
    "--name",
    default=None,
    required=False,
    help="Give your worker a recognizable name. Defaults to random string. Defaults to fm-worker-<randomstring>",
)
@click.option(
    "--with-scheduler/--without-scheduler",
    "with_scheduler",
    default=True,
    help=(
        "Enable RQ's embedded scheduler so jobs queued with enqueue_in run when due. "
        "Default: enabled. Use --without-scheduler to disable."
    ),
)
def run_worker(queue: str, name: str | None, with_scheduler: bool):
    """
    Start a worker process for forecasting, scheduling, ingestion and/or reporting jobs.

    We use the app context to find out which redis queues to use.
    """

    q_list = parse_queue_list(queue)

    # https://stackoverflow.com/questions/50822822/high-sqlalchemy-initialization-overhead
    configure_mappers()

    connection = app.queues["forecasting"].connection

    # provide a random name if none was given
    if name is None:
        name = "fm-worker-" + "".join(random.sample(string.ascii_lowercase * 6, 6))
    worker_names = [w.name for w in Worker.all(connection=connection)]

    # making sure the name is unique
    used_name = name
    name_suffixes = iter(range(1, 51))
    while used_name in worker_names:
        used_name = f"{name}-{next(name_suffixes)}"

    # A worker can work on several queues, so each failed job goes to the handler of its own queue.
    error_handler = handle_exception_by_queue

    # On macOS: RQ's fork-based Worker triggers a known OpenSSL/psycopg2
    # segmentation fault due to reinitialization of SSL state in forked children.
    # SimpleWorker executes jobs in-process (no fork) and is therefore the correct
    # choice for macOS development environments.
    if sys.platform == "darwin":
        worker = SimpleWorker(
            q_list,
            connection=connection,
            name=used_name,
            exception_handlers=[error_handler],
            # Name jobs by their ID, as a job's description repeats all of its arguments, such as a whole flex-model, on each line logged about it.
            log_job_description=False,
        )
    else:
        worker = Worker(
            q_list,
            connection=connection,
            name=used_name,
            exception_handlers=[error_handler],
            # Name jobs by their ID, as a job's description repeats all of its arguments, such as a whole flex-model, on each line logged about it.
            log_job_description=False,
        )

    click.echo("\n=========================================================")
    click.secho(
        'Worker "%s" initialised: %s ― processing %s queue(s)'
        % (worker.name, worker, len(q_list)),
        **MsgStyle.SUCCESS,
    )
    for q in q_list:
        click.echo("Running against %s on %s" % (q, q.connection))
    click.echo(
        "RQ embedded scheduler: %s (enqueue_in jobs)"
        % ("on" if with_scheduler else "off")
    )
    click.echo("=========================================================\n")

    release_database_connections_before_forking()
    worker.work(with_scheduler=with_scheduler)


def release_database_connections_before_forking():
    """Keep forked job processes from sharing the worker's database connections.

    RQ's Worker forks a process for every job, and a fork copies the parent's connection pool, sockets included.
    A job would then talk to Postgres over the same session as the worker and as every job before it,
    so a job exiting mid-transaction would make the next job's first query fail (#2806).
    Therefore, the worker gives up its own connections before it starts,
    and every forked process starts from an empty pool, leaving the parent's sockets alone.
    See https://docs.sqlalchemy.org/en/20/core/pooling.html#using-connection-pools-with-multiprocessing-or-os-fork.
    """
    global _fork_hook_registered

    db.session.remove()
    db.engine.dispose()
    # Platforms that cannot fork, such as Windows, have no fork hooks either.
    # A fork hook cannot be unregistered, so register it once per process, however often this is called.
    if hasattr(os, "register_at_fork") and not _fork_hook_registered:
        os.register_at_fork(after_in_child=lambda: db.engine.dispose(close=False))
        _fork_hook_registered = True


_fork_hook_registered = False


@fm_jobs.command("show-queues")
@with_appcontext
def show_queues():
    """
    Show the job queues and their job counts (including the "failed" registry).

    To inspect contents, go to the RQ-Dashboard at <flexmeasures-URL>/tasks
    We use the app context to find out which redis queues to use.
    """

    configure_mappers()
    queue_data = [
        (
            q.name,
            q.count,
            q.deferred_job_registry.count,
            q.scheduled_job_registry.count,
            q.started_job_registry.count,
            q.finished_job_registry.count,
            q.failed_job_registry.count,
            q.canceled_job_registry.count,
        )
        for q in app.queues.values()
    ]
    click.echo(
        tabulate(
            queue_data,
            headers=[
                "Queue",
                "Queued jobs",
                "Deferred jobs",
                "Scheduled jobs",
                "Started jobs",
                "Finished jobs",
                "Failed jobs",
                "Canceled jobs",
            ],
        )
    )


@fm_jobs.command("save-last")
@with_appcontext
@click.option(
    "--n",
    type=int,
    default=10,
    help="The number of last jobs to save.",
)
@click.option(
    "--queue",
    "queue_name",
    type=str,
    default="scheduling",
    help="The queue to look in.",
)
@click.option(
    "--registry",
    "registry_name",
    type=click.Choice(REGISTRY_MAP.keys()),
    default="failed",
    help="The registry to look in.",
)
@click.option(
    "--asset",
    "asset_id",
    type=AssetIdField(),
    callback=lambda ctx, param, value: value.id if value else None,
    required=False,
    help="The asset ID to filter by.",
)
@click.option(
    "--sensor",
    "sensor_id",
    type=SensorIdField(),
    callback=lambda ctx, param, value: value.id if value else None,
    required=False,
    help="The sensor ID to filter by.",
)
@click.option(
    "--file",
    type=click.Path(),
    default="last_jobs.csv",
    help="The CSV file to save the found jobs.",
)
def save_last(
    n: int,
    queue_name: str,
    registry_name: str,
    asset_id: int | None,
    sensor_id: int | None,
    file: str,
):
    """
    Save the last n jobs to a file (by default, the last 10 failed jobs).
    """
    available_queues = app.queues
    if queue_name not in available_queues.keys():
        click.secho(
            f"Unknown queue '{queue_name}'. Available queues: {join_words_into_a_list(list(available_queues.keys()))}",
            **MsgStyle.ERROR,
        )
        raise click.Abort()
    else:
        queue = available_queues[queue_name]

    registry = REGISTRY_MAP[registry_name](queue=queue)
    job_ids = registry.get_job_ids()[-n:]
    found_jobs = []

    for job_id in job_ids:
        try:
            job = Job.fetch(job_id, connection=queue.connection)
            kwargs = job.kwargs or {}
            entity_info = kwargs.get("asset_or_sensor", {})

            if (
                (not asset_id and not sensor_id)
                or (
                    entity_info.get("class") == "Asset"
                    and entity_info.get("id") == asset_id
                )
                or (
                    entity_info.get("class") == "Sensor"
                    and entity_info.get("id") == sensor_id
                )
            ):
                found_jobs.append(
                    {
                        "Job ID": job.id,
                        "ID": entity_info.get("id", "N/A"),
                        "Class": entity_info.get("class", "N/A"),
                        "Error": job.exc_info,
                        "All kwargs": kwargs,
                        "Function name": getattr(job, "func_name", "N/A"),
                        "Started at": getattr(job, "started_at", "N/A"),
                        "Ended at": getattr(job, "ended_at", "N/A"),
                    }
                )
        except Exception as e:
            click.secho(
                f"Job {job_id} failed to fetch with error: {str(e)}", fg="yellow"
            )

    if found_jobs:
        if os.path.exists(file):
            if not click.confirm(f"{file} already exists. Overwrite?", default=False):
                new_file = click.prompt(
                    "Enter a new filename (must end with .csv)", type=str
                )
                while not new_file.lower().endswith(".csv"):
                    click.secho("Invalid filename. It must end with .csv.", fg="red")
                    new_file = click.prompt(
                        "Enter a new filename (must end with .csv)", type=str
                    )
                file = new_file

        # Save the found jobs to a CSV file
        pd.DataFrame(found_jobs).sort_values("Started at", ascending=False).to_csv(
            file, index=False
        )
        click.secho(
            f"Saved {len(found_jobs)} {registry_name} jobs to {file}.", fg="green"
        )
        return
    elif asset_id:
        filter_message = f" for asset {asset_id} among the last {n} jobs"
    elif sensor_id:
        filter_message = f" for sensor {sensor_id} among the last {n} jobs"
    else:
        filter_message = ""
    click.secho(f"No {registry_name} jobs found{filter_message}.", fg="yellow")


@fm_jobs.command("check-source-references")
@with_appcontext
@click.option(
    "--queue",
    default=None,
    help="State which queue(s) to check (using '|' as separator), e.g. 'forecasting' or 'forecasting|scheduling'. Defaults to all queues.",
)
def check_source_references(queue: str | None):
    """
    List waiting jobs that refer to a data source which no longer exists, or which a database upgrade will merge.

    Jobs can refer to data sources by ID, for instance where a sensor reference in a flex-context filters on its sources.
    Such a job fails once the data source it refers to is gone.
    Upgrading to FlexMeasures v1.1 merges each group of identical data sources into one of them,
    and upgrading to v1.2 merges the reporter data sources that respelling their configs in kebab-case makes identical.
    Run this before `flexmeasures db upgrade` to see which jobs the v1.1 merges affect, and after it,
    to find the jobs that still refer to a merged data source (only after it for the v1.2 merges, which it cannot foresee).
    Queued, deferred, scheduled and started jobs are checked.

    This command exists for those upgrades, so it is expected to be dropped once upgrading no longer merges data sources.
    """
    q_list = parse_queue_list(queue) if queue else list(app.queues.values())
    configure_mappers()
    duplicates = find_duplicate_sources()
    # First collect what each waiting job refers to, so that the data sources are looked up in one query.
    references = []
    for the_queue in q_list:
        registries = dict(
            queued=the_queue,
            deferred=the_queue.deferred_job_registry,
            scheduled=the_queue.scheduled_job_registry,
            started=the_queue.started_job_registry,
        )
        for registry_name, registry in registries.items():
            job_ids = registry.get_job_ids()
            for job in Job.fetch_many(job_ids, connection=the_queue.connection):
                if job is None:
                    continue
                source_ids = find_referenced_source_ids([job.args, job.kwargs])
                if source_ids:
                    references.append(
                        (job.id, the_queue.name, registry_name, source_ids)
                    )
    referenced_ids = set().union(*(ids for *_, ids in references))
    existing_ids = (
        set(
            db.session.scalars(
                select(DataSource.id).where(DataSource.id.in_(referenced_ids))
            )
        )
        if referenced_ids
        else set()
    )
    rows = []
    for job_id, queue_name, registry_name, source_ids in references:
        for source_id in sorted(source_ids):
            if source_id not in existing_ids:
                problem = "does not exist"
            elif source_id in duplicates:
                problem = f"will be merged into data source {duplicates[source_id]}"
            else:
                continue
            rows.append((job_id, queue_name, registry_name, source_id, problem))
    if not rows:
        click.secho(
            "No waiting job refers to a data source that no longer exists, or that a database upgrade will merge.",
            **MsgStyle.SUCCESS,
        )
        return
    click.echo(
        tabulate(
            rows,
            headers=["Job", "Queue", "Registry", "Data source", "Problem"],
        )
    )
    click.secho(
        f"{len(set(row[0] for row in rows))} waiting job(s) refer to a data source that no longer exists, or that a database upgrade will merge. "
        "Let them finish before upgrading, or cancel them and have them created again after upgrading.",
        **MsgStyle.WARN,
    )


@fm_jobs.command("clear-queue")
@with_appcontext
@click.option(
    "--queue",
    default=None,
    required=True,
    help="State which queue(s) to clear (using '|' as separator), e.g. 'forecasting', 'scheduling' or 'forecasting|scheduling'.",
)
@click.option(
    "--deferred",
    is_flag=True,
    default=False,
    help="If True, the deferred registry of the queue(s) will be cleared (and not the jobs currently in queue to be done).",
)
@click.option(
    "--scheduled",
    is_flag=True,
    default=False,
    help="If True, the scheduled registry of the queue(s) will be cleared (and not the jobs currently in queue to be done).",
)
@click.option(
    "--failed",
    is_flag=True,
    default=False,
    help="If True, the failed registry of the queue(s) will be cleared (and not the jobs currently in queue to be done).",
)
def clear_queue(queue: str, deferred: bool, scheduled: bool, failed: bool):
    """
    Clear a job queue (or its registry of deferred/scheduled/failed jobs).

    We use the app context to find out which redis queues to use.
    """
    q_list = parse_queue_list(queue)
    registries = dict(
        deferred=("deferred_job_registry", deferred),
        scheduled=("scheduled_job_registry", scheduled),
        failed=("failed_job_registry", failed),
    )
    configure_mappers()
    for the_queue in q_list:
        for _type, (registry, needs_clearing) in registries.items():
            if needs_clearing:
                reg = getattr(the_queue, registry)
                count_before = reg.count
                for job_id in reg.get_job_ids():
                    reg.remove(job_id)  # not actually deleting the job
                count_after = reg.count
                click.secho(
                    f"Cleared {count_before - count_after} {_type} jobs from the {registry} at {the_queue}.",
                    **MsgStyle.WARN,
                )
                wrap_up_message(count_after)
        if not any([deferred, scheduled, failed]):
            count_before = the_queue.count
            if count_before > 0:
                the_queue.empty()
            count_after = the_queue.count
            click.secho(
                f"Cleared {count_before - count_after} jobs from {the_queue}.",
                **MsgStyle.SUCCESS,
            )
            wrap_up_message(count_after)


@fm_jobs.command("delete-queue")
@with_appcontext
@click.option(
    "--queue",
    default=None,
    required=True,
    help="State which queue to delete.",
)
def delete_queue(queue: str):
    """
    Delete a job queue.
    """
    if not app.redis_connection.sismember("rq:queues", f"rq:queue:{queue}"):
        click.secho(
            f"Queue '{queue}' does not exist.",
            **MsgStyle.ERROR,
        )
        raise click.Abort()
    success = app.redis_connection.srem("rq:queues", f"rq:queue:{queue}")
    if success:
        click.secho(
            f"Queue '{queue}' removed.",
            **MsgStyle.SUCCESS,
        )
    else:
        click.secho(
            f"Failed to remove queue '{queue}'.",
            **MsgStyle.ERROR,
        )
        raise click.Abort()


def wrap_up_message(count_after: int):
    if count_after > 0:
        click.secho(
            f"There are {count_after} jobs which could not be removed for some reason.",
            **MsgStyle.WARN,
        )
    else:
        click.echo("No jobs left.")


def handle_worker_exception(
    job: Job,
    exc_type: Type[Exception],
    exc_value: Exception,
    traceback: TracebackType,
) -> None:
    """
    Just a fallback, usually we would use the per-queue handler.
    """
    queue_name = job.origin
    click.echo(f"HANDLING RQ {queue_name.upper()} EXCEPTION: {exc_type}: {exc_value}")
    # Meta must hold JSON-serializable data, for the RQ dashboard's job page; the helper stores a summary that is.
    store_job_exception(job, exc_type, exc_value)


def get_exception_handler(queue_name: str) -> Callable:
    """Look up the exception handler to use for jobs on a given queue.

    Queues without a handler of their own fall back to the generic handler.

    :param queue_name: the name of a single queue, e.g. 'forecasting'.
    :returns:          an RQ exception handler.
    """
    return QUEUE_EXCEPTION_HANDLERS.get(queue_name, handle_worker_exception)


def handle_exception_by_queue(
    job: Job,
    exc_type: Type[Exception],
    exc_value: Exception,
    traceback: TracebackType | StackSummary | None,
) -> bool | None:
    """Handle a failed job with the exception handler of the queue the job came from.

    A worker that works on several queues would otherwise use one handler for the jobs of all of them.
    RQ reads the return value to decide whether to call the next handler, so we pass it on.
    """
    return get_exception_handler(job.origin)(job, exc_type, exc_value, traceback)


def parse_queue_list(queue_names_str: str) -> list[Queue]:
    """Parse a | separated string of queue names against the app.queues dict.

    The app.queues dict is expected to have queue names as keys, and rq.Queue objects as values.

    :param queue_names_str: a string with queue names separated by the | character
    :returns:               a list of Queue objects.
    """
    q_list = []
    for q_name in queue_names_str.split("|"):
        if q_name in app.queues:
            q_list.append(app.queues[q_name])
        else:
            raise ValueError(f"Unknown queue '{q_name}'.")
    return q_list


def get_all_registries(queue: Queue) -> list[BaseRegistry]:
    registries = [
        queue,
        queue.deferred_job_registry,
        queue.scheduled_job_registry,
        queue.started_job_registry,
        queue.finished_job_registry,
        queue.failed_job_registry,
        queue.canceled_job_registry,
    ]
    return registries


app.cli.add_command(fm_jobs)
