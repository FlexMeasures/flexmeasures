"""
Logic for running automations (see also the CLI command `flexmeasures jobs run-automations`).
"""

from __future__ import annotations

from collections import defaultdict
from contextvars import ContextVar
from contextlib import contextmanager
import functools
import json
from copy import copy, deepcopy
from collections.abc import Callable, Collection
from dataclasses import dataclass, field as dataclass_field
from datetime import datetime, timedelta, timezone
import os
import socket
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cron_descriptor import get_description, Options
from croniter import croniter
from croniter.croniter import CroniterError
import humanize
import isodate
import pandas as pd
from isodate.isoerror import ISO8601Error
from flask import current_app, has_app_context
from marshmallow import ValidationError
from rq import get_current_job
from redis.exceptions import RedisError
from rq.exceptions import InvalidJobOperation, NoSuchJobError
from rq.job import Job, JobStatus
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import selectinload
from werkzeug.exceptions import Forbidden

from flexmeasures import Forecaster, Reporter
from flexmeasures.auth.policy import check_access
from flexmeasures.data import db
from flexmeasures.data.models.automations import (
    Automation,
    AutomationDependency,
    AutomationRun,
    AutomationRunAttempt,
    AutomationRunJob,
    get_default_automation_timezone,
    get_revision_start,
)
from flexmeasures.auth.loaders import (
    OUTPUT_SENSOR_FIELDS as SHARED_OUTPUT_SENSOR_FIELDS,
)
from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.time_series import Sensor
from flexmeasures.data.schemas.sensors import SensorReference
from flexmeasures.data.queries.generic_assets import (
    asset_and_ancestor_ids,
    asset_is_in_subtree,
    descendants_cte,
)
from flexmeasures.data.services.automation_status import (
    STATUS_RUNS_REFUSED,
    note_dispatch_failed,
    note_dispatch_queued,
    note_run_executed_and_commit,
    refresh_automation_status,
)
from flexmeasures.data.services.report_templates import refuse_unfilled_placeholders
from flexmeasures.data.services.utils import failed_job_reason
from flexmeasures.data.services.data_generators import (
    annotation_sources,
    check_annotation_source_access,
    check_sensor_access,
    resolve_data_generator_sensors,
)
from flexmeasures.utils.flexmeasures_inflection import pluralize
from flexmeasures.utils.time_utils import (
    apply_offset_chain,
    get_timezone,
    parse_offset,
    server_now,
)

AUTOMATION_RUN_CLAIM_LEASE = timedelta(minutes=10)
# The error type recorded on a waiting run canceled as its automation was deactivated (see `_cancel_waiting_scheduled_runs`).
AUTOMATION_DEACTIVATED = "AutomationDeactivated"
# The error type recorded on a run skipped as an upstream run it waits for did not succeed (see `_skip_automation_run`).
UPSTREAM_RUN_FAILED = "UpstreamRunFailed"
# What a runner's tick did beyond claiming runs, while it collects that (see `get_dispatchable_automation_runs`).
_tick_report: ContextVar[list[dict[str, Any]] | None] = ContextVar(
    "automation_tick_report", default=None
)


# While a job of an automation is performed directly (see `direct_run_of_automation_job`), its run, mapped to the run that records the direct run instead.
_direct_run_redirect: ContextVar[dict[int, int] | None] = ContextVar(
    "automation_direct_run_redirect", default=None
)
# The key in a run's plan that marks it as the record of a direct run of another run's job.
DIRECT_RUN_OF = "direct-run-of"


def _recording_run_id(run_id: int | None) -> int | None:
    """Return the run to record a job's start and outcome on, which is another run while that job is performed directly."""
    redirect = _direct_run_redirect.get()
    if run_id is None or not redirect:
        return run_id
    return redirect.get(run_id, run_id)


def is_direct_run(run: AutomationRun) -> bool:
    """Whether a run records a direct run of another run's job (see `direct_run_of_automation_job`), rather than a run of the automation itself."""
    return DIRECT_RUN_OF in (run.plan or {})


def _tick_report_position() -> int:
    """Say where to note what becomes of a run in a runner's tick, before what follows from it is noted (see `_report_to_tick`)."""
    report = _tick_report.get()
    return len(report) if report is not None else 0


def _report_to_tick(
    run: AutomationRun, event: str, message: str | None, position: int
) -> None:
    """Note what became of a run during a runner's tick, if a tick is collecting that.

    Ending a run releases what waits for it, which is noted first, so this goes back to where the run's turn was (see `_tick_report_position`).
    """
    report = _tick_report.get()
    if report is not None:
        report.insert(position, {"run": run, "event": event, "message": message})


# How often a runner may attempt one run's dispatch, and how long it waits between attempts.
# A dispatch which keeps failing usually fails for a reason no retry fixes, such as a sensor that was deleted,
# so the attempts are spaced further apart each time, and run out.
# Without either, a stuck run would be re-dispatched every minute for as long as its automation stays active,
# recording an attempt and an error each time.
AUTOMATION_RUN_MAX_DISPATCH_ATTEMPTS = 5
AUTOMATION_RUN_FIRST_RETRY_DELAY = timedelta(minutes=1)
AUTOMATION_RUN_MAX_RETRY_DELAY = timedelta(hours=1)
# How many of an automation's most recent runs its status summary describes in full.
AUTOMATION_RUN_STATS_RECENT_LIMIT = 10
# Dispatch is only finished once `dispatch_completed_at` is set, so every other dispatch state is resumable.
# A run in one of these states is nevertheless off limits while another runner still holds a live claim on it.
AUTOMATION_RUN_RESUMABLE_DISPATCH_STATES = (
    "pending",
    "claimed",
    "partially_queued",
    "queued",
    "failed",
)
# The automation types whose runs are dispatched a second time, after an attempt that failed.
# A forecast run's jobs carry IDs derived from the run, so a retry recognizes the ones it already queued.
# A schedule run's jobs get a fresh ID on every dispatch, so retrying one would duplicate its schedules,
# which is why such a run is recorded and reported, but left where it failed.


# The automation types whose runs are dispatched again after a failed dispatch.
# Their jobs carry IDs derived from the run, so a retry recognises the ones an earlier attempt queued.
# The jobs of other types, such as reports and plugin types, take a fresh ID on every dispatch,
# so retrying one could queue the same work twice; such a run is recorded and reported, but left where it failed.
AUTOMATION_RUN_RETRIED_TYPES = ("forecasting", "scheduling")
# How long a failed job waits before it is queued again, for an automation that retries its failed jobs without saying how long to wait.
AUTOMATION_JOB_DEFAULT_RETRY_DELAY = timedelta(minutes=1)
# The error type of a run skipped for being older than a runner's catch-up bound (see `skip_stale_automation_runs`).
MISSED_RUN_TOO_OLD = "MissedRunTooOld"
# The error types of the runs that do not count as a failed run of their automation: what waits for such a run goes ahead
# (see `_upstream_run_state`), and it is not warned about as a failed run (see `_get_latest_waited_for_run`).
ERROR_TYPES_NOT_COUNTING_AS_FAILED_RUN = (AUTOMATION_DEACTIVATED, MISSED_RUN_TOO_OLD)


@dataclass(frozen=True)
class DueAutomation:
    """An automation together with the canonical run it should handle."""

    automation: Automation
    scheduled_at: datetime
    expected_cursor: datetime | None
    expected_cronstr: str
    expected_timezone: str


@dataclass(frozen=True)
class ClaimedAutomationRun:
    """An automation run and the attempt which currently owns its dispatch."""

    run: AutomationRun
    attempt: AutomationRunAttempt


class AutomationRunClaimError(Exception):
    """Raised when an automation occurrence cannot be claimed."""


def _runner_owner() -> str:
    """Return a short owner string for an automation-run claim lease."""
    return f"{socket.gethostname()}:{os.getpid()}"


def _now_utc() -> datetime:
    """Return the current database-facing time as timezone-aware UTC."""
    return server_now().astimezone(timezone.utc)


def _claim_expires_at(now: datetime, lease: timedelta) -> datetime:
    """Return the UTC timestamp at which a claim becomes stale."""
    return now + lease


def _retry_delay(attempt_count: int) -> timedelta:
    """How long to wait before a run may be dispatched again, after this many attempts.

    The delay doubles with each attempt, up to a ceiling, so that a run which fails for a passing reason is retried soon,
    while one which fails for a lasting reason stops taking a runner's minute.
    """
    if attempt_count <= 1:
        # A first failure is often a passing one, such as a runner that lost Redis, so the next runner picks the run straight up.
        return timedelta(0)
    doubling = attempt_count - 2
    delay = AUTOMATION_RUN_FIRST_RETRY_DELAY * (2**doubling)
    return min(delay, AUTOMATION_RUN_MAX_RETRY_DELAY)


def max_dispatch_attempts(automation: Automation) -> int:
    """How often a runner may attempt to dispatch one run of this automation, which the automation may set itself."""
    if automation.max_dispatch_attempts is None:
        return AUTOMATION_RUN_MAX_DISPATCH_ATTEMPTS
    return automation.max_dispatch_attempts


def max_dispatch_attempts_criterion():
    """Return the SQL counterpart of `max_dispatch_attempts`, for a query that joins the automation."""
    return func.coalesce(
        Automation.max_dispatch_attempts, AUTOMATION_RUN_MAX_DISPATCH_ATTEMPTS
    )


def dispatch_retry_delay(automation: Automation, attempt_count: int) -> timedelta:
    """How long to wait before a run of this automation may be dispatched again, after this many attempts.

    An automation that sets a delay waits exactly that long before every retry,
    and otherwise the delay grows with each attempt (see `_retry_delay`).
    """
    if automation.dispatch_retry_delay is not None:
        return automation.dispatch_retry_delay
    return _retry_delay(attempt_count)


def _claim_is_available(now: datetime):
    """Return the criterion for a run whose claim is free to take at ``now``.

    A claim is free when no runner holds it, or when the runner holding it let its lease expire,
    which is how a runner that died mid-dispatch releases its occurrence.
    """
    return or_(
        AutomationRun.claim_expires_at.is_(None),
        AutomationRun.claim_expires_at <= now,
    )


def _json_safe(value: Any) -> Any:
    """Convert values from an RQ job payload to JSON-compatible diagnostics."""
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, timedelta):
        return isodate.duration_isoformat(value)
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return repr(value)


def _run_snapshot(automation: Automation, scheduled_at: datetime) -> dict[str, Any]:
    """Snapshot automation configuration for an immutable run plan."""
    return {
        "automation_id": automation.id,
        "automation_type": automation.type,
        "automation_name": automation.name,
        "asset_id": automation.asset_id,
        "scheduled_at": scheduled_at.astimezone(timezone.utc).isoformat(),
        "revision": automation.revision,
        "cronstr": automation.cronstr,
        "timezone": automation.timezone,
        "generator_id": automation.generator_id,
    }


def _new_attempt(run: AutomationRun, owner: str, now: datetime) -> AutomationRunAttempt:
    """Append a durable dispatch attempt to a claimed automation run."""
    attempt = AutomationRunAttempt(
        run=run,
        attempt_no=run.attempt_count,
        owner=owner,
        started_at=now,
        queued_job_count=run.queued_job_count,
    )
    db.session.add(attempt)
    return attempt


def _finish_attempt(
    attempt: AutomationRunAttempt | None,
    outcome: str,
    queued_job_count: int,
    error: BaseException | None = None,
) -> None:
    """Record the result of a dispatch attempt."""
    if attempt is None:
        return
    attempt.finished_at = _now_utc()
    attempt.outcome = outcome
    attempt.queued_job_count = queued_job_count
    if error is not None:
        attempt.error_type = error.__class__.__name__
        attempt.error_message = str(error)


def _advance_cursor(due_automation: DueAutomation) -> bool:
    """Move the automation's cursor to the due run, unless another runner or an edit got there first.

    The caller commits, or rolls back if this returns False.
    """
    if due_automation.expected_cursor is None:
        cursor_matches = Automation.cursor.is_(None)
    else:
        cursor_matches = Automation.cursor == due_automation.expected_cursor
    result = db.session.execute(
        update(Automation)
        .where(
            Automation.id == due_automation.automation.id,
            Automation.active.is_(True),
            Automation.cronstr == due_automation.expected_cronstr,
            Automation.timezone == due_automation.expected_timezone,
            Automation.revision == due_automation.automation.revision,
            cursor_matches,
        )
        .values(cursor=due_automation.scheduled_at)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1


def claim_due_automation_run(
    due_automation: DueAutomation,
    owner: str | None = None,
    lease: timedelta = AUTOMATION_RUN_CLAIM_LEASE,
) -> ClaimedAutomationRun | None:
    """Atomically claim a newly due occurrence and create its durable run."""
    owner = owner or _runner_owner()
    now = _now_utc()
    if not _advance_cursor(due_automation):
        db.session.rollback()
        return None

    automation = due_automation.automation
    run = AutomationRun(
        automation=automation,
        scheduled_at=due_automation.scheduled_at,
        revision=automation.revision,
        automation_type=automation.type,
        generator_id=automation.generator_id,
        dispatch_state="claimed",
        execution_state="pending",
        claim_owner=owner,
        claimed_at=now,
        claim_expires_at=_claim_expires_at(now, lease),
        attempt_count=1,
        parameters=dict(automation.parameters or {}),
        plan=_run_snapshot(automation, due_automation.scheduled_at),
    )
    db.session.add(run)
    db.session.flush()
    attempt = _new_attempt(run, owner, now)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return None
    return ClaimedAutomationRun(run=run, attempt=attempt)


def claim_existing_automation_run(
    run: AutomationRun,
    owner: str | None = None,
    lease: timedelta = AUTOMATION_RUN_CLAIM_LEASE,
    dispatch_states: tuple[str, ...] = AUTOMATION_RUN_RESUMABLE_DISPATCH_STATES,
) -> ClaimedAutomationRun | None:
    """Claim a durable automation run whose dispatch is unfinished and unclaimed.

    A run is only up for grabs once no other runner holds a live claim on it,
    because the dispatch state turns to 'partially_queued' while the owning runner is still queueing the rest of its jobs.
    A runner which fails releases its own claim, so its run is immediately retryable.

    :param dispatch_states: the dispatch states the run may be in to be claimed;
                            a run that is 'waiting' for its upstream runs is claimed only once they ended (see `release_automation_runs_waiting_for`).
    """
    owner = owner or _runner_owner()
    now = _now_utc()
    result = db.session.execute(
        update(AutomationRun)
        .where(
            AutomationRun.id == run.id,
            AutomationRun.dispatch_state.in_(dispatch_states),
            AutomationRun.dispatch_completed_at.is_(None),
            AutomationRun.attempt_count < max_dispatch_attempts(run.automation),
            _claim_is_available(now),
        )
        .values(
            dispatch_state="claimed",
            claim_owner=owner,
            claimed_at=now,
            claim_expires_at=_claim_expires_at(now, lease),
            attempt_count=AutomationRun.attempt_count + 1,
        )
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        db.session.rollback()
        return None
    db.session.flush()
    claimed_run = db.session.get(AutomationRun, run.id)
    assert claimed_run is not None
    db.session.refresh(claimed_run)
    attempt = _new_attempt(claimed_run, owner, now)
    db.session.commit()
    return ClaimedAutomationRun(run=claimed_run, attempt=attempt)


def skip_stale_automation_runs(
    max_catchup: timedelta,
    now: datetime | None = None,
    owner: str | None = None,
) -> list[AutomationRun]:
    """Skip the runs scheduled more than ``max_catchup`` before ``now`` which have not queued any job yet.

    These are an automation's latest missed run, and a run whose dispatch a runner left unfinished before queueing anything.
    Each is recorded as a 'skipped' run, saying why, so that it shows up with the automation's runs,
    and whatever waits for it knows it will not deliver.
    The automation's cursor moves past a skipped missed run, so it is not caught up later either,
    and the automation resumes on its next scheduled run.
    A zero ``max_catchup`` skips every missed run, and keeps only the run scheduled for this very minute.

    A run that already queued some of its jobs is left to queue the rest, so that it does not stay half done.
    Runs on demand are asked for, so they are never skipped.
    Neither are the runs of a critical automation, which are caught up however old they are,
    as an organisation counts on what it produces.

    :returns: The runs that were skipped.
    """
    if now is None:
        now = _now_utc()
    now = floor_to_minute(now)
    oldest_allowed = now - max_catchup
    minutes = pluralize(
        "minute", max_catchup // timedelta(minutes=1), include_count=True
    )
    reason = f"Skipped: it was missed, and is more than {minutes} old, the most a runner catches up (--max-catchup)."
    skipped = []
    for due_automation in get_due_automations(now):
        if (
            due_automation.scheduled_at >= oldest_allowed
            or due_automation.automation.critical
        ):
            continue
        claimed = claim_due_automation_run(due_automation, owner=owner)
        if claimed is not None:
            skipped.append(_end_skipped_run(claimed, MISSED_RUN_TOO_OLD, reason))

    unfinished_runs = db.session.scalars(
        select(AutomationRun)
        .join(Automation)
        .where(
            Automation.active.is_(True),
            Automation.critical.is_(False),
            AutomationRun.trigger == "schedule",
            AutomationRun.automation_type.in_(AUTOMATION_RUN_RETRIED_TYPES),
            AutomationRun.dispatch_state.in_(AUTOMATION_RUN_RESUMABLE_DISPATCH_STATES),
            AutomationRun.dispatch_completed_at.is_(None),
            AutomationRun.first_enqueued_at.is_(None),
            # A run which used up its attempts failed for good, and is left for monitoring to report.
            AutomationRun.attempt_count < max_dispatch_attempts_criterion(),
            AutomationRun.scheduled_at < oldest_allowed,
            _claim_is_available(now),
        )
        .order_by(AutomationRun.scheduled_at, AutomationRun.id)
    ).all()
    for run in unfinished_runs:
        claimed = claim_existing_automation_run(run, owner=owner)
        if claimed is not None:
            skipped.append(_end_skipped_run(claimed, MISSED_RUN_TOO_OLD, reason))
    return skipped


def get_dispatchable_automation_runs(
    now: datetime | None = None,
    owner: str | None = None,
    report: list[dict[str, Any]] | None = None,
) -> list[ClaimedAutomationRun]:
    """Claim new due occurrences, resumable durable runs, and waiting runs whose upstream runs ended, for dispatch.

    A waiting run is normally dispatched as soon as the last upstream run it waits for ends (see `release_automation_runs_waiting_for`).
    Looking at the waiting runs here, too, catches the ones whose release was missed,
    for instance because the worker that ended the upstream run went down before it got to them.
    A run whose job was killed never gets to say so, so that is looked up first (see `reconcile_unfinished_automation_jobs`).

    :param report:  a list to add what else became of runs along the way to,
                    each as a dict with the 'run', the 'event' ('reconciled', 'abandoned' or 'released') and a 'message',
                    such as a run failed for a killed job, and the run waiting for it, skipped as a result.
    """
    if now is None:
        now = _now_utc()
    now = floor_to_minute(now)
    token = _tick_report.set(report)
    try:
        reconcile_unfinished_automation_jobs()
        retry_failed_automation_jobs(now)
        give_up_abandoned_on_demand_runs(now)
    finally:
        _tick_report.reset(token)
    claimed_runs: list[ClaimedAutomationRun] = []
    for due_automation in get_due_automations(now):
        claimed = claim_due_automation_run(due_automation, owner=owner)
        if claimed is not None:
            claimed_runs.append(claimed)

    resumable_runs = db.session.scalars(
        select(AutomationRun)
        .join(Automation)
        .where(
            Automation.active.is_(True),
            # Whoever asked for a run on demand is told when it fails, and can ask again.
            AutomationRun.trigger == "schedule",
            AutomationRun.automation_type.in_(AUTOMATION_RUN_RETRIED_TYPES),
            AutomationRun.dispatch_state.in_(AUTOMATION_RUN_RESUMABLE_DISPATCH_STATES),
            AutomationRun.dispatch_completed_at.is_(None),
            # A run which used up its attempts is left as it is, rather than dispatched again every minute.
            AutomationRun.attempt_count < max_dispatch_attempts_criterion(),
            _claim_is_available(now),
        )
        .order_by(AutomationRun.scheduled_at, AutomationRun.id)
    ).all()
    claimed_ids = {claimed.run.id for claimed in claimed_runs}
    for run in resumable_runs:
        if run.id in claimed_ids:
            continue
        claimed = claim_existing_automation_run(run, owner=owner)
        if claimed is not None:
            claimed_runs.append(claimed)

    waiting_runs = db.session.scalars(
        select(AutomationRun)
        .join(Automation)
        .where(
            # A run on demand is asked for, so it goes ahead for an inactive automation, too.
            or_(Automation.active.is_(True), AutomationRun.trigger == "on-demand"),
            AutomationRun.dispatch_state == "waiting",
            _claim_is_available(now),
        )
        .order_by(AutomationRun.scheduled_at, AutomationRun.id)
    ).all()
    for run in waiting_runs:
        if check_upstream_runs(run)[0] == "wait":
            continue
        claimed = claim_existing_automation_run(
            run, owner=owner, dispatch_states=("waiting",)
        )
        if claimed is not None:
            claimed_runs.append(claimed)
    return claimed_runs


def give_up_abandoned_on_demand_runs(now: datetime) -> None:
    """Fail the runs on demand whose dispatch was abandoned, so that what waits for them is not left waiting forever.

    Whoever asked for a run on demand claims it, and lets go of it once its jobs are queued.
    One that stopped halfway, such as an API process that went down between recording a chain of runs and queueing the first,
    leaves its claim to expire, and as the runner does not retry runs on demand (see `get_dispatchable_automation_runs`), nothing else would end it.
    """
    for run in db.session.scalars(
        select(AutomationRun)
        .where(
            AutomationRun.trigger == "on-demand",
            AutomationRun.dispatch_state.in_(("claimed", "partially_queued")),
            AutomationRun.dispatch_completed_at.is_(None),
            AutomationRun.claim_owner.is_not(None),
            AutomationRun.claim_expires_at <= now,
        )
        .order_by(AutomationRun.id)
    ).all():
        position = _tick_report_position()
        if run.dispatch_state == "claimed":
            run.dispatch_state = "failed"
        run.claim_owner = None
        run.claim_expires_at = None
        run.last_error_type = "DispatchAbandoned"
        run.last_error_message = "Whoever asked for this run stopped before it queued all of its jobs, and a run on demand is not retried."
        db.session.commit()
        _report_to_tick(run, "abandoned", run.last_error_message, position)
        _release_runs_waiting_for_ended_run(run)


def _dispatch_was_given_up(run: AutomationRun) -> bool:
    """Whether a run's dispatch failed for good, so that it will never queue (the rest of) its jobs."""
    return (
        run.dispatch_completed_at is None
        and run.dispatch_state in ("failed", "partially_queued")
        # A runner that is still queueing the jobs of a run holds a claim on it, and may yet finish.
        and run.claim_owner is None
        and (
            run.trigger == "on-demand"
            or run.automation_type not in AUTOMATION_RUN_RETRIED_TYPES
            or run.attempt_count >= max_dispatch_attempts(run.automation)
        )
    )


def _upstream_run_state(run: AutomationRun) -> str:
    """Say whether an upstream run 'succeeded', 'failed', or is still 'pending', as far as the runs waiting for it are concerned.

    A run that was skipped, or canceled, did not deliver what the runs waiting for it need, so it counts as failed.
    So does a run whose dispatch was given up, as it will never end otherwise.
    A run canceled as its automation was deactivated counts as 'not-scheduled', as if the automation had been inactive at that time.
    So does a run skipped for being older than a runner's catch-up bound (see `skip_stale_automation_runs`):
    the operator chose not to catch up on it, which is no reason to stop what waits for it,
    so a run waiting for it goes ahead on the results the upstream automation already has.
    """
    if run.last_error_type in ERROR_TYPES_NOT_COUNTING_AS_FAILED_RUN:
        return "not-scheduled"
    if run.execution_completed_at is not None:
        return "succeeded" if run.execution_state == "succeeded" else "failed"
    if _dispatch_was_given_up(run):
        return "failed"
    return "pending"


def _state_without_upstream_run(upstream: Automation, due_at: datetime) -> str:
    """Say what it means that an upstream automation has no run for the time it was due at.

    - 'pending': the upstream automation is due at that time, but no runner claimed its run yet.
    - 'passed-over': the upstream automation was due at that time, but moved past it without a run,
      as missed runs are coalesced or left out (see `get_due_automations`).
    - 'not-scheduled': the upstream automation was never going to run at that time,
      as it is inactive, or as the time comes before its current recurrence started,
      which is when it was created, or when its recurrence was last reset (see `update_automation`).
    """
    if not upstream.active or due_at < upstream.revision_started_at:
        return "not-scheduled"
    if upstream.cursor is None or upstream.cursor < due_at:
        return "pending"
    return "passed-over"


def _get_catch_up_run(upstream: Automation, due_at: datetime) -> AutomationRun | None:
    """Find the scheduled run that an upstream automation caught up with after the time it was due at, if any.

    Runs missed while the runner was down are coalesced into the latest one (see `get_due_automations`),
    which is the first run after the missed time.
    As the missed time came after the current recurrence started (see `_state_without_upstream_run`), so does that run,
    whose revision may still be older, if only the automation's definition changed since.
    """
    return db.session.scalars(
        select(AutomationRun)
        .where(
            AutomationRun.automation_id == upstream.id,
            AutomationRun.trigger == "schedule",
            AutomationRun.scheduled_at > due_at,
        )
        .order_by(AutomationRun.scheduled_at)
        .limit(1)
    ).first()


def get_upstream_due_at(
    upstream: Automation, scheduled_at: datetime
) -> datetime | None:
    """Return when the upstream run that a run scheduled at this time waits for is due.

    That is the latest time the upstream automation is due at, by its own schedule, up to and including the time the waiting run is scheduled at.
    For instance, an hourly run at 10:00 waits for the run of a quarter-hourly upstream automation due at 10:00,
    and a quarter-hourly run at 10:15 waits for the run of an hourly upstream automation due at 10:00.

    :returns: None if the upstream automation's schedule cannot be read, such as for a stale timezone.
    """
    try:
        return get_latest_scheduled_run(upstream, scheduled_at)
    except (CroniterError, ValueError, ZoneInfoNotFoundError):
        return None


def check_upstream_runs(run: AutomationRun) -> tuple[str, list[dict[str, Any]]]:
    """Decide whether a run can be dispatched yet, going by the runs of the automations it waits for.

    Each upstream automation's latest run due at or before the run's own scheduled time counts (see `get_upstream_due_at`),
    so the automations need not recur on the same schedule.
    The run is skipped as soon as one of those failed or will not happen, unless its dependency allows for that,
    as its jobs would compute with input that was never produced.
    Otherwise, it waits for as long as one of them has yet to end.
    An upstream automation that was never going to run at that time is left out, and the run goes ahead without it.

    A run on demand only waits for the runs that were asked for along with it (see `run_automation_chain`).

    :returns:   'wait', 'skip' or 'go', and for each dependency, what was found:
                the upstream automation, whether its failure is allowed for, its run (if any) and the state of that run.
    """
    if run.trigger == "on-demand":
        found = _find_chain_upstream_runs(run)
        return _upstream_verdict(found), found
    found = []
    for dependency in run.automation.dependencies:
        due_at = get_upstream_due_at(dependency.upstream, run.scheduled_at)
        upstream_run = (
            db.session.scalars(
                select(AutomationRun)
                .where(
                    AutomationRun.automation_id == dependency.upstream_id,
                    AutomationRun.trigger == "schedule",
                    AutomationRun.scheduled_at == due_at,
                )
                .order_by(AutomationRun.revision.desc())
                .limit(1)
            ).first()
            if due_at is not None
            else None
        )
        state = None
        if upstream_run is None and due_at is not None:
            state = _state_without_upstream_run(dependency.upstream, due_at)
            if state == "passed-over":
                # After an outage, the run it caught up with does what the missed run would have, so it is waited for instead.
                upstream_run = _get_catch_up_run(dependency.upstream, due_at)
        if upstream_run is not None:
            state = _upstream_run_state(upstream_run)
        elif due_at is None:
            state = "not-scheduled"
        found.append(
            {
                "automation": dependency.upstream_id,
                "allow-failure": dependency.allow_failure,
                "due-at": due_at.isoformat() if due_at is not None else None,
                "run": upstream_run.id if upstream_run is not None else None,
                "state": state,
                "summary": _summarize_upstream_run(
                    dependency.upstream, state, due_at, upstream_run
                ),
            }
        )
    return _upstream_verdict(found), found


def format_automation_time(automation: Automation, moment: datetime) -> str:
    """Write a time on an automation's own clock, for a message, so that an operator recognises the run."""
    try:
        return moment.astimezone(ZoneInfo(automation.timezone)).strftime(
            "%Y-%m-%d %H:%M %Z"
        )
    except ZoneInfoNotFoundError:
        return moment.isoformat()


def _summarize_upstream_run(
    upstream: Automation | None,
    state: str,
    due_at: datetime | None,
    upstream_run: AutomationRun | None,
) -> str:
    """Say in a sentence what became of the upstream run that a run waits for, such as "Solar forecast (automation 3, run 4) failed.".

    :param upstream:        the upstream automation, or None if it is gone.
    :param state:           the state of the upstream run, as the waiting run sees it (see `_upstream_run_state`).
    :param due_at:          when the upstream run was due, if known.
    :param upstream_run:    the upstream run, if there is one.
    """
    if upstream is None:
        return "An automation that no longer exists did not run."
    label = f"{upstream.name} (automation {upstream.id}"
    label += f", run {upstream_run.id})" if upstream_run is not None else ")"
    due = (
        f" at {format_automation_time(upstream, due_at)}" if due_at is not None else ""
    )
    if upstream_run is None:
        return _summarize_missing_upstream_run(upstream, label, state, due)
    if due_at is not None and upstream_run.scheduled_at > due_at:
        label += f", which caught up with its run due{due},"
    if state == "succeeded":
        return f"{label} succeeded."
    if state == "pending":
        return f"{label} has yet to end."
    if state == "not-scheduled":
        if upstream_run.last_error_type == MISSED_RUN_TOO_OLD:
            return f"{label} was skipped as older than a runner's catch-up bound, so it is not waited for."
        return f"{label} was deactivated while its run waited."
    # The run ended without delivering what the waiting run needs (see `_upstream_run_state`).
    return f"{label} {_describe_unsuccessful_run(upstream_run)}."


def _summarize_missing_upstream_run(
    upstream: Automation, label: str, state: str, due: str
) -> str:
    """Say in a sentence why there is no upstream run for a run to wait for (see `_summarize_upstream_run`)."""
    if state == "pending":
        return f"{label} is due{due}, and has yet to run."
    if state != "not-scheduled":
        return f"{label} did not run{due}."
    if not due:
        return f"{label} has a recurrence that cannot be read, so it is not waited for."
    if not upstream.active:
        return f"{label} is inactive, so it was not due{due}."
    # A new definition starts a new revision too, but only a reset of the recurrence moves when it started (see `update_automation`).
    if upstream.revision_started_at <= upstream.created_at:
        return f"{label} was not due yet{due}, as it was created after that."
    return f"{label} was not due{due}, as its recurrence was reset after that."


def _describe_unsuccessful_run(run: AutomationRun) -> str:
    """Say how a run ended that did not deliver what the runs waiting for it need."""
    if run.execution_state == "skipped":
        return "was skipped"
    if run.execution_state == "canceled":
        return "was canceled"
    if run.execution_completed_at is None:
        return "failed to queue its jobs"
    return "failed"


def _find_chain_upstream_runs(run: AutomationRun) -> list[dict[str, Any]]:
    """Find the runs asked for on demand along with this run, which it waits for, as recorded when they were created."""
    allow_failure = {
        dependency.upstream_id: dependency.allow_failure
        for dependency in run.automation.dependencies
    }
    found = []
    for upstream in (run.plan or {}).get("chain-upstream-runs", []):
        upstream_run = db.session.get(AutomationRun, upstream["run"])
        # A run that is gone, along with its automation, will not produce anything.
        state = (
            _upstream_run_state(upstream_run) if upstream_run is not None else "failed"
        )
        found.append(
            {
                "automation": upstream["automation"],
                "allow-failure": allow_failure.get(upstream["automation"], False),
                "due-at": run.scheduled_at.isoformat(),
                "run": upstream["run"],
                "state": state,
                "summary": _summarize_upstream_run(
                    db.session.get(Automation, upstream["automation"]),
                    state,
                    None,
                    upstream_run,
                ),
            }
        )
    return found


def _upstream_verdict(found: list[dict[str, Any]]) -> str:
    """Say whether a run should 'skip', 'wait' or 'go', given the state of each upstream run it waits for."""
    if any(
        upstream["state"] in ("failed", "passed-over") and not upstream["allow-failure"]
        for upstream in found
    ):
        return "skip"
    if any(upstream["state"] == "pending" for upstream in found):
        return "wait"
    return "go"


def _describe_upstream_runs(
    found: list[dict[str, Any]], states: tuple[str, ...]
) -> str:
    """Say what became of the upstream runs in one of these states, for a message."""
    return " ".join(
        upstream["summary"] for upstream in found if upstream["state"] in states
    )


def _describe_skip(found: list[dict[str, Any]]) -> str:
    """Say why a run is skipped, given what it found of its upstream runs (see `check_upstream_runs`)."""
    # Only the upstream runs whose failure is not allowed for are why the run is skipped.
    return f"Skipped: {_describe_upstream_runs([upstream for upstream in found if not upstream['allow-failure']], ('failed', 'passed-over'))}"


def _describe_unreadable_upstream_run(upstream: Automation | None, state: str) -> str:
    """Say what became of an upstream run, in a sentence that does not name its automation (see `_summarize_upstream_run`)."""
    subject = (
        "An automation that no longer exists"
        if upstream is None
        else "An automation of another organisation"
    )
    if state == "failed":
        return f"{subject} had a run that did not succeed."
    if state == "passed-over":
        return f"{subject} did not run."
    if state == "pending":
        return f"{subject} has a run that has yet to end."
    if state == "succeeded":
        return f"{subject} had a run that succeeded."
    return f"{subject} is not waited for."


def upstream_runs_for_reader(
    run: AutomationRun, may_read: Callable[[Automation], bool] | None = None
) -> tuple[list[dict[str, Any]], str | None]:
    """Tell what a run found of its upstream runs, and why it was skipped, if it was, as far as the reader may know.

    The run records both with the names of the upstream automations (see `check_upstream_runs` and `_skip_automation_run`),
    but those may belong to another organisation, whose automations the reader of this run may not read.
    Of such an upstream automation, or one that no longer exists, the reader learns its ID alone,
    as the automation's dependencies show that anyway.

    :param run:         the run, which may wait for other automations.
    :param may_read:    whether the reader may read an automation, or None for the host and for a reader who may read every automation (admin, admin-reader),
                        who therefore also get the stored sentence, and the upstream run and its due time, for an upstream automation that was deleted.
    :returns:           the upstream runs (see `serialize_automation_run`), and the run's error message.
    """
    found = list((run.plan or {}).get("upstream-runs", []))
    if may_read is None:
        return found, run.last_error_message
    readable_found = []
    hidden = False
    for upstream in found:
        automation = db.session.get(Automation, upstream["automation"])
        if automation is not None and may_read(automation):
            readable_found.append(upstream)
            continue
        hidden = True
        readable_found.append(
            {
                **upstream,
                # When its run was due tells about the upstream automation's schedule, and its run ID about its history.
                "due-at": None,
                "run": None,
                "summary": _describe_unreadable_upstream_run(
                    automation, upstream["state"]
                ),
            }
        )
    message = run.last_error_message
    if run.last_error_type == UPSTREAM_RUN_FAILED:
        if not found:
            # Without what the run found, there is no telling whose automation it was skipped for.
            message = "Skipped: a run it waits for did not succeed."
        elif hidden:
            message = _describe_skip(readable_found)
    return readable_found, message


def _hold_automation_run(
    claimed_run: ClaimedAutomationRun, found: list[dict[str, Any]]
) -> dict[str, Any]:
    """Have a run wait for its upstream runs, releasing the claim on it, as no runner has to hold on to it meanwhile."""
    run = claimed_run.run
    run.dispatch_state = "waiting"
    run.claim_owner = None
    run.claim_expires_at = None
    _finish_attempt(claimed_run.attempt, "waiting", 0)
    db.session.commit()
    message = f"Waiting: {_describe_upstream_runs(found, ('pending',))}"
    # An upstream run may have ended between deciding to wait and saying so,
    # in which case nothing else would come back to this run before the next runner tick.
    released = release_waiting_automation_run(run)
    if released is not None:
        return released
    return {
        "run_id": run.id,
        "job_id": None,
        "n_jobs": 0,
        "dispatch_state": "waiting",
        "message": message,
    }


def _end_skipped_run(
    claimed_run: ClaimedAutomationRun, error_type: str, reason: str
) -> AutomationRun:
    """End a claimed run without queueing any jobs, recording why, and let go of what waits for it."""
    run = claimed_run.run
    now = _now_utc()
    run.dispatch_state = "queued"
    run.dispatch_completed_at = now
    run.execution_state = "skipped"
    run.execution_completed_at = now
    run.last_error_type = error_type
    run.last_error_message = reason
    run.claim_owner = None
    run.claim_expires_at = None
    _finish_attempt(claimed_run.attempt, "skipped", 0)
    db.session.commit()
    # Whatever waits for this run cannot have its input either.
    release_automation_runs_waiting_for(run)
    return run


def _skip_automation_run(
    claimed_run: ClaimedAutomationRun, found: list[dict[str, Any]]
) -> dict[str, Any]:
    """End a run without queueing any jobs, as an upstream run it waits for did not succeed."""
    reason = _describe_skip(found)
    run = _end_skipped_run(claimed_run, UPSTREAM_RUN_FAILED, reason)
    return {
        "run_id": run.id,
        "job_id": None,
        "n_jobs": 0,
        "dispatch_state": "skipped",
        "message": reason,
    }


def release_waiting_automation_run(run: AutomationRun) -> dict[str, Any] | None:
    """Dispatch a waiting run, or skip it, if the upstream runs it waits for ended.

    Another worker or runner may be releasing the same run at the same time, so it is claimed first, and only one of them gets it.
    A failure to dispatch is recorded on the run (see `dispatch_automation_run`), rather than handed to whoever ended the upstream run,
    whose own job succeeded or failed regardless.

    :returns: what the dispatch returned, or None if the run was left waiting.
    """
    db.session.refresh(run)
    if run.dispatch_state != "waiting" or (
        # A run on demand is asked for, so it goes ahead for an inactive automation, too.
        not run.automation.active
        and run.trigger == "schedule"
    ):
        return None
    if check_upstream_runs(run)[0] == "wait":
        return None
    claimed = claim_existing_automation_run(run, dispatch_states=("waiting",))
    if claimed is None:
        return None
    try:
        position = _tick_report_position()
        returns = dispatch_automation_run(claimed)
        _report_to_tick(run, "released", returns.get("message"), position)
        return returns
    except Exception as exc:
        # Any error, whatever its kind, was recorded on the run by the dispatch, which is what the run's owner gets to see.
        # The upstream run ended either way, so its job does not fail on account of the run that waited for it.
        current_app.logger.warning(
            f"Automation run {run.id} failed to dispatch once its upstream runs ended: {exc}"
        )
        return None


def release_automation_runs_waiting_for(upstream_run: AutomationRun) -> None:
    """Dispatch, or skip, the runs that wait for this upstream run, now that it ended.

    This is called wherever a run ends: when its last job ends, when it queued no jobs, when its dispatch failed for good, and when it was skipped.
    A runner also looks at the waiting runs on every tick (see `get_dispatchable_automation_runs`), in case a release here was missed.
    """
    waiting_runs = db.session.scalars(
        select(AutomationRun)
        .join(
            AutomationDependency,
            AutomationDependency.automation_id == AutomationRun.automation_id,
        )
        .where(
            AutomationDependency.upstream_id == upstream_run.automation_id,
            # A run usually waits for the latest upstream run due at or before its own scheduled time (see `get_upstream_due_at`),
            # but after an outage it can wait for a later run, which the upstream automation caught up with (see `_get_catch_up_run`).
            # So every waiting run of the automations that wait for this one is checked, and those waiting for another run are left waiting.
            AutomationRun.dispatch_state == "waiting",
        )
        .order_by(AutomationRun.id)
    ).all()
    for run in waiting_runs:
        release_waiting_automation_run(run)


def _release_runs_waiting_for_ended_run(run: AutomationRun) -> None:
    """Release the runs waiting for this run, if it ended, without letting a database error there reach whoever ended it.

    The callers record how a job or a dispatch ended, which stands whatever becomes of the runs waiting for it;
    a runner picks those up on its next tick instead (see `get_dispatchable_automation_runs`).
    """
    if run.execution_completed_at is None and not _dispatch_was_given_up(run):
        return
    if is_direct_run(run):
        # Nothing waits for a direct run of a job, as the runs waiting for the original run go by that run (see `direct_run_of_automation_job`).
        return
    try:
        release_automation_runs_waiting_for(run)
    except SQLAlchemyError as exc:
        db.session.rollback()
        current_app.logger.warning(
            f"Could not release the automation runs waiting for run {run.id}, so a runner will on its next tick: {exc}"
        )


def pin_automation_run_effective_start(
    run_id: int, start: datetime, prior: datetime | None = None
) -> None:
    """Record when a run is working from, and which data it works with, for an automation which left that to the run time.

    An automation need not say when to start: its parameters then carry no start,
    and each dispatch attempt resolves one from the clock.
    A run resumed hours later would therefore queue its remaining jobs for a later window than the ones it already queued.
    Pin the start the first attempt resolved, so that every later attempt of the same run reads it back instead.
    Only the start is pinned, because the end follows from it and the automation's own duration,
    and stating both alongside a duration is rejected as contradictory.
    A run with offsets needs no pinned start, as its offsets apply to the time the run was due, which a retry shares.

    A forecast's prior is resolved from the clock on each attempt, too (see `resolve_automation_window`),
    so a resumed run would forecast with data recorded after its first attempt, while believed at that attempt's start.
    Pin it as well, so that every attempt of the run computes what its first attempt would have.
    """
    run = db.session.get(AutomationRun, run_id)
    if run is None:
        raise ValueError(f"Automation run {run_id} does not exist.")
    parameters = dict(run.parameters or {})
    pinned = {}
    if parameters.get("start") is None and not any(
        field in parameters for field in ("start-offset", "end-offset")
    ):
        pinned["start"] = start
    if prior is not None and parameters.get("prior") is None:
        pinned["prior"] = prior
    if not pinned:
        return
    for field, moment in pinned.items():
        parameters[field] = moment.astimezone(timezone.utc).isoformat()
    run.parameters = parameters
    db.session.commit()


def ensure_automation_run_job_intents(
    run_id: int, job_specs: list[dict[str, Any]]
) -> list[AutomationRunJob]:
    """Persist immutable logical job intents before any Redis enqueue."""
    run = db.session.get(AutomationRun, run_id)
    if run is None:
        raise ValueError(f"Automation run {run_id} does not exist.")
    existing_intents = {intent.logical_job_key: intent for intent in run.job_intents}
    if existing_intents:
        planned = {spec["logical_job_key"] for spec in job_specs}
        if planned != set(existing_intents):
            # The jobs a retry plans have to be the jobs the run was planned with, or its deterministic IDs say nothing.
            # Configuration that decides how many jobs a run has, such as a forecaster's retrain frequency,
            # can be edited between two attempts, which is what this catches.
            # A plan that leaves one of them out is refused too: those jobs would stay pending for good,
            # while the run reports itself as fully queued.
            raise AutomationRunPlanChanged(
                f"Automation run {run_id} was planned with jobs {sorted(existing_intents)},"
                f" but this attempt plans {sorted(planned)}."
                " The automation was edited in a way that changes the jobs of a run that was already dispatched."
            )
        return [existing_intents[spec["logical_job_key"]] for spec in job_specs]

    run.plan = {
        **dict(run.plan or {}),
        "jobs": [_json_safe(spec) for spec in job_specs],
    }
    intents = []
    for spec in job_specs:
        intent = AutomationRunJob(
            run=run,
            logical_job_key=spec["logical_job_key"],
            rq_job_id=spec["rq_job_id"],
            queue=spec.get("queue", "forecasting"),
            kind=spec["kind"],
            status="pending",
            depends_on=list(spec.get("depends_on", [])),
            payload=_json_safe(spec.get("payload", {})),
        )
        db.session.add(intent)
        intents.append(intent)
    db.session.commit()
    return intents


def mark_automation_job_queued(
    run_id: int, logical_job_key: str, rq_job_id: str
) -> None:
    """Mark one logical job intent as queued in Redis."""
    now = _now_utc()
    intent = db.session.scalars(
        select(AutomationRunJob).filter_by(
            run_id=run_id, logical_job_key=logical_job_key
        )
    ).one()
    intent.status = "queued"
    intent.rq_job_id = rq_job_id
    intent.enqueued_at = intent.enqueued_at or now
    run = intent.run
    run.first_enqueued_at = run.first_enqueued_at or now
    queued_count = run.queued_job_count
    run.dispatch_state = (
        "queued" if queued_count == run.intended_job_count else "partially_queued"
    )
    db.session.commit()


def mark_automation_run_dispatch_queued(
    run_id: int, attempt: AutomationRunAttempt | None = None
) -> None:
    """Mark an automation run as fully queued and release its dispatch claim."""
    now = _now_utc()
    run = db.session.get(AutomationRun, run_id)
    if run is None:
        raise ValueError(f"Automation run {run_id} does not exist.")
    run.dispatch_state = "queued"
    run.dispatch_completed_at = now
    run.claim_owner = None
    run.claim_expires_at = None
    _finish_attempt(attempt, "queued", run.queued_job_count)
    note_dispatch_queued(run)
    db.session.commit()


def mark_automation_run_dispatch_failed(
    run_id: int,
    attempt: AutomationRunAttempt | None,
    error: BaseException,
) -> None:
    """Record a failed dispatch attempt and release the claim, so the run stays retryable.

    The failure may have come from the database itself, so roll back first to get a usable session,
    then re-read the run and the attempt through it.
    """
    db.session.rollback()
    run = db.session.get(AutomationRun, run_id)
    if run is None:
        raise ValueError(f"Automation run {run_id} does not exist.")
    if attempt is not None:
        attempt = db.session.get(AutomationRunAttempt, attempt.id)
    queued_count = run.queued_job_count
    run.dispatch_state = "partially_queued" if queued_count else "failed"
    run.last_error_type = error.__class__.__name__
    run.last_error_message = str(error)
    # Hand the occurrence back rather than making the next runner wait out this attempt's lease,
    # but not before the delay this attempt earned (see `dispatch_retry_delay`).
    run.claim_owner = None
    run.claim_expires_at = _now_utc() + dispatch_retry_delay(
        run.automation, run.attempt_count
    )
    _finish_attempt(attempt, run.dispatch_state, queued_count, error)
    db.session.commit()
    # Only now, as working out the status may roll back the session, which would lose the record of the failure.
    note_dispatch_failed(run.id)
    if _dispatch_was_given_up(run):
        # No runner will pick this occurrence up again, so this is the moment FlexMeasures gives up on dispatching it:
        # only scheduled forecasts and schedules are dispatched again, and only while they have attempts left (see `get_dispatchable_automation_runs`).
        from flexmeasures.data.services.automation_failure_hooks import (
            notify_critical_automation_failure,
        )

        notify_critical_automation_failure(run, "dispatch")
    _release_runs_waiting_for_ended_run(run)


def record_automation_job_started(
    run_id: int | None, logical_job_key: str | None
) -> None:
    """Record that a worker started an automation-created job."""
    run_id = _recording_run_id(run_id)
    if run_id is None or logical_job_key is None:
        return
    now = _now_utc()
    intent = db.session.scalars(
        select(AutomationRunJob).filter_by(
            run_id=run_id, logical_job_key=logical_job_key
        )
    ).one_or_none()
    if intent is None:
        return
    intent.status = "running"
    intent.started_at = intent.started_at or now
    if intent.run.execution_state != "failed":
        intent.run.execution_state = "running"
    intent.run.execution_started_at = intent.run.execution_started_at or now
    db.session.commit()


def job_retry_delay(automation: Automation) -> timedelta:
    """How long a failed job of this automation waits before it is queued again."""
    if automation.job_retry_delay is not None:
        return automation.job_retry_delay
    return AUTOMATION_JOB_DEFAULT_RETRY_DELAY


def _job_retries_end_reason(run: AutomationRun, now: datetime) -> str | None:
    """Say why the failed jobs of this run are not (or no longer) retried, or return None if they may be.

    Only the scheduled runs of the types whose jobs can safely run twice are retried (see `AUTOMATION_RUN_RETRIED_TYPES`).
    Retries stop once the automation's next run is due, as that run computes the same results anew,
    and a schedule computed for an older run must not overwrite a newer one.
    They also stop once the automation is deactivated.
    """
    automation = run.automation
    if (
        run.trigger != "schedule"
        or run.automation_type not in AUTOMATION_RUN_RETRIED_TYPES
        or automation.max_job_retries <= 0
    ):
        return "its automation does not retry failed jobs"
    if not automation.active:
        return "its automation was deactivated"
    next_run = get_next_scheduled_run(automation, run.scheduled_at)
    if next_run is None:
        # The automation is active, so its recurrence or timezone cannot be read, which leaves no way to tell when its next run takes over.
        return "its automation's recurrence does not say when its next run is due"
    if next_run <= floor_to_minute(now):
        return "its automation's next run is due"
    failed = [job for job in run.job_intents if job.status == "failed"]
    if any(job.retry_count >= automation.max_job_retries for job in failed):
        return f"a job failed after {pluralize('retry', automation.max_job_retries, include_count=True)}, the most its automation allows"
    return None


def _run_has_job_retry_pending(run: AutomationRun) -> bool:
    """Whether a failed job of this run is still to be queued again."""
    return any(
        job.status == "failed" and job.retry_due_at is not None
        for job in run.job_intents
    )


def _plan_job_retries(run: AutomationRun, now: datetime) -> str | None:
    """Keep the failed jobs of a run up for a retry, if they all are, and otherwise give up on retrying any of them.

    A run only succeeds once each of its jobs did, so a failed job that will not be retried leaves no point in retrying the others.
    Each failed job says when it is due to be retried; this only clears that once the run's retries end.

    :returns: why the retries ended, or None if they continue.
    """
    reason = _job_retries_end_reason(run, now)
    if reason is not None:
        for job in run.job_intents:
            job.retry_due_at = None
    return reason


def _fetch_rq_job(job: AutomationRunJob) -> Job:
    """Fetch the RQ job that a job of a run was queued as.

    :raises NoSuchJobError: if the job has left Redis since.
    """
    queue = current_app.queues[job.queue]
    return Job.fetch(
        job.rq_job_id, connection=queue.connection, serializer=queue.serializer
    )


def _mark_job_retried(job: AutomationRunJob) -> None:
    """Record on a job of a run that it was put back in its queue (not committed yet)."""
    job.status = "queued"
    job.retry_count += 1
    job.retry_due_at = None
    job.started_at = None
    job.finished_at = None
    job.run.execution_state = "running"


def _claim_job_retry(job: AutomationRunJob) -> bool:
    """Claim the retry of a failed job of a run, so that of two runners ticking at once, only one queues it again (not committed yet).

    The database decides which runner wins, as it does for dispatch (see `claim_existing_automation_run`):
    the update only matches the job as this runner read it, still failed, waiting for a retry, and retried as often as it was then.
    A second runner's update waits for the first one's to be committed, and then matches nothing.
    The row stays locked until the claim is committed or rolled back, so a runner that fails to queue the job leaves it up for a retry.

    :returns: whether this runner claimed the retry.
    """
    claimed = db.session.execute(
        update(AutomationRunJob)
        .where(
            AutomationRunJob.id == job.id,
            AutomationRunJob.status == "failed",
            AutomationRunJob.retry_due_at.is_not(None),
            AutomationRunJob.retry_count == job.retry_count,
        )
        .values(status="queued")
        .execution_options(synchronize_session=False)
    )
    return claimed.rowcount == 1


def _requeue_failed_job(
    job: AutomationRunJob, dependents: list[AutomationRunJob]
) -> bool:
    """Queue a failed job of a run again, under the job ID it had, and let the failed jobs waiting for it wait for it again.

    Each job keeps its arguments, so it computes what it was planned to compute.
    The jobs waiting for it go back to RQ's deferred registry, rather than into the queue,
    because RQ still knows they depend on this job, and queues them itself once it succeeds.
    Queueing them here, too, would run them twice.
    Nothing is queued if another runner claimed the retry first (see `_claim_job_retry`).

    :param dependents:          the failed jobs of the run that wait for this job, directly or through one another.
    :returns:                   whether this runner queued the job again.
    :raises NoSuchJobError:     if one of the jobs has left Redis since.
    :raises InvalidJobOperation: if the job is not listed as failed in Redis.
    """
    if not _claim_job_retry(job):
        return False
    rq_job = _fetch_rq_job(job)
    rq_dependents = [_fetch_rq_job(dependent) for dependent in dependents]
    queue = current_app.queues[job.queue]
    for rq_dependent in rq_dependents:
        # The status page reads a job's error from its meta, which would otherwise outlive the retry.
        rq_dependent.meta.pop("exception", None)
        rq_dependent.save_meta()
        dependent_queue = current_app.queues[rq_dependent.origin]
        dependent_queue.failed_job_registry.remove(rq_dependent)
        rq_dependent.set_status(JobStatus.DEFERRED)
        dependent_queue.deferred_job_registry.add(rq_dependent)
    rq_job.meta.pop("exception", None)
    rq_job.save_meta()
    queue.failed_job_registry.requeue(rq_job)
    for retried in (job, *dependents):
        _mark_job_retried(retried)
    return True


def _failed_dependents(
    run: AutomationRun, keys: set[str], skip: set[str]
) -> list[AutomationRunJob]:
    """Return the failed jobs of a run that wait for one of these jobs, directly or through one another, in the order they were planned."""
    waiting = set(keys)
    dependents = []
    changed = True
    while changed:
        changed = False
        for job in run.job_intents:
            if (
                job.status == "failed"
                and job.logical_job_key not in waiting
                and job.logical_job_key not in skip
                and waiting.intersection(job.depends_on or [])
            ):
                waiting.add(job.logical_job_key)
                dependents.append(job)
                changed = True
    return dependents


def _requeue_due_jobs(run: AutomationRun, now: datetime) -> tuple[int, str | None]:
    """Queue again each failed job of a run that is due for a retry, and whose dependencies all succeeded.

    A job that failed because one before it did, such as a later device of a sequential schedule or a wrap-up job,
    waits for that one again, and runs once it succeeded (see `_requeue_failed_job`).
    A run whose job cannot be queued again ends as failed, as it can no longer succeed,
    also after other jobs of it were queued again.

    :returns: how many jobs were queued again, not counting the jobs that wait for them,
              and why the run's retries ended, or None if they did not.
    """
    statuses = {job.logical_job_key: job.status for job in run.job_intents}
    retried: set[str] = set()
    n_requeued = 0
    for job in run.job_intents:
        if (
            job.status != "failed"
            or job.logical_job_key in retried
            or job.retry_due_at is None
            or job.retry_due_at > now
            or any(statuses.get(key) != "succeeded" for key in job.depends_on or [])
        ):
            continue
        dependents = _failed_dependents(run, {job.logical_job_key}, retried)
        try:
            requeued = _requeue_failed_job(job, dependents)
        except (NoSuchJobError, InvalidJobOperation) as exc:
            # Undo the claim on the job, which was not queued again after all.
            db.session.rollback()
            run.last_error_type = exc.__class__.__name__
            run.last_error_message = f"Job {job.rq_job_id} could not be retried, as it is no longer listed as failed in its queue."
            _end_job_retries(run, now)
            return n_requeued, run.last_error_message
        if not requeued:
            # Another runner queued it again, and reports that; read the job anew, as this runner's copy is out of date.
            db.session.expire(job)
            retried.add(job.logical_job_key)
            continue
        # Record each job as soon as it is back in Redis, so that a later failure does not lose what this one did.
        db.session.commit()
        retried.update(
            {
                job.logical_job_key,
                *(dependent.logical_job_key for dependent in dependents),
            }
        )
        n_requeued += 1
    return n_requeued, None


def _end_job_retries(run: AutomationRun, now: datetime) -> None:
    """Give up on retrying the failed jobs of a run, which ends it as failed, and act on that as on any other failed run."""
    for job in run.job_intents:
        job.retry_due_at = None
    _refresh_run_execution_state(run, now)
    db.session.commit()
    # Only now, so that a failure to work out the status cannot lose the record of the run's end.
    note_run_executed_and_commit(run.id)
    if run.execution_state == "failed":
        from flexmeasures.data.services.automation_failure_hooks import (
            notify_critical_automation_failure,
        )

        notify_critical_automation_failure(run, "execution")
    _release_runs_waiting_for_ended_run(run)


def retry_failed_automation_jobs(now: datetime | None = None) -> None:
    """Queue again the failed jobs of automation runs that are due for a retry, or give up on them once their retries ended.

    An automation retries a failed job up to its ``max_job_retries``, waiting its ``job_retry_delay`` before each retry,
    and only until its next run is due (see `_job_retries_end_reason`).
    Only the failed jobs and the jobs that failed because of them are queued again; jobs that succeeded are not run twice.
    The jobs that failed because of an earlier job wait for it again, and RQ queues them once it succeeded.
    """
    if now is None:
        now = _now_utc()
    runs = db.session.scalars(
        select(AutomationRun)
        .where(
            AutomationRun.job_intents.any(
                and_(
                    AutomationRunJob.status == "failed",
                    AutomationRunJob.retry_due_at.is_not(None),
                )
            )
        )
        .order_by(AutomationRun.scheduled_at, AutomationRun.id)
    ).all()
    for run in runs:
        position = _tick_report_position()
        reason = _job_retries_end_reason(run, now)
        if reason is not None:
            _end_job_retries(run, now)
            _report_to_tick(
                run,
                "retries-ended",
                f"{reason[0].upper()}{reason[1:]}.",
                position,
            )
            continue
        try:
            n_requeued, end_reason = _requeue_due_jobs(run, now)
        except RedisError as exc:
            db.session.rollback()
            current_app.logger.warning(
                f"Could not retry the failed jobs of automation run {run.id}: {exc}"
            )
            continue
        if n_requeued:
            _report_to_tick(
                run,
                "retried",
                f"{pluralize('failed job', n_requeued, include_count=True)} queued again.",
                position,
            )
            position += 1
        if end_reason is not None:
            # A job could not be queued again, which ended the run's retries (see `_requeue_due_jobs`), also when others were.
            _report_to_tick(run, "retries-ended", end_reason, position)


def _refresh_run_execution_state(run: AutomationRun, now: datetime) -> None:
    """Derive a run's execution state from the state of all the jobs it created.

    A failed job keeps the whole run failed:
    a later job succeeding, as the wrap-up job does whatever became of the cycle jobs it reports on,
    must not put the run back to 'running' and bury the failure.
    A failed job that is still to be retried is the exception (see `_plan_job_retries`):
    its run keeps running until the retries succeed, or run out.
    """
    statuses = [job.status for job in run.job_intents]
    finished = all(status in ("succeeded", "failed", "canceled") for status in statuses)
    retry_pending = _run_has_job_retry_pending(run)
    if "failed" in statuses and not retry_pending:
        run.execution_state = "failed"
    elif finished and all(status == "succeeded" for status in statuses):
        run.execution_state = "succeeded"
    else:
        run.execution_state = "running"
    if not retry_pending and (
        finished
        or (
            run.execution_state == "failed"
            and not any(status == "running" for status in statuses)
        )
    ):
        # A failed run is over once nothing of it is running any more:
        # the jobs it has left are a wrap-up that reports on a job which failed, or cycles a failed job blocks.
        # While a sibling job is still computing, though, the run has not ended, whatever became of its first failure.
        run.execution_completed_at = run.execution_completed_at or now


def record_automation_job_succeeded(
    run_id: int | None, logical_job_key: str | None
) -> None:
    """Record that a worker finished an automation-created job successfully."""
    run_id = _recording_run_id(run_id)
    if run_id is None or logical_job_key is None:
        return
    now = _now_utc()
    intent = db.session.scalars(
        select(AutomationRunJob).filter_by(
            run_id=run_id, logical_job_key=logical_job_key
        )
    ).one_or_none()
    if intent is None:
        return
    intent.status = "succeeded"
    intent.finished_at = now
    run = intent.run
    _refresh_run_execution_state(run, now)
    if run.execution_state == "succeeded" and any(
        job.retry_count for job in run.job_intents
    ):
        # The retries made up for every failure, which each job still records, so the run no longer reports one.
        run.last_error_type = None
        run.last_error_message = None
    db.session.commit()
    note_run_executed_and_commit(run.id)
    _release_runs_waiting_for_ended_run(run)


def record_automation_job_failed(
    run_id: int | None,
    logical_job_key: str | None,
    error: BaseException,
) -> None:
    """Record that a worker failed an automation-created job, with the error it failed on."""
    _record_automation_job_failure(
        run_id,
        logical_job_key,
        error.__class__.__name__,
        str(error),
        keeps_run_error=getattr(error, "reports_an_earlier_failure", False),
    )


def record_automation_job_failed_without_running(
    rq_job: Job, error_type: str, error_message: str
) -> None:
    """Record the failure of an automation-created job that was failed without running, on the run that queued it, if one did.

    A job records its own outcome when it runs (see `record_outcome_on_automation_run`).
    A job that a failure earlier in its chain moved straight to a failed state never runs,
    so it is recorded here, or its run would show it as queued for good.
    Its failure only follows from that earlier one, so it does not replace the run's error.
    """
    run_id = (rq_job.meta.get("trigger") or {}).get("automation_run_id")
    if run_id is None:
        return
    _record_automation_job_failure(
        run_id,
        _logical_job_key(run_id, rq_job.id),
        error_type,
        error_message,
        keeps_run_error=True,
    )


def _record_automation_job_failure(
    run_id: int | None,
    logical_job_key: str | None,
    error_type: str | None,
    error_message: str,
    keeps_run_error: bool = False,
) -> None:
    """Record that a worker failed an automation-created job, by the type and message of the error it failed on.

    With `keeps_run_error`, the failure follows from one recorded before, such as a job earlier in the same chain,
    so a run that already holds an error keeps it, and the job's own error is only recorded on the job.

    The job may well have failed on the database itself,
    which leaves the session in an aborted transaction where every further statement is refused.
    Roll back first, so that the failure is still recorded.
    The job's own uncommitted work is lost either way, since it is failing.
    """
    run_id = _recording_run_id(run_id)
    if run_id is None or logical_job_key is None:
        return
    db.session.rollback()
    now = _now_utc()
    intent = db.session.scalars(
        select(AutomationRunJob).filter_by(
            run_id=run_id, logical_job_key=logical_job_key
        )
    ).one_or_none()
    if intent is None:
        return
    if intent.status in ("failed", "succeeded"):
        # A job's failure reaches this twice:
        # the job says so itself, and the queue's exception handler (see `handle_forecasting_exception`) says so for a job that could not.
        # The first of them is the one that counts, so that the moment recorded is the moment the job failed.
        # A job that recorded its success did its work, and can only fail after that while releasing the runs waiting for its run,
        # such as on its timeout, which is no reason to fail the run (a runner releases what it did not get to, see `get_dispatchable_automation_runs`).
        db.session.rollback()
        return
    intent.status = "failed"
    intent.finished_at = now
    intent.last_error_type = error_type
    intent.last_error_message = error_message
    run = intent.run
    # A job failed for an earlier failure only needs that one to be fixed, so it waits for no delay of its own.
    intent.retry_due_at = (
        now if keeps_run_error else now + job_retry_delay(run.automation)
    )
    _plan_job_retries(run, now)
    _refresh_run_execution_state(run, now)
    if not (keeps_run_error and run.last_error_type is not None):
        run.last_error_type = error_type
        run.last_error_message = error_message
    db.session.commit()
    # Only now, so that a failure to work out the status cannot lose the record of the job's failure.
    note_run_executed_and_commit(run.id)
    if run.execution_state == "failed":
        from flexmeasures.data.services.automation_failure_hooks import (
            notify_critical_automation_failure,
        )

        notify_critical_automation_failure(run, "execution")
    _release_runs_waiting_for_ended_run(run)


def reconcile_automation_job_intent(intent: AutomationRunJob) -> bool:
    """Return whether an earlier attempt at this run already created the job this intent describes.

    The record of the run says so for every job that was queued: those are the intents past 'pending'.
    Redis is asked only about an intent that was never queued, because a job that was queued may have left Redis since,
    where a job's hash is dropped once it has run (after ``FLEXMEASURES_PLANNING_TTL``) or expired unstarted (after ``FLEXMEASURES_JOB_TTL``).
    Asking Redis about those, too, would have a retry create them again, under the same IDs, and so compute the same results twice.
    """
    if intent.status != "pending":
        return True
    connection = current_app.queues[intent.queue].connection
    if Job.exists(intent.rq_job_id, connection=connection):
        mark_automation_job_queued(
            intent.run_id, intent.logical_job_key, intent.rq_job_id
        )
        return True
    return False


def reconcile_unfinished_automation_jobs() -> None:
    """Record how jobs ended that could not say so themselves, as the runs waiting for theirs would wait forever otherwise.

    A job reports its own outcome, which it cannot do once it is killed, for instance for running out of memory.
    Redis does know: RQ fails a job whose work-horse died, and one whose worker disappeared altogether once its heartbeat lapsed (see `StartedJobRegistry.cleanup`).
    Every job reports before it leaves Redis, so one that left without reporting is lost, and counts as failed.
    A job that is still queued or running is left alone, however long that takes.
    """
    intents_per_queue: dict[str, list[AutomationRunJob]] = defaultdict(list)
    for intent in db.session.scalars(
        select(AutomationRunJob)
        .join(AutomationRun)
        .where(
            AutomationRun.execution_completed_at.is_(None),
            AutomationRunJob.status.in_(("queued", "running")),
            # A direct run's job is performed by a CLI process rather than a worker, so Redis knows nothing of how it goes.
            ~AutomationRun.plan.has_key(DIRECT_RUN_OF),
        )
        .order_by(AutomationRunJob.id)
    ):
        intents_per_queue[intent.queue].append(intent)
    for queue_name, intents in intents_per_queue.items():
        queue = current_app.queues.get(queue_name)
        if queue is None:
            continue
        try:
            queue.started_job_registry.cleanup()
            jobs = Job.fetch_many(
                [intent.rq_job_id for intent in intents],
                connection=queue.connection,
                serializer=queue.serializer,
            )
        except RedisError as exc:
            # The next tick looks again, and a runner without Redis has more pressing problems.
            current_app.logger.warning(
                f"Could not look up the unfinished jobs on queue '{queue_name}': {exc}"
            )
            continue
        for intent, job in zip(intents, jobs):
            run = intent.run
            was_completed = run.execution_completed_at is not None
            position = _tick_report_position()
            _record_outcome_known_to_redis(intent.run_id, intent.logical_job_key, job)
            db.session.refresh(run)
            if not was_completed and run.execution_completed_at is not None:
                _report_to_tick(run, "reconciled", run.last_error_message, position)


def _record_outcome_known_to_redis(
    run_id: int, logical_job_key: str, job: Job | None
) -> None:
    """Record how a job ended, going by what Redis says about it, if it ended."""
    if job is None:
        _record_automation_job_failure(
            run_id,
            logical_job_key,
            "JobLost",
            "The job left the queue without saying how it ended.",
        )
        return
    status = job.get_status(refresh=False)
    if status == JobStatus.FINISHED:
        record_automation_job_succeeded(run_id, logical_job_key)
    elif status in (JobStatus.FAILED, JobStatus.STOPPED, JobStatus.CANCELED):
        _record_automation_job_failure(
            run_id, logical_job_key, *_error_of_failed_job(job)
        )


def record_automation_run_jobs(run_id: int, jobs: list[tuple[str, str, Job]]) -> None:
    """Record the jobs that a report or plugin run queued, so that the run follows what becomes of them.

    A forecast or schedule run records its jobs before queueing them, under IDs it derives from the run (see `ensure_automation_run_job_intents`).
    A report or plugin run gets its job IDs from RQ, so its jobs are recorded once they are queued.
    A worker may have finished one of them in the meantime, when there was no record yet to report to,
    so whatever Redis already knows to be over is taken from there.
    A run which queued no jobs, such as a report with nothing new to report on, has nothing left to do, so it succeeded.

    :param jobs:    the logical job key, the kind and the RQ job of each job, in the order they were queued.
    """
    run = db.session.get(AutomationRun, run_id)
    if run is None:
        raise ValueError(f"Automation run {run_id} does not exist.")
    now = _now_utc()
    if not jobs:
        run.execution_state = "succeeded"
        run.execution_completed_at = now
        db.session.commit()
        _release_runs_waiting_for_ended_run(run)
        return
    run.plan = {
        **dict(run.plan or {}),
        "jobs": [
            {"logical_job_key": key, "kind": kind, "rq_job_id": job.id}
            for key, kind, job in jobs
        ],
    }
    for key, kind, job in jobs:
        db.session.add(
            AutomationRunJob(
                run=run,
                logical_job_key=key,
                rq_job_id=job.id,
                queue=job.origin,
                kind=kind,
                status="queued",
                enqueued_at=now,
            )
        )
    run.first_enqueued_at = run.first_enqueued_at or now
    db.session.commit()
    for key, _, job in jobs:
        job.refresh()
        _record_outcome_known_to_redis(run_id, key, job)


def _error_of_failed_job(job: Job) -> tuple[str | None, str]:
    """Return the type and message of the error a job already failed on, which its queue's exception handler stored (see `store_job_exception`).

    A job that failed without such a summary is described as well as its traceback allows, without a type.
    """
    # The job was handed over when it was queued, before the worker stored anything on it.
    exception = job.get_meta(refresh=True).get("exception")
    if isinstance(exception, dict) and exception.get("type"):
        return exception["type"], exception.get("message", "")
    return None, failed_job_reason(job) or "unknown error"


def record_outcome_on_automation_run(job_function):
    """Record a job's start and outcome on the automation run that queued it, if one did.

    Decorates the function a schedule, report or plugin job runs.
    The job is looked up by its RQ ID among the jobs its run recorded (see `ensure_automation_run_job_intents` and `record_automation_run_jobs`),
    so a job queued outside a run, or on behalf of a run that never recorded it (such as a fallback schedule job), is left alone.
    A forecast job reports on its own, as its run hands it the key it was recorded under.
    """

    @functools.wraps(job_function)
    def wrapper(*args, **kwargs):
        rq_job = get_current_job()
        run_id = (
            (rq_job.meta.get("trigger") or {}).get("automation_run_id")
            if rq_job is not None
            else None
        )
        if run_id is None:
            return job_function(*args, **kwargs)
        # A report or plugin run records its jobs once they are queued, so a job which starts right away may not find itself yet,
        # in which case it looks again once it is done (or the run catches up from Redis, see `record_automation_run_jobs`).
        logical_job_key = _logical_job_key(run_id, rq_job.id)
        record_automation_job_started(run_id, logical_job_key)
        try:
            result = job_function(*args, **kwargs)
        except Exception as exc:
            # The job may have failed on the database itself, so get a usable session before looking anything up.
            db.session.rollback()
            record_automation_job_failed(
                run_id, logical_job_key or _logical_job_key(run_id, rq_job.id), exc
            )
            raise
        record_automation_job_succeeded(
            run_id, logical_job_key or _logical_job_key(run_id, rq_job.id)
        )
        return result

    return wrapper


def _logical_job_key(run_id: int, rq_job_id: str) -> str | None:
    """Return the key under which a run recorded the job with this RQ ID, if it did."""
    return db.session.scalar(
        select(AutomationRunJob.logical_job_key).filter_by(
            run_id=run_id, rq_job_id=rq_job_id
        )
    )


def _automation_run_of_job(rq_job: Job) -> tuple[AutomationRunJob, int] | None:
    """Return the record of an automation's job on the run that queued it, and that run's ID, or None if the job is not recorded on a run.

    A schedule, report or plugin job names its run in its trigger, and its run recorded it under its RQ ID (see `record_outcome_on_automation_run`).
    A forecast job is handed its run and the key it was recorded under as arguments (see `run_train_predict_cycle_job`).
    """
    run_id = (rq_job.meta.get("trigger") or {}).get("automation_run_id")
    if run_id is None:
        run_id = rq_job.kwargs.get("automation_run_id")
    if run_id is None:
        return None
    logical_job_key = _logical_job_key(run_id, rq_job.id) or rq_job.kwargs.get(
        "logical_job_key"
    )
    if logical_job_key is None:
        return None
    intent = db.session.scalars(
        select(AutomationRunJob).filter_by(
            run_id=run_id, logical_job_key=logical_job_key
        )
    ).one_or_none()
    if intent is None:
        return None
    return intent, run_id


def _new_direct_run(original_intent: AutomationRunJob, rq_job: Job) -> AutomationRun:
    """Record a run on demand for a direct run of a job of another run, with that job on it, and commit it.

    The run is recorded as already dispatched, so that no runner queues its job (see `get_dispatchable_automation_runs`).
    It computes what the job of the original run computes, so it takes that run's revision, parameters and generator.
    """
    original = original_intent.run
    automation = original.automation
    now = _now_utc()
    run = _new_on_demand_run(automation, floor_to_minute(now), "queued")
    run.revision = original.revision
    run.generator_id = original.generator_id
    run.parameters = dict(original.parameters or {})
    run.plan = {
        **dict(run.plan or {}),
        "revision": original.revision,
        "generator_id": original.generator_id,
        DIRECT_RUN_OF: {"run": original.id, "job": rq_job.id},
    }
    owner = _runner_owner()
    run.claimed_at = now
    run.attempt_count = 1
    run.first_enqueued_at = now
    run.dispatch_completed_at = now
    db.session.flush()
    attempt = _new_attempt(run, owner, now)
    _finish_attempt(attempt, "queued", 1)
    db.session.add(
        AutomationRunJob(
            run=run,
            logical_job_key=original_intent.logical_job_key,
            # A job is recorded on one run only, so this record of it gets an ID of its own.
            rq_job_id=f"direct-run-{run.id}-{rq_job.id}",
            queue=original_intent.queue,
            kind=original_intent.kind,
            status="queued",
            enqueued_at=now,
        )
    )
    db.session.commit()
    return run


@contextmanager
def direct_run_of_automation_job(rq_job: Job):
    """Record the direct run of an automation's job (see `flexmeasures jobs run-job --direct-run`) on a run of its own, while it lasts.

    Performed directly, a job reports its start and outcome to the run that queued it, as it would on a worker.
    That run is left as it was, though, such as failed with the error it failed on, so its job's reports go to a new run on demand instead,
    which is marked as a direct run of the original run and job in its plan.
    The beliefs the job saves then have a run that shows it ran.
    That new run pages nobody when it fails, and is left out of the reports on failed runs, as whoever performs it sees the outcome right away.
    Nothing waits for it, either, as the runs waiting for the original run go by the original run.

    Yields the new run, or None for a job that no run recorded, which is performed without recording anything.
    """
    found = _automation_run_of_job(rq_job)
    if found is None:
        yield None
        return
    original_intent, original_run_id = found
    run = _new_direct_run(original_intent, rq_job)
    run_id, logical_job_key = run.id, original_intent.logical_job_key
    token = _direct_run_redirect.set({original_run_id: run_id})
    try:
        yield run
    except BaseException as exc:
        # A job usually records its own failure, but not, for instance, one interrupted at a breakpoint, which would otherwise stay running.
        _record_automation_job_failure(
            run_id, logical_job_key, exc.__class__.__name__, str(exc)
        )
        raise
    else:
        # A job whose function records nothing itself still ended.
        intent = db.session.scalars(
            select(AutomationRunJob).filter_by(
                run_id=run_id, logical_job_key=logical_job_key
            )
        ).one()
        if intent.status not in ("succeeded", "failed"):
            record_automation_job_succeeded(run_id, logical_job_key)
    finally:
        _direct_run_redirect.reset(token)


# Fields naming a sensor that a scheduler records its results on, rather than reads from.
# A scheduler hands its results to `make_schedule` as (sensor, data) pairs, and these are the fields that decide which sensors those are:
# besides the power sensor of each device in the flex-model, its state of charge and its consumption and production sensors,
# plus the aggregates over all devices, which are defined in the flex-context.
#
# NB this list restates at set-up time what a scheduler decides at run time, so the two can drift apart.
# Extend it whenever a flex-model or flex-context field starts naming somewhere results are recorded.
# A field this list misses is not left unchecked so much as checked for the wrong thing:
# the sensor is read as an input, so its creator needs only read access where recording data calls for create-children access.
# A schedule job created by an automation is therefore held to the sensors predicted here (see `sensors_automation_job_may_record_on`),
# so that drift shows up as a refusal rather than a quiet downgrade.
# The list is shared with the access checks on stored flex-configs and schedule triggers (see flexmeasures.auth.loaders).
OUTPUT_SENSOR_FIELDS = SHARED_OUTPUT_SENSOR_FIELDS


def shortest_cron_interval(cronstr: str) -> timedelta:
    """The shortest time there can be between two runs of a (five-field) cron expression.

    Only the minute and hour fields are looked at, and a day is assumed to be followed by another day the expression runs on,
    so this errs on the short side: the answer is never longer than the real shortest interval.
    """
    minutes, hours = croniter(cronstr).expanded[:2]
    minutes = list(range(60)) if minutes == ["*"] else [int(m) for m in minutes]
    hours = list(range(24)) if hours == ["*"] else [int(h) for h in hours]
    times = sorted({hour * 60 + minute for hour in hours for minute in minutes})
    gaps = [later - earlier for earlier, later in zip(times, times[1:])]
    gaps.append(
        times[0] + 24 * 60 - times[-1]
    )  # from the last run of a day to the first of the next
    return timedelta(minutes=min(gaps))


DEFAULT_AUTOMATION_MIN_INTERVAL = timedelta(minutes=15)


def automation_min_interval(
    automation_type: str, setting: dict[str, timedelta] | timedelta | None = None
) -> timedelta:
    """The shortest time between two runs that non-admins may set up for automations of this type.

    :param setting: FLEXMEASURES_AUTOMATION_MIN_INTERVAL (read from the app config if not given):
                    a timedelta for all types, or a timedelta per type or queue, with "default" for types not named.
    """
    if setting is None:
        setting = current_app.config.get(
            "FLEXMEASURES_AUTOMATION_MIN_INTERVAL", DEFAULT_AUTOMATION_MIN_INTERVAL
        )
    if isinstance(setting, dict):
        return setting_for_automation_type(
            setting, automation_type, DEFAULT_AUTOMATION_MIN_INTERVAL
        )
    return setting


def setting_for_automation_type(
    setting: dict[str, Any], automation_type: str, fallback: Any = None
) -> Any:
    """Look up the value of a per-type setting for this automation type.

    A key of the setting names an automation type, or the queue that the jobs of a type go to (such as "ingestion"),
    and "default" holds for the types named neither way.
    The key of the type itself goes before the key of its queue.

    :param fallback: The value for the types named neither way, if the setting holds no "default".
    """
    if automation_type in setting:
        return setting[automation_type]
    handlers = (
        getattr(current_app, "automation_handlers", {}) if has_app_context() else {}
    )
    handler = handlers.get(automation_type)
    if handler is not None and handler.queue in setting:
        return setting[handler.queue]
    return setting.get("default", fallback)


def refuse_too_frequent_cron(
    cronstr: str, min_interval: timedelta, automation_type: str | None = None
) -> None:
    """Refuse a cron expression whose runs can come closer together than the given interval.

    :raises ValidationError: under the "cron" key.
    """
    interval = shortest_cron_interval(cronstr)
    if interval < min_interval:
        kind = f"{automation_type} automations" if automation_type else "automations"
        raise ValidationError(
            {
                "cron": [
                    f"'{cronstr}' can run every {int(interval.total_seconds() // 60)} minute(s),"
                    f" but {kind} may run at most once every {int(min_interval.total_seconds() // 60)} minute(s)."
                ]
            }
        )


def collect_sensors(
    value: Any,
    sensors: dict[int, Sensor] | None = None,
    only_under_output_field: bool = False,
    _under_output_field: bool = False,
) -> list[Sensor]:
    """Collect the sensors referenced anywhere in a (possibly nested) structure.

    Deserialized sensors, deserialized sensor references (``SensorReference``, which wraps a sensor with
    source filters, a default or bounds) and the sensor references that survive deserialization as raw data
    are picked up, the latter being the flex-context and each device's flex-model, which schedulers deserialize themselves.

    :param only_under_output_field: only collect the sensors that are referenced under one of the OUTPUT_SENSOR_FIELDS, at any depth.
    """
    if sensors is None:
        sensors = {}

    def collect(sensor: Sensor | None):
        if sensor is not None and (_under_output_field or not only_under_output_field):
            sensors[sensor.id] = sensor

    if isinstance(value, Sensor):
        collect(value)
    elif isinstance(value, SensorReference):
        # a reference with source filters, a default or bounds, which wraps the sensor it reads
        collect(value.sensor)
    elif isinstance(value, dict):
        for key, item in value.items():
            under_output_field = _under_output_field or key in OUTPUT_SENSOR_FIELDS
            if key == "sensor" and isinstance(item, (int, str)):
                # a sensor reference that was not deserialized, e.g. {"sensor": 12}
                if str(item).isdigit():
                    sensor = db.session.get(Sensor, int(item))
                    if sensor is not None and (
                        under_output_field or not only_under_output_field
                    ):
                        sensors[sensor.id] = sensor
            else:
                collect_sensors(
                    item, sensors, only_under_output_field, under_output_field
                )
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            collect_sensors(item, sensors, only_under_output_field, _under_output_field)
    return list(sensors.values())


def collect_schedule_output_sensors(message: dict) -> list[Sensor]:
    """The sensors that scheduling with this trigger message would record data on.

    That is the power sensor of each device in the flex-model,
    plus any sensor named by a field that defines where generated data goes (see OUTPUT_SENSOR_FIELDS),
    both per device and, for the aggregates, in the flex-context.
    """
    sensors: dict[int, Sensor] = {}
    for device in message.get("flex_model") or []:
        # each device's power sensor is what its schedule is recorded on
        collect_sensors(device.get("sensor"), sensors)
        collect_sensors(
            device.get("sensor_flex_model", device),
            sensors,
            only_under_output_field=True,
        )
    collect_sensors(message.get("flex_context"), sensors, only_under_output_field=True)
    return list(sensors.values())


def describe_cronstr(cronstr: str) -> str:
    """Describe a cron string in natural language, e.g. "At 06:00".

    Explicitly renders times in 24-hour format, as cron-descriptor otherwise
    picks a format based on the system locale.
    """
    options = Options()
    options.use_24hour_time_format = True
    try:
        return get_description(cronstr, options)
    except Exception:
        return cronstr


def floor_to_minute(dt: datetime) -> datetime:
    """Floor a timezone-aware datetime to a UTC minute."""
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("Automation scheduling requires a timezone-aware datetime.")
    return dt.astimezone(timezone.utc).replace(second=0, microsecond=0)


def floor_to_resolution(dt: datetime, resolution: timedelta) -> datetime:
    """Floor an aware datetime to a fixed resolution without losing its DST fold."""
    delta_seconds = resolution.total_seconds()
    floored = dt.timestamp() - (dt.timestamp() % delta_seconds)
    return datetime.fromtimestamp(floored, tz=dt.tzinfo)


def _as_nominal_wall_time(dt: datetime) -> datetime:
    """Represent local wall-clock fields on a transition-free UTC timeline."""
    return datetime(dt.year, dt.month, dt.day, dt.hour, dt.minute, tzinfo=timezone.utc)


def _localize_nominal_time(
    nominal_time: datetime, timezone_info: ZoneInfo, fold: int
) -> datetime:
    """Attach a real timezone to nominal wall-clock fields using the given fold."""
    return datetime(
        nominal_time.year,
        nominal_time.month,
        nominal_time.day,
        nominal_time.hour,
        nominal_time.minute,
        tzinfo=timezone_info,
        fold=fold,
    )


def _is_valid_local_time(
    localized_time: datetime, nominal_time: datetime, timezone_info: ZoneInfo
) -> bool:
    """Return whether a localized time survives a UTC round trip unchanged."""
    round_tripped = localized_time.astimezone(timezone.utc).astimezone(timezone_info)
    return _as_nominal_wall_time(round_tripped) == nominal_time


def _valid_localizations(
    nominal_time: datetime, timezone_info: ZoneInfo
) -> list[datetime]:
    """Return the valid physical instants for a nominal wall-clock minute."""
    localizations = [
        _localize_nominal_time(nominal_time, timezone_info, fold=0),
        _localize_nominal_time(nominal_time, timezone_info, fold=1),
    ]
    valid_localizations = [
        localized_time
        for localized_time in localizations
        if _is_valid_local_time(localized_time, nominal_time, timezone_info)
    ]
    return list(
        {
            localized_time.astimezone(timezone.utc)
            for localized_time in valid_localizations
        }
    )


def _is_ambiguous_wall_time(nominal_time: datetime, timezone_info: ZoneInfo) -> bool:
    """Return whether a wall-clock minute denotes two physical instants."""
    return len(_valid_localizations(nominal_time, timezone_info)) == 2


def _canonical_run_time(nominal_time: datetime, timezone_info: ZoneInfo) -> datetime:
    """Map one wall-clock run to its canonical effective UTC instant.

    Ambiguous times use the earlier fold.
    Nonexistent times become effective at the first valid minute after the clock jump.
    """
    valid_localizations = _valid_localizations(nominal_time, timezone_info)
    if valid_localizations:
        return min(valid_localizations)

    first_valid_nominal_time = nominal_time
    for _ in range(60 * 48):
        first_valid_nominal_time += timedelta(minutes=1)
        valid_localizations = _valid_localizations(
            first_valid_nominal_time, timezone_info
        )
        if valid_localizations:
            return min(valid_localizations)
    raise ValueError(
        f"Could not find a valid local time after {nominal_time.isoformat()} in {timezone_info.key}."
    )


def _cron_evaluation_time(now: datetime, timezone_info: ZoneInfo) -> datetime:
    """Return the nominal wall time through which cron runs have happened.

    During the second fold of a repeated interval, the entire first fold has already happened.
    Evaluate through the end of that repeated wall interval, so missed runs are coalesced instead of replayed minute by minute.
    """
    localized_now = now.astimezone(timezone_info)
    nominal_now = _as_nominal_wall_time(localized_now)
    if localized_now.fold != 1 or not _is_ambiguous_wall_time(
        nominal_now, timezone_info
    ):
        return nominal_now

    nominal_after_overlap = nominal_now
    for _ in range(60 * 48):
        nominal_after_overlap += timedelta(minutes=1)
        if not _is_ambiguous_wall_time(nominal_after_overlap, timezone_info):
            return nominal_after_overlap - timedelta(minutes=1)
    raise ValueError(
        f"Could not find the end of the repeated local-time interval in {timezone_info.key}."
    )


def get_latest_scheduled_run(automation: Automation, now: datetime) -> datetime:
    """Return the latest canonical run for an automation through ``now``."""
    now = floor_to_minute(now)
    timezone_info = ZoneInfo(automation.timezone)
    evaluation_time = _cron_evaluation_time(now, timezone_info)
    if croniter.match(automation.cronstr, evaluation_time):
        nominal_run = evaluation_time
    else:
        nominal_run = croniter(automation.cronstr, evaluation_time).get_prev(datetime)
    scheduled_at = _canonical_run_time(nominal_run, timezone_info)
    if scheduled_at > now:
        raise ValueError(
            f"Cron run {nominal_run.isoformat()} in {automation.timezone} resolves after {now.isoformat()}."
        )
    return scheduled_at


def get_next_scheduled_run(automation: Automation, now: datetime) -> datetime | None:
    """Return the next canonical run after ``now``, or none while inactive.

    Use the same wall-clock and DST rules as the dispatcher.
    The cursor is not consulted: this is the next scheduled clock time, not a pending catch-up run.
    """
    if not automation.active:
        return None
    now = floor_to_minute(now)
    try:
        timezone_info = ZoneInfo(automation.timezone)
        evaluation_time = _cron_evaluation_time(now, timezone_info)
        nominal_run = croniter(automation.cronstr, evaluation_time).get_next(datetime)
        scheduled_at = _canonical_run_time(nominal_run, timezone_info)
        return scheduled_at if scheduled_at > now else None
    except (CroniterError, ValueError, ZoneInfoNotFoundError):
        # A stale or invalid stored recurrence should not break the listing API.
        return None


def get_due_automations(now: datetime | None = None) -> list[DueAutomation]:
    """Return the newest unhandled run for each active automation."""
    if now is None:
        now = server_now()
    now = floor_to_minute(now)
    active_automations = (
        db.session.scalars(select(Automation).filter_by(active=True)).unique().all()
    )
    due_automations = []
    for automation in active_automations:
        try:
            scheduled_at = get_latest_scheduled_run(automation, now)
        except (CroniterError, ValueError, ZoneInfoNotFoundError) as exc:
            current_app.logger.error(
                "Skipping automation %s (%r), because its next run could not be calculated: %s",
                automation.id,
                automation.name,
                exc,
            )
            continue
        expected_cursor = automation.cursor
        cursor = expected_cursor
        if cursor is None:
            cursor = floor_to_minute(automation.created_at) - timedelta(minutes=1)
        if scheduled_at > cursor:
            due_automations.append(
                DueAutomation(
                    automation=automation,
                    scheduled_at=scheduled_at,
                    expected_cursor=expected_cursor,
                    expected_cronstr=automation.cronstr,
                    expected_timezone=automation.timezone,
                )
            )
    return due_automations


class RecurringAutomationFixesAMoment(ValueError):
    """Raised when an automation's parameters, or a schedule automation's flex config, pin a moment in time.

    Such a value would be stale on the automation's next run, so it cannot configure a recurring automation.
    In a schedule automation's flex config, it would also resolve to a different flex config every run,
    and so to a different data source each time, leaving the sensor with an unbounded number of them, one per run.
    """


# Fields in an automation's parameters that pin a moment in time, with what pinning each does to the automation's runs.
# A forecast automation's "train-start" is not among them: it is part of the forecaster's config, not of the parameters,
# and a fixed start of the training data is a legitimate choice for a recurring forecast.
FIXED_MOMENT_FIELDS = {
    "start": "compute the same period",
    "end": "compute the same period",
    "prior": "ignore the data recorded since then",
    "belief_time": "ignore the data recorded since then",  # a report's legacy name for "prior"
}


WINDOW_FIELDS = ("start-offset", "end-offset", "duration")


def validate_automation_window(parameters: dict, automation_type: str) -> None:
    """Check that an automation's parameters describe its window in a way every run can resolve.

    Two of "start-offset", "end-offset" and "duration" describe a window; all three at once are refused.
    One field alone describes a window too, where the automation type has a default for the other end:
    a forecast or schedule automation takes a "start-offset" or a "duration" alone, as it starts at the run time by default,
    and a report automation takes a "start-offset" or an "end-offset" alone,
    as it ends at the run time, or starts where the last successful report ended, by default.
    So a forecast or schedule automation needs a "start-offset" or a "duration" with its "end-offset",
    as it would otherwise start at the run time but end relative to the claimed cron occurrence,
    and a report automation needs an offset with its "duration", as without one it has nothing to measure the duration from.

    :raises marshmallow.ValidationError: if the offsets or their combination are invalid.
    """
    given = [field for field in WINDOW_FIELDS if field in parameters]
    for offset_field in ("start-offset", "end-offset"):
        if offset_field in given:
            try:
                validate_offset_chain(parameters[offset_field])
            except ValueError as e:
                raise ValidationError(f"Invalid {offset_field}: {e}")
    if len(given) == 3:
        raise ValidationError(
            "Give two of 'start-offset', 'end-offset' and 'duration', not all three, as any two of them already fix the third."
        )
    if (
        automation_type in ("forecasting", "scheduling")
        and "end-offset" in given
        and len(given) == 1
    ):
        raise ValidationError(
            "Give a 'start-offset' or a 'duration' along with an 'end-offset'."
        )
    if automation_type == "reporting" and given == ["duration"]:
        raise ValidationError(
            "Give a 'start-offset' or an 'end-offset' along with a report automation's 'duration'."
        )
    if "duration" in given:
        try:
            duration = isodate.parse_duration(parameters["duration"])
        except (ISO8601Error, TypeError) as e:
            raise ValidationError(f"Invalid duration: {e}")
        reference = pd.Timestamp("2000-01-01", tz="UTC")
        if _add_duration(reference, duration) <= reference:
            raise ValidationError(
                "The duration must be positive, or every run would cover an empty or inverted window."
            )


def _check_window_is_positive(start: pd.Timestamp, end: pd.Timestamp) -> None:
    """Refuse a window that its offsets and duration resolve to ending before it starts, which no run can cover."""
    if pd.Timestamp(end) <= pd.Timestamp(start):
        raise ValidationError(
            f"The offsets resolve to a window from {pd.Timestamp(start).isoformat()} to {pd.Timestamp(end).isoformat()},"
            " which does not end after it starts."
        )


def _apply_offsets(moment: pd.Timestamp, offset_chain: str, field: str) -> pd.Timestamp:
    """Apply an automation's offset chain, refusing one it cannot apply as invalid parameters, as on creation (see `validate_automation_window`)."""
    try:
        return apply_offset_chain(moment, offset_chain)
    except ValueError as e:
        raise ValidationError(f"Invalid {field}: {e}") from e


def _window_anchor(
    automation_timezone: str, scheduled_at: datetime | None
) -> pd.Timestamp:
    """The moment an automation's offsets apply to: the run's claimed cron occurrence, or now for a run on demand, on the automation's clock."""
    if scheduled_at is None:
        scheduled_at = server_now()
    return pd.Timestamp(floor_to_minute(scheduled_at)).tz_convert(
        ZoneInfo(automation_timezone)
    )


def _add_duration(moment: pd.Timestamp, duration, sign: int = 1) -> pd.Timestamp:
    """Add (or, with a negative sign, subtract) an ISO 8601 duration, keeping calendar durations such as a month calendar-aware.

    Other durations count real time, as elsewhere in FlexMeasures, so a day across a daylight saving time transition lasts 24 hours.
    """
    # A datetime would count wall-clock time when both sides share a timezone, where a Timestamp counts real time.
    moment = pd.Timestamp(moment)
    if isinstance(duration, str):
        duration = isodate.parse_duration(duration)
    if isinstance(duration, isodate.Duration):
        offset = pd.DateOffset(
            years=int(duration.years),
            months=int(duration.months),
            days=duration.tdelta.days,
            seconds=duration.tdelta.seconds,
            microseconds=duration.tdelta.microseconds,
        )
        return moment + offset if sign > 0 else moment - offset
    return moment + duration if sign > 0 else moment - duration


def resolve_automation_window(
    parameters: dict,
    automation_type: str,
    automation_timezone: str,
    scheduled_at: datetime | None = None,
) -> dict:
    """Turn a forecast or schedule automation's offsets into the start, end or duration its data generator takes.

    The offsets apply to the run's claimed cron occurrence, or to now for a run on demand, on the automation's own clock,
    so a delayed run still covers the window it was due for.
    Without offsets, the window is passed on as it is, so the data generator's defaults apply,
    such as starting at the run time, which keeps a caught-up run current.
    A forecast is believed at the time it is computed, with or without offsets,
    so it gets a prior of now, unless its parameters already carry one, such as the one its run pinned on a first attempt.
    Report automations resolve their window in `prepare_report_parameters`, which also knows where the last report ended.
    """
    message = dict(parameters)
    if automation_type == "forecasting":
        # A forecast with an explicit start is believed at that start unless told otherwise,
        # while an automation's forecast should be believed when it is computed, using only the data recorded by then,
        # also when its job only runs later, or when a resumed run queues it hours later.
        message.setdefault("prior", server_now().isoformat())
    start_offset = message.pop("start-offset", None)
    end_offset = message.pop("end-offset", None)
    if start_offset is None and end_offset is None:
        return message
    anchor = _window_anchor(automation_timezone, scheduled_at)
    # As Timestamps, which count real time when subtracted, rather than as datetimes,
    # which count wall-clock time when they share a timezone, so that the day the clocks go forward lasts 23 hours.
    end = (
        pd.Timestamp(_apply_offsets(anchor, end_offset, "end-offset"))
        if end_offset is not None
        else None
    )
    if start_offset is not None:
        start = pd.Timestamp(_apply_offsets(anchor, start_offset, "start-offset"))
    elif "duration" in message:
        start = _add_duration(end, message["duration"], sign=-1)
    else:
        # Refused on creation (see `validate_automation_window`), so this is a stored automation from before that check.
        raise ValidationError(
            "An 'end-offset' needs a 'start-offset' or a 'duration' to say where the window starts."
        )
    if end is not None:
        _check_window_is_positive(start, end)
    message["start"] = start.isoformat()
    if end is not None and "duration" not in message:
        if automation_type == "scheduling":
            message["duration"] = isodate.duration_isoformat(end - start)
        else:
            message["end"] = end.isoformat()
    return message


def refuse_fixed_moments(parameters: dict, automation_type: str) -> None:
    """Refuse parameters that pin a moment in time, which every run of the automation would share.

    An automation runs again and again on the server clock,
    so a fixed start or end has every run compute the same period,
    and a fixed prior has every run ignore the data recorded since then.
    Left out, each is resolved from the time of the run.

    :raises RecurringAutomationFixesAMoment: if any of those fields is given.
    """
    from flexmeasures.data.automations import get_automation_handler
    from flexmeasures.utils import flexmeasures_inflection

    fixed_fields = [field for field in FIXED_MOMENT_FIELDS if field in parameters]
    if not fixed_fields:
        return
    consequences = list(
        dict.fromkeys(FIXED_MOMENT_FIELDS[field] for field in fixed_fields)
    )
    if {"start", "end"} & set(fixed_fields):
        hint = (
            " Describe the window with two of 'start-offset', 'end-offset' and 'duration' instead,"
            " where the offsets are Pandas offsets applied to each run's scheduled time in the automation's timezone,"
        )
        hint += (
            " or leave the timing out to report on the period since the last successful report."
            if automation_type == "reporting"
            else " or leave the timing out to start at the time of each run."
        )
    else:
        hint = " Leave it out to take into account the data recorded up to each run."
    raise RecurringAutomationFixesAMoment(
        f"{flexmeasures_inflection.join_words_into_a_list([repr(field) for field in fixed_fields])}"
        f" {'fixes' if len(fixed_fields) == 1 else 'fix'} a moment in time,"
        f" so every run of this {get_automation_handler(automation_type).result_noun} automation would {' and '.join(consequences)}."
        + hint
    )


class AutomationRunClaimLost(Exception):
    """Raised when a runner's claim on a run has gone before it got to dispatching it."""


class AutomationRunPlanChanged(Exception):
    """Raised when a retry of a durable automation run plans other jobs than the run was planned with."""


class AutomationSensorsUnknown(Exception):
    """Raised when the sensors an automation involves cannot be worked out.

    Callers that decide whether something is allowed must let this propagate rather than treat it as "no sensors",
    because an automation with no known sensors would otherwise pass every check on the sensors it involves.
    """


def _flatten_validation_messages(messages: Any, path: str = ""):
    """Yield each message of a marshmallow `ValidationError` with the path to its field, such as "past-regressors[0]"."""
    if isinstance(messages, dict):
        for key, value in messages.items():
            if key == "_schema":
                # An error about the schema as a whole belongs to the field holding it.
                sub_path = path
            elif isinstance(key, int):
                sub_path = f"{path}[{key}]"
            else:
                sub_path = f"{path}.{key}" if path else str(key)
            yield from _flatten_validation_messages(value, sub_path)
    elif isinstance(messages, (list, tuple)):
        for message in messages:
            yield from _flatten_validation_messages(message, path)
    else:
        yield path, str(messages)


def describe_automation_error(exc: Exception) -> str:
    """Say what went wrong in one line, for an automation's status message and the CLI.

    A marshmallow `ValidationError` holds its messages in a nested dict, which reads poorly as it is,
    so its messages are listed by field path instead, e.g. "past-regressors[0]: No sensor found with ID 10.",
    several joined with "; ". Any other error is described by its own message.
    """
    if not isinstance(exc, ValidationError):
        return str(exc)
    return "; ".join(
        f"{path}: {message}" if path else message
        for path, message in _flatten_validation_messages(exc.messages)
    )


def resolve_schedule_automation_sensors(
    parameters: dict, asset_id: int, automation_timezone: str | None = None
) -> dict[str, list[Sensor]]:
    """Resolve the sensors declared by a prepared schedule trigger.

    The trigger message is loaded for its timing and its asset only.
    The flex config goes to the scheduler as it was written, because a data generator deserializes its own config:
    `collect_flex_config` merges what the asset tree holds with what the message carries, reading sensors by id,
    so handing it an already-deserialized config gives it `Sensor` objects where it expects ids.

    A `ValidationError` is left to the caller, which reports it against the parameters the user sent.
    A scheduler that cannot work out its config raises `NotImplementedError`, `ValueError` or an `SQLAlchemyError`,
    which says only that these sensors cannot be determined, so it is reported as such rather than reaching the caller as an unexpected failure.

    :raises marshmallow.ValidationError: if the parameters do not form a valid schedule trigger.
    :raises AutomationSensorsUnknown: if the scheduler cannot work out the config the sensors follow from.
    """
    from sqlalchemy.exc import SQLAlchemyError

    from flexmeasures.data.schemas.scheduling import AssetTriggerSchema
    from flexmeasures.data.services.scheduling import find_scheduler_class
    from flexmeasures.data.services.utils import get_scheduler_instance

    message = prepare_schedule_trigger_message(
        parameters, asset_id, automation_timezone
    )
    trigger_data = AssetTriggerSchema().load(deepcopy(message))
    try:
        start = trigger_data["start_of_schedule"]
        scheduler_params = {
            "start": start,
            "end": start + trigger_data["duration"],
            "belief_time": trigger_data.get("belief_time"),
            "resolution": trigger_data.get("resolution"),
            "flex_model": message.get("flex-model"),
            "flex_context": message.get("flex-context", {}),
        }
        scheduler_class = find_scheduler_class(trigger_data["asset"])
        scheduler = get_scheduler_instance(
            scheduler_class=scheduler_class,
            asset_or_sensor=trigger_data["asset"],
            scheduler_params=scheduler_params,
        )
        scheduler.collect_flex_config()
        scheduler.deserialize_config()
    except (NotImplementedError, ValueError, SQLAlchemyError) as exc:
        if isinstance(exc, SQLAlchemyError):
            # The session is unusable until the failed transaction is rolled back,
            # and the caller goes on to render a response through it.
            db.session.rollback()
        raise AutomationSensorsUnknown(
            f"Could not determine the sensors of schedule automation on asset {asset_id}: {describe_automation_error(exc)}"
        ) from exc

    resolved_trigger = {
        "flex_model": scheduler.flex_model,
        "flex_context": scheduler.flex_context,
    }
    output_sensors = collect_schedule_output_sensors(resolved_trigger)
    output_sensor_ids = {sensor.id for sensor in output_sensors}
    input_sensors = [
        sensor
        for sensor in collect_sensors(resolved_trigger)
        if sensor.id not in output_sensor_ids
    ]
    return {
        "input_sensors": input_sensors,
        "output_sensors": output_sensors,
    }


def resolve_automation_sensors(
    automation: Automation, automation_run: AutomationRun | None = None
) -> dict[str, list[Sensor]]:
    """Work out which sensors an automation reads from and writes to on each run, or on the given run.

    A run computes with the data source and the parameters it was planned with,
    which differ from the automation's own once the automation has been edited since.

    Forecast and report sensors are derived from the data generator,
    while schedule sensors are derived from the same prepared trigger message used to queue the scheduling job.
    Raises `AutomationSensorsUnknown` if that cannot be done, e.g. because a forecast automation has no data generator,
    because its generator is not registered in this FlexMeasures instance,
    or because its parameters no longer load (say, after a sensor was deleted).
    Use this wherever the answer decides whether something is permitted; use `get_automation_sensors` for display.
    """
    planned_parameters = dict(
        (automation_run if automation_run is not None else automation).parameters or {}
    )
    if automation.type == "scheduling":
        try:
            return resolve_schedule_automation_sensors(
                planned_parameters,
                automation.asset_id,
                automation.timezone,
            )
        except (NotImplementedError, ValidationError, ValueError) as exc:
            raise AutomationSensorsUnknown(
                f"Could not determine the sensors of schedule automation {automation.id}: {describe_automation_error(exc)}"
            ) from exc
    generator = generator_of_run(automation, automation_run)
    if generator is None:
        raise AutomationSensorsUnknown(
            f"Automation {automation.id} has no data generator, so the sensors it involves are unknown."
        )
    try:
        data_generator = generator.data_generator
        parameters = planned_parameters
        if automation.type == "reporting":
            parameters = prepare_report_parameters(
                parameters,
                automation.cronstr,
                automation.timezone,
                automation_id=automation.id,
            )
        else:
            parameters = resolve_automation_window(
                parameters, automation.type, automation.timezone
            )
        return resolve_data_generator_sensors(
            data_generator,
            data_generator._parameters_schema.load(parameters),
        )
    except (NotImplementedError, ValidationError) as e:
        raise AutomationSensorsUnknown(
            f"Could not determine the sensors of automation {automation.id}: {describe_automation_error(e)}"
        ) from e


def get_automation_sensors(automation: Automation) -> dict[str, list[Sensor]]:
    """Look up which sensors an automation reads from and writes to on each run, for display purposes.

    Automations whose sensors cannot be worked out report no sensors, so that one broken automation
    does not keep a page or an API response from rendering.
    Do not use this to decide whether something is permitted, as "no sensors" then reads as "nothing to check":
    call `resolve_automation_sensors` instead and let its error propagate.
    """
    try:
        return resolve_automation_sensors(automation)
    except AutomationSensorsUnknown as e:
        current_app.logger.warning(str(e))
        return {"input_sensors": [], "output_sensors": []}


def automation_id_of_job(rq_job) -> int | None:
    """Return the id of the automation that triggered a job, or None if no automation did."""
    trigger = (rq_job.meta.get("trigger") if rq_job else None) or {}
    if trigger.get("origin") != "automation":
        return None
    return trigger.get("automation_id")


def sensors_automation_job_may_record_on(rq_job) -> set[int] | None:
    """Return the sensor ids an automation-triggered job was cleared to record on, or None if it is not one.

    An automation's output sensors are checked against its creator's permissions when the automation is created,
    which is the only moment a user is present.
    A data generator decides at run time which sensors it returns results for, though,
    so a job holds it to the sensors that were checked, turning a write on anything else into a refusal.
    For a schedule this matters because its output sensors are predicted from the fields that name them (see `OUTPUT_SENSOR_FIELDS`),
    so a sensor named by some other field was only ever checked for read access, as the prediction reads it as an input.
    For a report, the output sensors are named in its parameters, but the reporter is free to return results for others.

    Returns None where there is nothing to hold the job to: a job that is not an automation's,
    or an automation deleted since the job was queued.
    An automation whose sensors cannot be determined returns an empty set instead, which permits nothing:
    a guard that cannot work out what is allowed should not conclude that everything is.
    """
    automation_id = automation_id_of_job(rq_job)
    if automation_id is None:
        return None

    automation = db.session.get(Automation, automation_id)
    if automation is None:
        return None
    # A job queued before the automation was edited computes what its run was planned with,
    # so it is held to the sensors of that plan.
    run_id = (rq_job.meta.get("trigger") or {}).get("automation_run_id")
    automation_run = db.session.get(AutomationRun, run_id) if run_id else None
    try:
        sensors = resolve_automation_sensors(automation, automation_run)[
            "output_sensors"
        ]
    except AutomationSensorsUnknown as exc:
        current_app.logger.error(
            f"Cannot check which sensors automation {automation_id} may record on, so it records nothing: {exc}"
        )
        return set()
    return {sensor.id for sensor in sensors}


def get_automations_feeding_sensor(sensor: Sensor) -> list[Automation]:
    """Find the automations that write data to the given sensor.

    Only automations on the sensor's own asset or on one of its ancestors are considered,
    as an automation may only write to its asset's subtree (see `validate_automation_output_scope`).
    Working out the output sensors requires setting up each candidate's data generator,
    so this keeps the work proportional to the number of automations that could feed this sensor.

    Note that this does not filter by permission: callers showing these to a user
    should check read access on each automation (e.g. with `user_can_read`).
    """
    candidate_automations = db.session.scalars(
        select(Automation).filter(
            Automation.asset_id.in_(asset_and_ancestor_ids(sensor.generic_asset_id))
        )
    ).unique()
    return [
        automation
        for automation in candidate_automations
        if sensor.id in [output.id for output in automation.output_sensors]
    ]


def prepare_schedule_trigger_message(
    parameters: dict,
    asset_id: int,
    automation_timezone: str | None = None,
    scheduled_at: datetime | None = None,
) -> dict:
    """Complete stored schedule parameters into a message for the AssetTriggerSchema.

    Any offsets are resolved into a start and a duration (see `resolve_automation_window`),
    on the automation's clock, or the platform's where no automation timezone is given.
    The asset id is injected, and without offsets the (required) schedule start defaults to now,
    floored to the message's resolution (if given, otherwise to the minute),
    so recurring automations produce fresh schedules on each run.
    """
    message = resolve_automation_window(
        parameters,
        "scheduling",
        automation_timezone or str(get_timezone()),
        scheduled_at,
    )
    message["id"] = asset_id
    if "start" not in message:
        start = server_now()
        if message.get("resolution") is not None:
            try:
                resolution = isodate.parse_duration(message["resolution"])
            except (ISO8601Error, TypeError) as exc:
                raise ValidationError(
                    {"resolution": ["Not a valid ISO 8601 duration."]}
                ) from exc
            if not isinstance(resolution, timedelta) or resolution <= timedelta(0):
                raise ValidationError(
                    {
                        "resolution": [
                            "Schedule resolution must be a positive, fixed duration."
                        ]
                    }
                )
            start = floor_to_resolution(start, resolution)
        else:
            start = floor_to_minute(start)
        message["start"] = start.isoformat()
    return message


def validate_offset_chain(offset_chain: str):
    """Raise a ValueError on any offset that apply_offset_chain cannot apply.

    Valid offsets are Pandas offset strings, also as spelled before pandas 3, plus "DB" (day begin) and "HB" (hour begin).
    """
    for offset in str(offset_chain).split(","):
        offset = offset.strip()
        if offset.lower() in ("db", "hb"):
            continue
        parse_offset(offset)


def _last_run_redis_key(automation_id: int) -> str:
    return f"automation-last-run:{automation_id}"


def record_automation_run(automation_id: int, now: datetime | None = None) -> bool:
    """Remember (in Redis) until when a report automation's reports reach, so its next default window starts there.

    The reporting job records the end of its report window once it has succeeded (see run_report_job),
    so a failed report job does not leave a permanent gap in the reported periods.
    Only report automations use this: forecasts and schedules do not continue from where the previous run ended.
    """
    from redis.exceptions import WatchError

    if now is None:
        now = server_now()
    candidate = floor_to_minute(now)
    key = _last_run_redis_key(automation_id)
    connection = current_app.redis_connection
    while True:
        with connection.pipeline() as pipeline:
            try:
                pipeline.watch(key)
                value = pipeline.get(key)
                if value:
                    if isinstance(value, bytes):
                        value = value.decode()
                    try:
                        current = floor_to_minute(datetime.fromisoformat(value))
                    except ValueError:
                        current = None
                    if current is not None and current >= candidate:
                        pipeline.unwatch()
                        return False
                pipeline.multi()
                pipeline.set(key, candidate.isoformat())
                pipeline.execute()
                return True
            except WatchError:
                # Another worker updated the coverage after our read.
                # Re-read it, and only advance from the new value.
                continue


def get_automation_last_run(automation_id: int) -> datetime | None:
    """Until when this automation's work is covered, if known (the record lives in Redis)."""
    from flask import current_app

    value = current_app.redis_connection.get(_last_run_redis_key(automation_id))
    if not value:
        return None
    if isinstance(value, bytes):
        value = value.decode()
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def prepare_report_parameters(
    parameters: dict,
    cronstr: str,
    automation_timezone: str,
    now: datetime | None = None,
    automation_id: int | None = None,
    scheduled_at: datetime | None = None,
) -> dict:
    """Complete stored report parameters into a message for the ReporterParametersSchema.

    The (required) start and end of the report are resolved on each run:

    - "start-offset" and "end-offset" fields hold comma-separated Pandas offsets, such as "-1D,DB" for the start of the previous day,
      applied to the run time in the automation's timezone.
      A "duration" can take the place of either one.
    - Without offsets, the window runs since the end of the automation's last successfully covered window,
      falling back to the last cron period, from the previous cron fire time until the run time, when none is known, such as on the first run.
    """
    message = dict(parameters)
    if scheduled_at is None:
        scheduled_at = now if now is not None else server_now()
    scheduled_at = floor_to_minute(scheduled_at)

    # Offsets are applied on the automation's own clock, the one its cron string is read in,
    # so that "DB" means midnight where the user who set up the automation expects it.
    tz = ZoneInfo(automation_timezone)
    now = scheduled_at.astimezone(tz)

    # A report automation cannot fix its window (see `refuse_fixed_moments`), so offsets apply to the run time.
    start_offset = message.pop("start-offset", None)
    end_offset = message.pop("end-offset", None)
    duration = message.pop("duration", None)
    start = (
        _apply_offsets(pd.Timestamp(now), start_offset, "start-offset")
        if start_offset is not None
        else None
    )
    end = (
        _apply_offsets(pd.Timestamp(now), end_offset, "end-offset")
        if end_offset is not None
        else None
    )
    # A duration goes with one of the offsets (see `validate_automation_window`), and fixes the other end of the window.
    if duration is not None:
        if start is not None and end is None:
            end = _add_duration(start, duration)
        elif end is not None and start is None:
            start = _add_duration(end, duration, sign=-1)
    # Where the offsets (and duration) fix both ends, the window has to be one a run can cover.
    # A start carried over from the last successful report is not checked here: it is not the automation's to fix.
    if start is not None and end is not None:
        _check_window_is_positive(start, end)

    # Default to the window since the last covered window's end,
    # falling back to the last cron period, from the previous cron fire time until the run time.
    if start is None:
        last_run = (
            get_automation_last_run(automation_id)
            if automation_id is not None
            else None
        )
        if last_run is not None:
            start = last_run
        else:
            nominal_scheduled_at = _as_nominal_wall_time(scheduled_at.astimezone(tz))
            previous_nominal = croniter(cronstr, nominal_scheduled_at).get_prev(
                datetime
            )
            start = _canonical_run_time(previous_nominal, tz)
            # A skipped wall time can canonicalize to the first valid instant after the gap, which may be the current run.
            # Step back once more, so the first report still covers a non-empty cron period.
            if start >= scheduled_at:
                previous_nominal = croniter(cronstr, previous_nominal).get_prev(
                    datetime
                )
                start = _canonical_run_time(previous_nominal, tz)
            if end is not None:
                # An "end-offset" moves the end of the window away from the run time, so the cron period moves along with it.
                # Otherwise, a first report ending before the previous cron fire time would have no period to cover.
                # The period is taken on the wall clock, so that a daily report still starts at midnight across a clock change.
                cron_period = nominal_scheduled_at - previous_nominal
                end_nominal = _as_nominal_wall_time(
                    pd.Timestamp(end).to_pydatetime().astimezone(tz)
                )
                start = _canonical_run_time(end_nominal - cron_period, tz)
    if end is None:
        end = now

    # A start carried over from the last successful report can sit at or after the end,
    # where an "end-offset" alone reaches back no further than what was already covered,
    # for instance when an hourly automation reports up to midnight, or after its "end-offset" was moved back.
    # Such a window is left empty (see `_run_report_automation`, which then queues no job).
    if pd.Timestamp(start) > pd.Timestamp(end):
        current_app.logger.warning(
            f"Report automation {automation_id} reaches back to {pd.Timestamp(end).isoformat()},"
            f" which the last successful report already covered, up to {pd.Timestamp(start).isoformat()}."
            " Nothing is reported until its window reaches past that moment."
        )
        start = end

    message["start"] = pd.Timestamp(start).isoformat()
    message["end"] = pd.Timestamp(end).isoformat()
    return message


def _relevant_sensor_ids(automation: Automation, parameter_values: list) -> set[int]:
    """The asset's sensor ids, plus any (castable) sensor ids among the given parameter values."""
    sensor_ids = {sensor.id for sensor in automation.asset.sensors}
    for value in parameter_values:
        sensor_id = _stored_sensor_id(value)
        if sensor_id is not None:
            sensor_ids.add(sensor_id)
    return sensor_ids


def resolve_schedule_generator(
    asset_id: int,
    parameters: dict,
    automation_timezone: str | None = None,
    scheduled_at: datetime | None = None,
) -> DataSource:
    """The data source describing the scheduler a schedule automation runs, and the flex config it runs with.

    The scheduler class follows from the asset, and the config is the trigger message merged with what the asset tree stores,
    so both can change without the automation changing.
    That is why this is resolved afresh on every run, rather than only when the automation is created.
    The window is resolved on the same clock, and for the same run, as the schedule this describes,
    so that the two cannot drift apart if the window ever reaches the data source.
    """
    from flexmeasures.data.schemas.scheduling import AssetTriggerSchema
    from flexmeasures.data.services.scheduling import (
        find_scheduler_class,
        get_scheduler_instance,
    )

    message = prepare_schedule_trigger_message(
        dict(parameters or {}), asset_id, automation_timezone, scheduled_at
    )
    trigger_data = AssetTriggerSchema().load(message)
    asset = trigger_data["asset"]
    scheduler = get_scheduler_instance(
        scheduler_class=find_scheduler_class(asset),
        asset_or_sensor=asset,
        scheduler_params=dict(
            start=trigger_data["start_of_schedule"],
            end=trigger_data["start_of_schedule"] + trigger_data["duration"],
            # The flex config goes in as the message spells it, which is the form the data source records.
            flex_model=message.get("flex-model"),
            flex_context=message.get("flex-context"),
            return_multiple=True,
        ),
    )
    return scheduler.data_source


def get_automations_involving_sensor(sensor: Sensor) -> list[Automation]:
    """Find the automations that read from or write to the given sensor.

    Unlike `get_automations_feeding_sensor`, this considers every automation, because a regressor
    may live anywhere in the tree, not just on the sensor's asset or one of its ancestors.
    That makes this proportional to the number of automations, so keep it out of hot paths;
    it is meant for rare, interactive checks, such as warning before a sensor is deleted.
    """
    involved = []
    for automation in db.session.scalars(select(Automation)).unique():
        try:
            automation_sensors = get_automation_sensors(automation)
        except Exception as exc:  # noqa: B902
            # One broken automation (e.g. with an asset attribute naming a module that does not exist)
            # should not keep admins from checking all the others, as run-automations does, too.
            current_app.logger.warning(
                f"Could not tell which sensors automation {automation.id} involves: {exc.__class__.__name__}: {exc}"
            )
            continue
        if sensor.id in {
            involved_sensor.id
            for key in ("input_sensors", "output_sensors")
            for involved_sensor in automation_sensors[key]
        }:
            involved.append(automation)
    return involved


def _asset_subtree_sensor_ids(asset_id: int) -> set[int]:
    """Return all sensor IDs on an asset and its descendants."""
    tree = descendants_cte(root_asset_id=asset_id, max_depth=None)
    return set(
        db.session.scalars(
            select(Sensor.id).where(Sensor.generic_asset_id.in_(select(tree.c.id)))
        ).all()
    )


def _job_map_refs(
    automation: Automation, schedule_sensor_ids: set[int] | None = None
) -> set[tuple[int, str, str]]:
    """The job-map entries in which an automation's jobs may live.

    Forecasting and reporting jobs are indexed under their target/output sensor(s),
    which may belong to a different asset than the automation's own asset.
    """
    from flexmeasures.data.automations import get_automation_types

    handler = get_automation_types().get(automation.type)
    if handler is None:
        return set()
    # Determine the job map entries to scan.
    parameters = automation.parameters or {}
    if handler.generator_class is not None:
        # A plugin type's jobs are indexed under the automation's own asset, on the queue its handler names.
        return {(automation.asset_id, handler.queue, "asset")}
    elif automation.type == "scheduling":
        # Scheduling jobs are cached under the asset (multi-device wrap-up jobs)
        # and under individual device sensors (per-device jobs), which may belong
        # to child assets rather than the automation's own (site) asset.
        if schedule_sensor_ids is None:
            schedule_sensor_ids = _asset_subtree_sensor_ids(automation.asset_id)
        return {(automation.asset_id, "scheduling", "asset")} | {
            (sensor_id, "scheduling", "sensor") for sensor_id in schedule_sensor_ids
        }
    elif automation.type == "reporting":
        # Reporting jobs are cached under their output sensor(s),
        # which may belong to a different asset than the automation's own asset.
        sensor_ids = _relevant_sensor_ids(
            automation,
            [
                output.get("sensor")
                for output in parameters.get("output", []) or []
                if isinstance(output, dict)
            ],
        )
        return {(sensor_id, "reporting", "sensor") for sensor_id in sensor_ids}
    else:
        # Forecasting jobs are cached under the forecast target sensor(s),
        # which may belong to a different asset than the automation's own asset.
        sensor_ids = _relevant_sensor_ids(
            automation,
            [parameters.get("sensor"), parameters.get("sensor-to-save")],
        )
        return {(sensor_id, "forecasting", "sensor") for sensor_id in sensor_ids}


def _count_automation_jobs(
    index_refs: set[tuple[int, str, str]], automation_ids: set[int]
) -> dict[int, dict[str, int]]:
    """Count jobs per automation and status in one pass over the index entries."""
    counts: dict[int, dict[str, int]] = {
        automation_id: {} for automation_id in automation_ids
    }
    seen_job_ids: set[str] = set()
    for jobs in current_app.job_map.get_many(index_refs).values():
        for job in jobs:
            if job.id in seen_job_ids:
                continue
            seen_job_ids.add(job.id)
            automation_id = job.meta.get("trigger", {}).get("automation_id")
            if automation_id in counts:
                # The job was just fetched with its status, so asking Redis again would cost a round trip per job.
                status = str(job.get_status(refresh=False).value)
                counts[automation_id][status] = counts[automation_id].get(status, 0) + 1
    return counts


def get_automation_job_stats(automation: Automation) -> dict[str, int]:
    """Count the recent jobs created by this automation, per job status."""
    return _count_automation_jobs(_job_map_refs(automation), {automation.id})[
        automation.id
    ]


def get_asset_automations_job_stats(asset) -> dict[int, dict[str, int]]:
    """Count recent jobs for all of an asset's automations in one index pass."""
    automations = asset.automations
    if not automations:
        return {}
    schedule_sensor_ids = (
        _asset_subtree_sensor_ids(asset.id)
        if any(automation.type == "scheduling" for automation in automations)
        else None
    )
    index_refs: set[tuple[int, str, str]] = set()
    for automation in automations:
        index_refs |= _job_map_refs(automation, schedule_sensor_ids)
    return _count_automation_jobs(
        index_refs, {automation.id for automation in automations}
    )


def refuse_fields_a_schedule_automation_cannot_use(
    config: dict | None, generator_class: str | None
) -> None:
    """Refuse a schedule automation's config or data generator, which it has no use for.

    A schedule automation's scheduler, and the flex config it runs under, follow from the asset and its flex context.
    Accepting either field here would record a choice that nothing goes on to read,
    leaving the caller to believe it applied.

    :raises marshmallow.ValidationError: keyed by the field(s) given, if either was.
    """
    unsupported = {}
    if config:
        unsupported["config"] = [
            "A schedule automation configures no data generator of its own:"
            " its scheduler and flex config follow from the asset and its flex context."
        ]
    if generator_class:
        unsupported["data-generator"] = [
            "A schedule automation does not choose a data generator:"
            " its scheduler follows from the asset."
        ]
    if unsupported:
        raise ValidationError(unsupported)


@contextmanager
def errors_reported_for(section: str):
    """Name the part of the request a validation error came from, so the caller can say which one to fix.

    Both `config` and `parameters` are validated against schemas of the data generator's choosing,
    and either can raise. Without this, one is indistinguishable from the other by the time it surfaces.
    """
    try:
        yield
    except ValidationError as error:
        raise ValidationError({section: error.messages}) from error


def _refuse_target_qualifiers(sensor: Any) -> None:
    """Refuse a forecast automation whose parameters qualify the sensor to forecast.

    Source filters and cleaning bounds on that sensor belong in the forecaster's config, as an entry naming ``"auto"``.
    An automation runs from the data source its config is recorded on, and a run refuses qualifiers that source does not record,
    so an automation created with them would be accepted now and then fail on every run.

    :raises ValidationError: naming the qualifiers and where they belong.
    """
    from flexmeasures.data.models.forecasting.inputs import target_qualifiers
    from flexmeasures.data.schemas.forecasting.references import AUTO_SENSOR

    qualifiers = target_qualifiers(sensor) if sensor is not None else {}
    if not qualifiers:
        return
    raise ValidationError(
        {
            "sensor": [
                f"The sensor to forecast is qualified with {', '.join(sorted(qualifiers))}, which belong in the forecaster's config,"
                f' as an entry naming "{AUTO_SENSOR}" among the past-regressors, such as {{"sensor": "{AUTO_SENSOR}", "lower": "0 kW"}}.'
                " Name the sensor to forecast by its ID."
            ]
        }
    )


def _stored_sensor_id(sensor_reference: Any) -> int | None:
    """Return the sensor ID from a stored automation parameter naming a sensor.

    A parameter may name a sensor by ID, or as a source-filtered sensor reference,
    whose source filters say which beliefs to read and not which sensor is meant.
    """
    if isinstance(sensor_reference, Sensor):
        return sensor_reference.id
    if isinstance(sensor_reference, dict):
        sensor_reference = sensor_reference.get("sensor")
    try:
        return int(sensor_reference)
    except (TypeError, ValueError):
        return None


def _prepare_forecast_automation(
    asset, parameters: dict, generator_class: str | None, config: dict | None, source
) -> tuple[Forecaster, dict, list[str]]:
    """Validate forecast automation parameters and set up the forecaster, without creating a data source."""
    from flexmeasures.data.models.time_series import Sensor
    from flexmeasures.data.schemas.forecasting.pipeline import (
        ForecasterParametersSchema,
        validate_model_params_from_api,
    )
    from flexmeasures.data.services.data_sources import get_data_generator

    warnings = []
    with errors_reported_for("parameters"):
        # Server paths to write models and outputs to are for the CLI only:
        # an automation runs unattended on the servers, for whoever defined it.
        # Excluded fields are refused as unknown, before the schema creates any directory.
        deserialized_parameters = ForecasterParametersSchema(
            exclude=["model_save_dir", "output_path"]
        ).load(parameters)
    sensor = deserialized_parameters.get("sensor")
    with errors_reported_for("parameters"):
        _refuse_target_qualifiers(sensor)
    if isinstance(sensor, SensorReference):
        sensor = sensor.sensor
    if isinstance(sensor, Sensor) and sensor.generic_asset_id != asset.id:
        warnings.append(
            f"The sensor to forecast ({sensor.id}) does not belong to asset {asset.id}."
        )
    model = generator_class or "TrainPredictPipeline"
    with errors_reported_for("config"):
        # Model params are passed on to the model library as keyword arguments,
        # so only bounded tuning knobs are accepted for an automation.
        validate_model_params_from_api((config or {}).get("model-params"))
        forecaster = get_data_generator(
            source=source,
            model=model,
            config=config or {},
            save_config=True,
            data_generator_type=Forecaster,
        )
    if forecaster is None:
        # With a source, the class and its config come from the source, so the source is what failed.
        if source is not None:
            raise ValueError(_source_refusal(source, "forecaster"))
        raise ValueError(f"Could not set up forecaster '{model}'.")
    return forecaster, deserialized_parameters, warnings


# The automation type that runs each kind of data generator a source can store, to point a user at the type that would accept their source.
AUTOMATION_TYPE_PER_GENERATOR_KIND = {
    "forecaster": "forecasting",
    "reporter": "reporting",
}


def _source_refusal(source, wanted: str) -> str:
    """Say why a source cannot be used for an automation that needs a data generator of the wanted kind, and what to change.

    A source's type says what its data counts as, which need not be the kind of data generator it stores:
    a sum of forecasts is saved under a forecaster-type source by a reporter (see `AggregatorReporter.source_type`).
    So the refusal names what the source stores, and the automation type that would accept it.

    :param wanted:  "forecaster" or "reporter".
    """
    try:
        data_generator = source.data_generator
    except NotImplementedError:
        data_generator = None
    if isinstance(data_generator, Reporter):
        stored = "reporter"
    elif isinstance(data_generator, Forecaster):
        stored = "forecaster"
    else:
        return f"Data source {source.id} does not store a {wanted}."
    if stored == wanted:
        # Refused for another reason, such as its stored config failing to load.
        return f"Data source {source.id} stores a {wanted} that could not be set up."
    what_it_is = f"a {stored} ({source.model})"
    if source.type == wanted:
        # Its type is what the user sees, so say why the source is of that type all the same.
        data = {"forecaster": "forecasts", "reporter": "reports"}[wanted]
        what_it_is += f" computing {data} from other {data}, such as their sum"
    return (
        f"Source {source.id} is not a {wanted}, but {what_it_is}."
        f' To use this source, set the automation type to "{AUTOMATION_TYPE_PER_GENERATOR_KIND[stored]}".'
    )


def _prepare_report_automation(
    parameters: dict,
    cronstr: str,
    automation_timezone: str,
    generator_class: str | None,
    config: dict | None,
    source,
) -> tuple[Reporter, dict, list[str]]:
    """Validate report automation parameters without creating a data source."""
    from flexmeasures.data.services.data_sources import get_data_generator

    warnings: list[str] = []
    if generator_class is None and source is None:
        raise ValidationError(
            {
                "data-generator": [
                    "A reporter is required for report automations (e.g. PandasReporter)."
                ]
            }
        )
    with errors_reported_for("config"):
        reporter = get_data_generator(
            source=source,
            model=generator_class,
            config=config or {},
            save_config=True,
            data_generator_type=Reporter,
        )
    if reporter is None:
        # With a source, the class and its config come from the source, so the source is what failed.
        if source is not None:
            raise ValueError(_source_refusal(source, "reporter"))
        raise ValueError(f"Could not set up reporter '{generator_class}'.")
    # Validate with the chosen reporter's own parameters schema,
    # which may extend the base ReporterParametersSchema.
    with errors_reported_for("parameters"):
        deserialized_parameters = reporter._parameters_schema.load(
            prepare_report_parameters(parameters, cronstr, automation_timezone)
        )
    return reporter, deserialized_parameters, warnings


def _via(origin: str) -> str:
    """Name an origin in an audit message: the UI makes its changes through the API, so "API" cannot tell them apart."""
    return "the API or UI" if origin == "API" else origin


def create_automation(
    asset,
    name: str,
    cronstr: str,
    timezone: str | None = None,
    automation_type: str = "forecasting",
    active: bool = True,
    critical: bool = False,
    parameters: dict | None = None,
    generator_class: str | None = None,
    config: dict | None = None,
    source: DataSource | None = None,
    origin: str = "API",
    check_permissions: bool = False,
    dependencies: list[dict[str, Any]] | None = None,
    monitored: bool = True,
    max_dispatch_attempts: int | None = None,
    dispatch_retry_delay: timedelta | None = None,
    max_job_retries: int = 0,
    job_retry_delay: timedelta | None = None,
) -> tuple[Automation, list[str]]:
    """Create an automation through its registered handler, without committing.

    :param dependencies:    the automations whose runs this automation's runs wait for (see `set_automation_dependencies`).
    The retry settings are described on `Automation`; None keeps a setting's default.
    """
    from flexmeasures.data.automations import (
        get_automation_handler,
        validate_automation_type,
    )

    validate_automation_type(automation_type)
    retry_settings = dict(
        max_dispatch_attempts=max_dispatch_attempts,
        dispatch_retry_delay=dispatch_retry_delay,
        max_job_retries=max_job_retries,
        job_retry_delay=job_retry_delay,
    )
    validate_retry_settings(automation_type, retry_settings)
    if dependencies:
        # Check these first, so that nothing is set up for an automation that is refused.
        validate_automation_dependencies(
            None, dependencies, check_permissions=check_permissions
        )
    automation, warnings = get_automation_handler(automation_type).create(
        asset=asset,
        name=name,
        cronstr=cronstr,
        timezone=timezone,
        automation_type=automation_type,
        active=active,
        critical=critical,
        source=source,
        generator_class=generator_class,
        config=config,
        parameters=parameters,
        origin=origin,
        check_permissions=check_permissions,
    )
    # Set here rather than by the handler, so that no handler, a plugin's included, needs to know about monitoring, or retries.
    automation.monitored = monitored
    _set_retry_settings(automation, retry_settings)
    if check_permissions:
        automation.execution_user_id = _current_user_id()
    if dependencies:
        set_automation_dependencies(automation, dependencies, origin=origin)
    refresh_automation_status(automation)
    return automation, warnings


@dataclass
class PreparedAutomation:
    """What an automation is set up with once its definition has been validated, short of the automation itself.

    Creating an automation and editing one both validate a definition the same way,
    so they share this, and differ only in what they do with it.
    """

    generator: DataSource
    parameters: dict
    timezone: str
    warnings: list[str]
    # The generator set up from the data source, where the automation type has one to set up before it runs.
    data_generator: Any = None
    # The sensors the automation reads from and records on, as its definition names them.
    input_sensors: list[Sensor] = dataclass_field(default_factory=list)
    output_sensors: list[Sensor] = dataclass_field(default_factory=list)


# What an automation does with the sensors in each role, and the permission that takes, as an edit's refusal names it.
SENSOR_ROLES = (
    ("input_sensors", "read", "read data from", "reads data from"),
    ("output_sensors", "create-children", "record data on", "records data on"),
)


class RunUserLacksAccess(Forbidden):
    """An edit refused because the user whom the automation runs as could not run the edited definition.

    The refusal itself is kept apart from how to take over the runs, which the API and the edit form each say in their own way.
    The reason names the kind of refusal for machines, as `RunsRefused` does.
    """

    def __init__(
        self, refusal: str, editor: str, reason: str = "run-user-lacks-access"
    ):
        super().__init__()
        self.refusal = refusal
        self.reason = reason
        self.api_message = (
            f"{refusal} Send run-as-me to have it run as you, {editor}, instead."
        )


class UnnameableRunUser(ValueError):
    """A user named to run an automation who does not exist, is inactive, or is not one the user making the change may see.

    The three are refused alike, so that the refusal tells nothing about users of other organisations;
    an interface reports it against the field naming the user (`run-as` in the API).
    """


class AssignedRunUserLacksAccess(Forbidden):
    """An edit refused because the user it names for the automation to run as could not run it, as every run would then be refused.

    The refusal says why (see `run_user_problem`), and leaves it to the interface to say that nothing was changed.
    """

    def __init__(self, refusal: str):
        super().__init__(refusal)
        self.refusal = refusal


def describe_run_user(user_id: int | None) -> str:
    """Name the user whom an automation runs as, the way refusals and the audit log name them."""
    from flexmeasures.data.models.user import User

    if user_id is None:
        return "no user"
    user = db.session.get(User, user_id)
    if user is None:
        return f"user {user_id}"
    return f"{user.username} (user {user_id})"


def _edit_refusal(
    sensor: Sensor, role: str, kept_sensor_ids: dict[str, set[int]], who: str | None
) -> str:
    """Say why an edit is refused on a sensor, telling a sensor the edit adds apart from one the automation involves already.

    :param who: the user refused, as `describe_run_user` names them, or None for the user making the edit.
    """
    _, _, action, present_action = next(r for r in SENSOR_ROLES if r[0] == role)
    if sensor.id in kept_sensor_ids.get(role, set()):
        involvement = (
            f"it {present_action} sensor {sensor.id} (already in its definition)"
        )
    else:
        involvement = f"it would then {action} sensor {sensor.id}"
    if who is None:
        return f"You cannot change this automation, because {involvement}, which you cannot {action} yourself."
    return f"You cannot change this automation, because {involvement}, which {who}, whom it runs as, cannot {action}."


def check_edited_sensor_access(
    input_sensors: list[Sensor],
    output_sensors: list[Sensor],
    kept_sensor_ids: dict[str, set[int]],
):
    """Require the user making an edit to have access to the sensors of the edited definition, as `check_sensor_access` does on creation.

    An edit is checked as a whole, so a sensor the automation involves already is checked, too;
    the refusal then says so, rather than that the edit adds it.

    :param kept_sensor_ids: the ids of the sensors the automation involves before the edit, per role.
    """
    for role, sensors in (
        ("input_sensors", input_sensors),
        ("output_sensors", output_sensors),
    ):
        permission = next(r[1] for r in SENSOR_ROLES if r[0] == role)
        for sensor in sensors:
            try:
                check_access(sensor, permission)
            except Forbidden as exc:
                exc.api_message = _edit_refusal(sensor, role, kept_sensor_ids, None)
                raise


def _prepare_builtin_automation(
    asset,
    cronstr: str,
    timezone: str | None = None,
    automation_type: str = "forecasting",
    parameters: dict | None = None,
    generator_class: str | None = None,
    config: dict | None = None,
    source=None,
    check_permissions: bool = False,
    source_is_kept: bool = False,
    kept_sensor_ids: dict[str, set[int]] | None = None,
) -> PreparedAutomation:
    """Validate an automation's definition by type, and look up or create the data source storing its generator config.

    For forecasts and reports, the data generator config is stored on a data source.

    :param check_permissions: whether to require that the current user may read the sensors that the automation reads from,
                              record data on the sensors it writes to, and read the data source they name, if they name one.
                              Set this for automations defined by a user (through the API or the UI);
                              the CLI runs without a user, and is trusted.
    :param source_is_kept: whether the source is the one the automation already runs on,
                           which an edit leaving the data generator alone hands over without the user having chosen it.
    :param kept_sensor_ids: for an edit of an existing automation, the ids of the sensors it involves before the edit, per role,
                            so that a refusal can say whether the edit adds the sensor.
    :raises marshmallow.ValidationError: if the parameters are invalid.
    :raises ValueError: if the data generator cannot be set up.
    :raises werkzeug.exceptions.Forbidden: if a sensor, or the named data source, is not accessible to the user.
    """
    from werkzeug.exceptions import Forbidden

    from flexmeasures.data.services.data_sources import user_may_use_source

    # A named source hands over whatever configuration it stores, and the automation's results are recorded under it,
    # so naming one takes more than being allowed to read what it computed: it has to be a source the user may work with.
    if (
        check_permissions
        and source is not None
        and not source_is_kept
        and not user_may_use_source(source)
    ):
        exception = Forbidden()
        exception.api_message = f"You cannot define an automation on data source {source.id}, which is not yours to work with."
        raise exception

    parameters = parameters or {}
    timezone = timezone or get_default_automation_timezone(asset)
    warnings: list[str] = []
    data_generator = None
    input_sensors: list[Sensor] = []
    output_sensors: list[Sensor] = []
    if automation_type in Automation.SUPPORTED_TYPES:
        # An automation runs again and again, so a moment fixed in its parameters would be shared by every run.
        refuse_fixed_moments(parameters, automation_type)
        with errors_reported_for("parameters"):
            validate_automation_window(parameters, automation_type)
    if automation_type == "forecasting":
        with errors_reported_for("parameters"):
            forecast_window = resolve_automation_window(
                parameters, automation_type, timezone
            )
        forecaster, deserialized_parameters, forecast_warnings = (
            _prepare_forecast_automation(
                asset,
                forecast_window,
                generator_class,
                config,
                source,
            )
        )
        warnings.extend(forecast_warnings)
        data_generator = forecaster

        # A forecast reads the history of the sensor to forecast, plus its regressors,
        # and records the forecast on the sensor to save to (the same sensor by default).
        # The forecaster works this out from the same config and parameters it will run with.
        forecast_sensors = resolve_data_generator_sensors(
            forecaster, deserialized_parameters
        )
        input_sensors = forecast_sensors["input_sensors"]
        output_sensors = forecast_sensors["output_sensors"]
    elif automation_type == "scheduling":
        from flexmeasures.utils import flexmeasures_inflection
        from flexmeasures.data.schemas.scheduling import (
            find_momentary_flex_config_fields,
        )

        refuse_fields_a_schedule_automation_cannot_use(config, generator_class)

        # The flex config has to describe the site and its devices, rather than one moment:
        # the automation computes a fresh schedule on every run,
        # so a value tied to a fixed moment would be stale on the next one.
        with errors_reported_for("parameters"):
            trigger_message = prepare_schedule_trigger_message(
                dict(parameters), asset.id, timezone
            )
        momentary_fields = find_momentary_flex_config_fields(trigger_message)
        if momentary_fields:
            raise RecurringAutomationFixesAMoment(
                f"{flexmeasures_inflection.join_words_into_a_list(momentary_fields)} fixes a moment in time,"
                " so it cannot configure a recurring schedule automation, which computes a fresh schedule on every run."
                " Refer to a sensor instead of a fixed value, or leave the field out."
            )

        # A schedule is recorded on the sensors that the scheduler returns its results for,
        # and reads whatever other sensors the flex-model and flex-context refer to,
        # such as price sensors and the sensors of inflexible devices.
        with errors_reported_for("parameters"):
            schedule_sensors = resolve_schedule_automation_sensors(
                parameters, asset.id, timezone
            )
        input_sensors = schedule_sensors["input_sensors"]
        output_sensors = schedule_sensors["output_sensors"]
    elif automation_type == "reporting":
        # A report started from a template names what is still missing, rather than failing on the placeholder later.
        refuse_unfilled_placeholders(config, parameters)
        reporter, deserialized_parameters, report_warnings = _prepare_report_automation(
            parameters, cronstr, timezone, generator_class, config, source
        )
        warnings.extend(report_warnings)
        data_generator = reporter
        report_sensors = resolve_data_generator_sensors(
            reporter, deserialized_parameters
        )
        input_sensors = report_sensors["input_sensors"]
        output_sensors = report_sensors["output_sensors"]
    else:
        raise ValidationError(
            {
                "type": [
                    f"Automation type '{automation_type}' is not supported (supported types: {Automation.SUPPORTED_TYPES})."
                ]
            }
        )

    if check_permissions:
        if kept_sensor_ids is not None:
            check_edited_sensor_access(input_sensors, output_sensors, kept_sensor_ids)
        else:
            check_sensor_access(input_sensors, output_sensors)
        check_annotation_source_access(annotation_sources(data_generator))

    # Only once the sensors are known to be the user's to involve do we say anything about them,
    # so that this does not reveal where a sensor sits to someone who may not read it.
    if automation_type in ("forecasting", "reporting"):
        for output_sensor in output_sensors:
            validate_automation_output_scope(asset.id, output_sensor, automation_type)

    if data_generator is not None:
        # The automation hangs off an asset, so what it computes is that asset's organisation's own data,
        # which its data source says by belonging to that organisation.
        data_generator.set_source_account(asset.owner)
        # Look up or create the data source storing the generator config only now that the automation is going ahead,
        # so that a refused request leaves nothing behind, whatever the caller does with the session afterwards.
        generator = data_generator.data_source
    else:
        # The scheduler and its configuration make up the automation's data generator,
        # the same way a forecaster and its configuration do for a forecast automation.
        # It is resolved here, rather than above, for the same reason as the forecaster's.
        generator = resolve_schedule_generator(asset.id, parameters, timezone)
    db.session.flush()
    return PreparedAutomation(
        generator=generator,
        parameters=parameters,
        timezone=timezone,
        warnings=warnings,
        data_generator=data_generator,
        input_sensors=input_sensors,
        output_sensors=output_sensors,
    )


def _create_builtin_automation(
    asset,
    name: str,
    cronstr: str,
    timezone: str | None = None,
    automation_type: str = "forecasting",
    active: bool = True,
    critical: bool = False,
    parameters: dict | None = None,
    generator_class: str | None = None,
    config: dict | None = None,
    source=None,
    origin: str = "API",
    check_permissions: bool = False,
) -> tuple[Automation, list[str]]:
    """Create an automation (not committed yet), validating its definition by type (see `_prepare_builtin_automation`).

    An audit log record is added to the asset.

    :returns: the automation and a list of warnings.
    """
    from flexmeasures.data.models.audit_log import AssetAuditLog

    prepared = _prepare_builtin_automation(
        asset,
        cronstr=cronstr,
        timezone=timezone,
        automation_type=automation_type,
        parameters=parameters,
        generator_class=generator_class,
        config=config,
        source=source,
        check_permissions=check_permissions,
    )
    automation = Automation(
        asset_id=asset.id,
        type=automation_type,
        name=name,
        cronstr=cronstr,
        active=active,
        critical=critical,
        generator_id=prepared.generator.id,
        parameters=prepared.parameters,
        timezone=prepared.timezone,
    )
    db.session.add(automation)
    db.session.flush()
    AssetAuditLog.add_record(
        asset, f"Created automation '{name}' ({automation.id}) via {_via(origin)}."
    )
    if automation_type == "reporting":
        from flexmeasures.data.services.group_membership_audit import (
            note_report_selection,
        )

        note_report_selection(automation, prepared.data_generator)
    return automation, prepared.warnings


def _current_user_id() -> int:
    """The id of the user making a request, refusing an anonymous one."""
    from flask_security import current_user

    if current_user.is_anonymous:
        from werkzeug.exceptions import Unauthorized

        raise Unauthorized()
    return current_user.id


def _prepare_automation_edit(
    automation: Automation,
    cronstr: str,
    timezone: str,
    parameters: dict | None,
    generator_class: str | None,
    config: dict | None,
    source: DataSource | None,
    check_permissions: bool,
) -> PreparedAutomation:
    """Validate an edit of an automation's parameters, data generator, config or data source, filling in what the edit leaves out.

    :raises marshmallow.ValidationError: if the edited definition is invalid.
    """
    from flexmeasures.data.automations import get_automation_handler

    if source is not None and (generator_class or config):
        raise ValidationError(
            {
                "source": [
                    "A data source already stores the data generator and the configuration it runs under,"
                    " so it cannot be combined with data-generator or config."
                ]
            }
        )
    if automation.type == "scheduling":
        if source is not None:
            raise ValidationError(
                {
                    "source": [
                        "A schedule automation cannot name a source:"
                        " its data source follows from the asset and the flex config, and is resolved afresh on every run."
                    ]
                }
            )
        # The data generator follows from the asset, and a config or data generator is refused as on creation.
        source_is_kept = False
    elif source is not None:
        source_is_kept = source.id == automation.generator_id
    elif generator_class is not None or config is not None:
        # Whichever of the two is left out stays as it was.
        if generator_class is None and automation.type in Automation.SUPPORTED_TYPES:
            generator_class = automation.generator.model
        if config is None:
            config = automation.generator.attributes.get("data_generator", {}).get(
                "config", {}
            )
        source_is_kept = False
    else:
        source = automation.generator
        source_is_kept = True
    return get_automation_handler(automation.type).prepare(
        automation.asset,
        cronstr=cronstr,
        timezone=timezone,
        parameters=(
            parameters if parameters is not None else dict(automation.parameters or {})
        ),
        generator_class=generator_class,
        config=config,
        source=source,
        check_permissions=check_permissions,
        source_is_kept=source_is_kept,
        kept_sensor_ids=current_sensor_ids(automation),
    )


def current_sensor_ids(automation: Automation) -> dict[str, set[int]]:
    """The ids of the sensors an automation involves now, per role, or none if they cannot be worked out."""
    try:
        sensors = resolve_automation_sensors(automation)
    except AutomationSensorsUnknown:
        return {"input_sensors": set(), "output_sensors": set()}
    return {role: {sensor.id for sensor in sensors[role]} for role in sensors}


def _check_run_user_access(automation: Automation, prepared: PreparedAutomation):
    """Require the user whom an automation runs as to have access to the sensors of its edited definition, and the annotations it reads, too.

    The editor's access was checked while preparing the edit.
    Checking the run user as well keeps an edit from pointing the automation at sensors which only the editor may use,
    while its runs go on being checked against someone else.

    :raises RunUserLacksAccess: if the run user is missing or inactive, or lacks access to a sensor or to annotations the data generator reads.
    """
    from flask_security import current_user

    from flexmeasures.data.automations import user_has_permission
    from flexmeasures.data.models.user import User

    # An automation without a run user was set up through the CLI, which is trusted, so its runs check nobody.
    if automation.execution_user_id in (None, current_user.id):
        return
    run_user = db.session.get(User, automation.execution_user_id)
    editor = describe_run_user(current_user.id)
    if run_user is None or not run_user.active:
        raise RunUserLacksAccess(
            f"You cannot change this automation while it runs as {describe_run_user(automation.execution_user_id)},"
            " who is missing or inactive.",
            editor,
            reason="run-user-inactive",
        )
    kept_sensor_ids = current_sensor_ids(automation)
    for role, permission, _, _ in SENSOR_ROLES:
        for sensor in getattr(prepared, role):
            if not user_has_permission(run_user, sensor, permission):
                raise RunUserLacksAccess(
                    _edit_refusal(
                        sensor,
                        role,
                        kept_sensor_ids,
                        describe_run_user(run_user.id),
                    ),
                    editor,
                )
    # Runs also read the annotations that a forecaster's config names (see `check_run_access`).
    kept_sources = {
        (type(source).__name__, source.id)
        for source in annotation_sources(
            automation.generator.data_generator if automation.generator else None
        )
    }
    for source in annotation_sources(prepared.data_generator):
        if not user_has_permission(run_user, source, "read"):
            kind = {"Account": "account", "GenericAsset": "asset"}.get(
                type(source).__name__, "sensor"
            )
            involvement = (
                f"it reads the annotations of {kind} {source.id} (already in its configuration)"
                if (type(source).__name__, source.id) in kept_sources
                else f"it would then read the annotations of {kind} {source.id}"
            )
            raise RunUserLacksAccess(
                f"You cannot change this automation, because {involvement},"
                f" which {describe_run_user(run_user.id)}, whom it runs as, cannot read.",
                editor,
            )


def _apply_automation_edit(
    automation: Automation, prepared: PreparedAutomation
) -> list[str]:
    """Give an automation the parameters and data source of a validated edit (see `_prepare_automation_edit`).

    :returns: a list of (human-readable) changes; empty if nothing changed.
    """
    changes = []
    if prepared.parameters != dict(automation.parameters or {}):
        changes.append(f"parameters: {json.dumps(prepared.parameters)}")
        automation.parameters = prepared.parameters
    if prepared.generator.id != automation.generator_id:
        changes.append(
            f"data source: {automation.generator_id} → {prepared.generator.id}"
        )
        automation.generator_id = prepared.generator.id
        automation.generator = prepared.generator
        if automation.type == "reporting":
            from flexmeasures.data.services.group_membership_audit import (
                note_report_selection,
            )

            note_report_selection(automation, prepared.data_generator)
    return changes


def _take_over_runs(automation: Automation) -> list[str]:
    """Make the user making a change the one whom the automation runs as.

    :returns: a list of (human-readable) changes; empty if that user already was.
    """
    return _set_run_user(automation, _current_user_id())


def _change_run_user(
    automation: Automation, run_as_editor: bool, run_as_user_id: int | None
) -> list[str]:
    """Make the user making a change, or the named user, the one whom the automation runs as, if either was asked for.

    A named user is checked on the edited automation, so against what it computes from now on.

    :returns: a list of (human-readable) changes; empty if nothing changed.
    :raises AssignedRunUserLacksAccess: if the named user could not run the automation.
    """
    if run_as_editor:
        return _take_over_runs(automation)
    if run_as_user_id is None:
        return []
    changes = _set_run_user(automation, run_as_user_id)
    problem = run_user_problem(automation, named=True)
    if problem is not None:
        raise AssignedRunUserLacksAccess(problem)
    return changes


def _set_run_user(automation: Automation, user_id: int) -> list[str]:
    """Make the given user the one whom the automation runs as.

    :returns: a list of (human-readable) changes; empty if that user already was.
    """
    if user_id == automation.execution_user_id:
        return []
    previous = describe_run_user(automation.execution_user_id)
    automation.execution_user_id = user_id
    return [f"runs as: {previous} → {describe_run_user(user_id)}"]


def _validate_automation_edit(
    automation: Automation,
    cronstr: str,
    timezone: str,
    parameters: dict | None,
    generator_class: str | None,
    config: dict | None,
    source: DataSource | None,
    check_permissions: bool,
    run_as_editor: bool,
    run_as_user_id: int | None,
) -> PreparedAutomation | None:
    """Validate what an edit changes about what an automation computes, or whom it runs as (see `update_automation`).

    :returns: the edited definition, or None if the edit changes neither.
    """
    from flexmeasures.data.models.user import User

    if run_as_editor and not check_permissions:
        raise ValueError(
            "Only a user making the change can have the automation run as them."
        )
    if run_as_user_id is not None:
        if run_as_editor:
            raise ValueError(
                "Name either the user to run the automation as, or have it run as you, not both."
            )
        run_as_user = db.session.get(User, run_as_user_id)
        # A user whom the editor may not see is refused alike, so that the refusal tells nothing about them.
        if (
            run_as_user is None
            or not run_as_user.active
            or (check_permissions and not _current_user_may_see_user(run_as_user))
        ):
            # The CLI sees every user, so for it the refusal can be precise.
            why = (
                "does not exist, is inactive or is not one you may name"
                if check_permissions
                else "is missing or inactive"
            )
            raise UnnameableRunUser(
                f"User {run_as_user_id} {why}, so the automation cannot run as them."
            )
    # Taking over the runs alone validates the current definition, as the sensors it names are then checked against someone else.
    if not run_as_editor and all(
        value is None for value in (parameters, generator_class, config, source)
    ):
        return None
    prepared = _prepare_automation_edit(
        automation,
        cronstr=cronstr,
        timezone=timezone,
        parameters=parameters,
        generator_class=generator_class,
        config=config,
        source=source,
        check_permissions=check_permissions,
    )
    # A newly named run user is checked once the edit is applied (see `update_automation`), so the current one need not pass.
    if check_permissions and not run_as_editor and run_as_user_id is None:
        _check_run_user_access(automation, prepared)
    return prepared


def _current_user_may_see_user(user) -> bool:
    """Tell whether the user making a change may see the given user, as the users listing would show them."""
    from flask_security import current_user

    from flexmeasures.data.automations import user_has_permission

    return user_has_permission(current_user, user, "read")


def user_administers_automations(user, asset) -> bool:
    """Tell whether the user may make the decisions about the asset's automations that are up to admins.

    These are switching their monitoring on or off, which silences the digest for whoever receives it,
    and choosing someone else for an automation to run as, whose access its runs then use without them choosing to take it over.
    They are up to the host's admins, the account-admins of the organisation owning the asset,
    and the consultants of its consultancy or of any consultancy above it in the chain,
    who may already create and update things in that organisation, users included.
    Members may not, although they may manage the automations otherwise.
    """
    from flexmeasures.auth.policy import (
        ACCOUNT_ADMIN_ROLE,
        CONSULTANT_ROLE,
        user_has_admin_access,
        user_is_consultancy_ancestor_of,
    )

    if user_has_admin_access(user, "update"):
        return True
    if asset.account_id is None:
        return False
    if user.account_id == asset.account_id and user.has_role(ACCOUNT_ADMIN_ROLE):
        return True
    return user.has_role(CONSULTANT_ROLE) and user_is_consultancy_ancestor_of(
        user, asset.owner
    )


# Leaves an optional setting as it is, where None has a meaning of its own (see `update_automation`).
UNCHANGED = object()

RETRY_SETTING_LABELS = {
    "max_dispatch_attempts": "max dispatch attempts",
    "dispatch_retry_delay": "dispatch retry delay",
    "max_job_retries": "max job retries",
    "job_retry_delay": "job retry delay",
}


def describe_retry_settings(automation: Automation) -> tuple[str, str]:
    """Describe how a run of this automation is retried, when its dispatch fails, and when one of its jobs fails."""
    if automation.type not in AUTOMATION_RUN_RETRIED_TYPES:
        return ("not retried",) * 2
    attempts = pluralize(
        "attempt", max_dispatch_attempts(automation), include_count=True
    )
    if automation.dispatch_retry_delay is None:
        dispatch = f"up to {attempts}, waiting longer after each"
    else:
        dispatch = f"up to {attempts}, {humanize.naturaldelta(automation.dispatch_retry_delay)} apart"
    if automation.max_job_retries <= 0:
        return dispatch, "not retried"
    retries = pluralize("retry", automation.max_job_retries, include_count=True)
    return (
        dispatch,
        f"up to {retries} per job, {humanize.naturaldelta(job_retry_delay(automation))} apart, until the next run is due",
    )


def validate_retry_settings(automation_type: str, settings: dict[str, Any]) -> None:
    """Refuse retry settings for an automation type whose runs are not retried, as they would be silently ignored.

    :raises marshmallow.ValidationError: naming each setting that is refused.
    """
    if automation_type in AUTOMATION_RUN_RETRIED_TYPES:
        return
    refused = {
        name.replace("_", "-"): [
            f"Only forecast and schedule automations are retried, so a {automation_type} automation cannot set this."
        ]
        for name, value in settings.items()
        if value not in (None, 0)
    }
    if refused:
        raise ValidationError(refused)


def _describe_retry_setting(value: Any) -> str:
    if value is None:
        return "default"
    if isinstance(value, timedelta):
        return isodate.duration_isoformat(value)
    return str(value)


def _set_retry_settings(automation: Automation, settings: dict[str, Any]) -> list[str]:
    """Set how an automation retries, and describe what changed (not committed yet).

    :param settings: the settings to set, by their name on `Automation`; a setting left out stays as it is, and None restores its default.
    """
    changes = []
    for name, value in settings.items():
        if name == "max_job_retries" and value is None:
            value = 0
        current = getattr(automation, name)
        if value == current:
            continue
        if automation.id is not None:
            changes.append(
                f"{RETRY_SETTING_LABELS[name]}: {_describe_retry_setting(current)} → {_describe_retry_setting(value)}"
            )
        setattr(automation, name, value)
    return changes


def update_automation(
    automation: Automation,
    name: str | None = None,
    cronstr: str | None = None,
    timezone: str | None = None,
    active: bool | None = None,
    parameters: dict | None = None,
    generator_class: str | None = None,
    config: dict | None = None,
    source: DataSource | None = None,
    critical: bool | None = None,
    monitored: bool | None = None,
    origin: str = "API",
    dependencies: list[dict[str, Any]] | None = None,
    check_permissions: bool = False,
    run_as_editor: bool = False,
    run_as_user_id: int | None = None,
    max_dispatch_attempts: int | None | object = UNCHANGED,
    dispatch_retry_delay: timedelta | None | object = UNCHANGED,
    max_job_retries: int | None | object = UNCHANGED,
    job_retry_delay: timedelta | None | object = UNCHANGED,
) -> list[str]:
    """Update an automation (not committed yet).

    Anything that changes which runs are due, namely the recurrence, the timezone and reactivation,
    also resets the cursor to just before the minute of the change, so that runs from before it are not caught up on,
    while a run due in that very minute still is.
    Criticality changes nothing about which runs are due, so it leaves the cursor as it is.

    New parameters, a new data generator or config, or another data source are validated as on creation (see `AutomationHandler.prepare`).
    A new config moves the automation onto the data source storing it, leaving the old source as it is,
    because other automations may share it, and what was computed under it was computed with its config.
    Leaving out the data generator or the config keeps the current one.
    Any of these changes starts a new revision, keeping runs computed before and after the change apart,
    but leaves the cursor alone, as which runs are due has not changed.
    Set `check_permissions` when a user makes the change (through the API or the UI):
    the sensors involved are then checked against the access of that user, and of the user whom the automation runs as,
    who stays the same, so that nobody's access widens without them knowing.
    Set `run_as_editor` as well to make the user making the change the one whom the automation runs as, instead;
    the sensors of the (edited) definition are then checked against that user's access only.
    Or name another user to run as, with `run_as_user_id`: the CLI, which is trusted, may name anyone,
    while a user making the change may only name a user they may see, and naming themselves is taking over;
    whether they may choose for someone else at all is up to the caller to check (see `user_administers_automations`).
    The edited automation is then checked against the access of the named user, as the CLI did before (see `run_user_problem`).

    An audit log record is added to the asset.
    When an edit is refused, the caller rolls the session back, as some changes may already be made.

    :param dependencies:        the automations whose runs this automation's runs wait for, replacing the ones it had; None leaves them as they are.
    The retry settings are described on `Automation`; `UNCHANGED` leaves a setting as it is, and None restores its default.
    :param check_permissions:   whether to check the change against the user making it (see above),
                                including that they may read the upstream automations named in `dependencies`.
    :returns: a list of (human-readable) changes; empty if nothing changed.
    :raises marshmallow.ValidationError: if the new definition, or the dependencies, are not possible.
    :raises ValueError: if the named user is missing, inactive, or not one the user making the change may see.
    :raises AssignedRunUserLacksAccess: if the named user could not run the edited automation.
    :raises werkzeug.exceptions.Forbidden: if a sensor, or the named data source, is not accessible to the user,
                                           or a sensor is not accessible to the user whom the automation runs as.
    """
    from flexmeasures.data.models.audit_log import AssetAuditLog

    # Naming yourself is taking the runs over, which needs no admin, and is checked against your own access only.
    if check_permissions and run_as_user_id == _current_user_id():
        run_as_editor, run_as_user_id = True, None
    # Check everything before changing anything, so that a refused update leaves the automation as it was.
    retry_settings = {
        name: value
        for name, value in dict(
            max_dispatch_attempts=max_dispatch_attempts,
            dispatch_retry_delay=dispatch_retry_delay,
            max_job_retries=max_job_retries,
            job_retry_delay=job_retry_delay,
        ).items()
        if value is not UNCHANGED
    }
    validate_retry_settings(automation.type, retry_settings)
    if dependencies is not None:
        validate_automation_dependencies(
            automation, dependencies, check_permissions=check_permissions
        )
    prepared = _validate_automation_edit(
        automation,
        cronstr=cronstr or automation.cronstr,
        timezone=timezone or automation.timezone,
        parameters=parameters,
        generator_class=generator_class,
        config=config,
        source=source,
        check_permissions=check_permissions,
        run_as_editor=run_as_editor,
        run_as_user_id=run_as_user_id,
    )

    changes = []
    reset_cursor = False
    new_revision = False
    if name is not None and name != automation.name:
        changes.append(f"name: '{automation.name}' → '{name}'")
        automation.name = name
    if cronstr is not None and cronstr != automation.cronstr:
        changes.append(f"cron string: '{automation.cronstr}' → '{cronstr}'")
        automation.cronstr = cronstr
        reset_cursor = True
    if timezone is not None and timezone != automation.timezone:
        changes.append(f"timezone: '{automation.timezone}' → '{timezone}'")
        automation.timezone = timezone
        reset_cursor = True
    if active is not None and active != automation.active:
        changes.append("activated" if active else "deactivated")
        if active:
            reset_cursor = True
        else:
            _cancel_waiting_scheduled_runs(automation)
        automation.active = active
    changes.extend(_set_criticality(automation, critical))
    changes.extend(_set_monitoring(automation, monitored))
    changes.extend(_set_retry_settings(automation, retry_settings))
    if prepared is not None:
        definition_changes = _apply_automation_edit(automation, prepared)
        changes.extend(definition_changes)
        new_revision = bool(definition_changes)
    changes.extend(_change_run_user(automation, run_as_editor, run_as_user_id))
    if reset_cursor or new_revision:
        # A new revision keeps the durable runs of the old and the new schedule (or definition) apart,
        # even where they fall on the same scheduled UTC time.
        automation.revision += 1
    if reset_cursor:
        # Runs from before the reset are not due by the new recurrence, which is also what the runs waiting for this automation go by (see `_state_without_upstream_run`).
        # A new definition alone keeps the recurrence, and so when it started.
        automation.revision_started_at = get_revision_start()
        automation.cursor = automation.revision_started_at - timedelta(minutes=1)
    # This records its own audit log line, as creating an automation with dependencies does.
    dependency_changes = (
        set_automation_dependencies(automation, dependencies, origin=origin)
        if dependencies is not None
        else []
    )
    if changes:
        AssetAuditLog.add_record(
            automation.asset,
            f"Updated automation '{automation.name}' ({automation.id}): {'; '.join(changes)}. Via {_via(origin)}.",
        )
    # An edit is also how a refused automation gets fixed (say, by taking over its runs), so its status is worked out anew.
    refresh_automation_status(automation)
    return changes + dependency_changes


def _cancel_waiting_scheduled_runs(automation: Automation) -> None:
    """End the scheduled runs of an automation that wait for others, as it is deactivated (not committed yet).

    Such a run would otherwise go ahead, late, once the automation is reactivated.
    What waits for one of these runs goes ahead without it, as for an inactive automation (see `_upstream_run_state`),
    once a runner looks at it again (see `get_dispatchable_automation_runs`).
    Runs on demand are left alone, as they were asked for.
    """
    now = _now_utc()
    for run in db.session.scalars(
        select(AutomationRun).where(
            AutomationRun.automation_id == automation.id,
            AutomationRun.trigger == "schedule",
            AutomationRun.dispatch_state == "waiting",
        )
    ):
        run.dispatch_state = "queued"
        run.dispatch_completed_at = now
        run.execution_state = "canceled"
        run.execution_completed_at = now
        run.last_error_type = AUTOMATION_DEACTIVATED
        run.last_error_message = "Canceled, as its automation was deactivated while this run waited for the runs of other automations."


def _describe_dependency(upstream: Automation, allow_failure: bool) -> str:
    """Name an upstream automation in a message, and say whether its failure is allowed for."""
    return f"{upstream.id}{' (also when it fails)' if allow_failure else ''}"


def _upstream_ids_reachable_from(automation_ids: set[int]) -> set[int]:
    """Return every automation that the given automations wait for, directly or through others."""
    reached: set[int] = set()
    frontier = set(automation_ids)
    while frontier:
        upstream_ids = set(
            db.session.scalars(
                select(AutomationDependency.upstream_id).where(
                    AutomationDependency.automation_id.in_(frontier)
                )
            ).all()
        )
        frontier = upstream_ids - reached
        reached |= upstream_ids
    return reached


def validate_automation_dependencies(
    automation: Automation | None,
    dependencies: list[dict[str, Any]],
    check_permissions: bool = False,
) -> None:
    """Check that an automation may wait for these upstream automations.

    The automations need not recur on the same schedule, as a run waits for the latest upstream run due at or before its own scheduled time (see `get_upstream_due_at`).
    An automation waiting for itself, directly or through others, would never run, so such a cycle is refused.

    :param automation:          the automation that is to wait, or None for one that is about to be created.
    :param dependencies:        dicts with the upstream automation under "upstream", and whether its failure is allowed for under "allow_failure".
    :param check_permissions:   whether to require that the current user may read each upstream automation (and so its asset).
    :raises marshmallow.ValidationError: if a dependency is not possible, under the "depends-on" field.
    :raises werkzeug.exceptions.Forbidden: if the current user may not read an upstream automation.
    """
    from flexmeasures.auth.policy import check_access

    automation_id = automation.id if automation is not None else None
    errors = []
    upstream_ids = [dependency["upstream"].id for dependency in dependencies]
    duplicates = sorted(
        {
            upstream_id
            for upstream_id in upstream_ids
            if upstream_ids.count(upstream_id) > 1
        }
    )
    if duplicates:
        errors.append(
            f"{'Automation' if len(duplicates) == 1 else 'Automations'} {', '.join(map(str, duplicates))}"
            f" {'is' if len(duplicates) == 1 else 'are'} named more than once."
        )
    for dependency in dependencies:
        upstream = dependency["upstream"]
        if check_permissions:
            check_access(upstream, "read")
        if automation_id is not None and upstream.id == automation_id:
            errors.append(f"Automation {upstream.id} cannot wait for itself.")
            continue
    # An automation that is about to be created has nothing waiting for it yet, so it cannot close a cycle.
    if automation_id is not None and automation_id in _upstream_ids_reachable_from(
        {upstream_id for upstream_id in upstream_ids if upstream_id != automation_id}
    ):
        errors.append(
            f"Automation {automation_id} would end up waiting for itself, as one of the automations it waits for already waits for it, directly or through others."
        )
    if errors:
        raise ValidationError({"depends-on": errors})


def set_automation_dependencies(
    automation: Automation,
    dependencies: list[dict[str, Any]],
    origin: str = "API",
) -> list[str]:
    """Replace the automations that an automation's runs wait for (not committed yet).

    Validate them first (see `validate_automation_dependencies`).
    An audit log record is added to the asset if anything changed.

    :param dependencies:    dicts with the upstream automation under "upstream", and whether its failure is allowed for under "allow_failure".
    :returns:               a list of (human-readable) changes; empty if nothing changed.
    """
    from flexmeasures.data.models.audit_log import AssetAuditLog

    current = {
        dependency.upstream_id: dependency.allow_failure
        for dependency in automation.dependencies
    }
    wanted = {
        dependency["upstream"].id: bool(dependency.get("allow_failure", False))
        for dependency in dependencies
    }
    if current == wanted:
        return []
    upstreams = {
        dependency["upstream"].id: dependency["upstream"] for dependency in dependencies
    }
    automation.dependencies = [
        AutomationDependency(
            automation=automation,
            upstream=upstreams[upstream_id],
            allow_failure=allow_failure,
        )
        for upstream_id, allow_failure in sorted(wanted.items())
    ]
    described = (
        ", ".join(
            _describe_dependency(upstreams[upstream_id], allow_failure)
            for upstream_id, allow_failure in sorted(wanted.items())
        )
        or "none"
    )
    change = f"depends on: {described}"
    if automation.id is not None:
        AssetAuditLog.add_record(
            automation.asset,
            f"Updated automation '{automation.name}' ({automation.id}): {change}. Via {_via(origin)}.",
        )
    return [change]


def serialize_automation_dependencies(automation: Automation) -> list[dict[str, Any]]:
    """Render the automations an automation waits for, as the API names them.

    Each one comes with its name and asset, so that it can be told apart without being listed alongside this automation.
    An automation can go on waiting for one its users may no longer read, which then stays a bare ID.
    """
    return [
        {
            "automation": dependency.upstream_id,
            "allow-failure": dependency.allow_failure,
            **(
                {
                    "name": dependency.upstream.name,
                    "asset": dependency.upstream.asset_id,
                    "asset-name": dependency.upstream.asset.name,
                }
                if _current_user_may_read(dependency.upstream)
                else {}
            ),
        }
        for dependency in automation.dependencies
    ]


def _current_user_may_read(automation: Automation) -> bool:
    """Whether the current user may read this automation, which nobody on the command line is logged in to do."""
    from flask_security import current_user
    from werkzeug.exceptions import Forbidden, Unauthorized

    from flexmeasures.auth.policy import check_access

    if not current_user or not current_user.is_authenticated:
        return False
    try:
        check_access(automation, "read")
    except (Forbidden, Unauthorized):
        return False
    return True


def _set_criticality(automation: Automation, critical: bool | None) -> list[str]:
    """Flag an automation as critical, or no longer critical.

    Criticality says who is told when a run fails, not which runs are due,
    so it does not reset the cursor or count up the revision.

    :param critical: None leaves it as it is.
    :returns: a list of (human-readable) changes; empty if nothing changed.
    """
    if critical is None or critical == automation.critical:
        return []
    automation.critical = critical
    return ["flagged as critical" if critical else "no longer critical"]


def _set_monitoring(automation: Automation, monitored: bool | None) -> list[str]:
    """Switch whether `flexmeasures monitor automations` reports an automation's failed runs.

    :param monitored: None leaves it as it is.
    :returns: a list of (human-readable) changes; empty if nothing changed.
    """
    if monitored is None or monitored == automation.monitored:
        return []
    automation.monitored = monitored
    if monitored:
        automation.monitoring_resumed_at = server_now()
    return ["monitoring switched on" if monitored else "monitoring switched off"]


def check_run_access(
    automation: Automation, automation_run: AutomationRun | None = None
) -> None:
    """Require the user whom an automation runs as to have access to what a run (or the given run) involves.

    That is the asset, the sensors the run reads from and records data on,
    and, for forecasts and reports, the accounts, assets and sensors whose annotations its data generator reads.
    An automation set up through the CLI runs as nobody, and is not checked.

    :raises RunsRefused: if that user may not run it.
    :raises AutomationSensorsUnknown: if the sensors cannot be worked out.
    """
    from flexmeasures.data.automations import check_execution_access

    if automation.execution_user_id is None:
        return
    check_execution_access(
        automation, resolve_automation_sensors(automation, automation_run)
    )
    # A run reads the annotations its own data source's config names, which an edit since may have changed.
    generator = generator_of_run(automation, automation_run)
    if automation.type != "scheduling" and generator is not None:
        check_execution_access(
            automation,
            {
                "input_sensors": annotation_sources(generator.data_generator),
                "output_sensors": [],
            },
        )


def run_user_problem(automation: Automation, named: bool = False) -> str | None:
    """Say why the user whom an automation runs as could not run it, as every run would be refused, or None if they could.

    The answer says nothing about how to take the runs over, which is up to the interface asking.
    For a user just named to run it (`named`), whom it does not run as once the edit is refused,
    the answer speaks of that user alone, e.g. "Ann (user 4) does not have 'read' permission on sensor 10."
    """
    from flexmeasures.data.automations import RunsRefused

    try:
        check_run_access(automation)
    except AutomationSensorsUnknown as exc:
        return str(exc)
    except RunsRefused as exc:
        return exc.user_problem if named else exc.refusal
    return None


def delete_automation(automation: Automation, origin: str = "API"):
    """Delete an automation (not committed yet), recording it in the asset's audit log."""
    from flexmeasures.data.models.audit_log import AssetAuditLog

    AssetAuditLog.add_record(
        automation.asset,
        f"Deleted automation '{automation.name}' ({automation.id}) via {_via(origin)}.",
    )
    db.session.delete(automation)


def serialize_automation_run(
    run: AutomationRun, may_read: Callable[[Automation], bool] | None = None
) -> dict[str, Any]:
    """Return operator-facing durable status for one automation run.

    :param may_read:    whether the reader may read an automation, so that they learn nothing about an upstream automation they may not read,
                        or None for a reader who may read every one, such as the host (see `upstream_runs_for_reader`).
    """
    latest_attempt = run.attempts[-1] if run.attempts else None
    upstream_runs, error_message = upstream_runs_for_reader(run, may_read)
    return {
        "id": run.id,
        "scheduled-at": run.scheduled_at.isoformat(),
        "revision": run.revision,
        "trigger": run.trigger,
        "dispatch-state": run.dispatch_state,
        "execution-state": run.execution_state,
        "attempt-count": run.attempt_count,
        "critical-failure-notified-at": (
            run.critical_failure_notified_at.isoformat()
            if run.critical_failure_notified_at
            else None
        ),
        "intended-job-count": run.intended_job_count,
        "queued-job-count": run.queued_job_count,
        "first-enqueued-at": (
            run.first_enqueued_at.isoformat() if run.first_enqueued_at else None
        ),
        "dispatch-completed-at": (
            run.dispatch_completed_at.isoformat() if run.dispatch_completed_at else None
        ),
        "execution-completed-at": (
            run.execution_completed_at.isoformat()
            if run.execution_completed_at
            else None
        ),
        # What the run found of the upstream runs it waits for, when it last looked (see `check_upstream_runs`).
        "upstream-runs": upstream_runs,
        # The run and job this run performed directly, if it is a direct run (see `direct_run_of_automation_job`).
        "direct-run-of": (run.plan or {}).get(DIRECT_RUN_OF),
        "claim-owner": run.claim_owner,
        "claim-expires-at": (
            run.claim_expires_at.isoformat() if run.claim_expires_at else None
        ),
        "last-error": (
            {
                "type": run.last_error_type,
                "message": error_message,
            }
            if run.last_error_type or run.last_error_message
            else None
        ),
        "latest-attempt": (
            {
                "attempt-no": latest_attempt.attempt_no,
                "owner": latest_attempt.owner,
                "started-at": latest_attempt.started_at.isoformat(),
                "finished-at": (
                    latest_attempt.finished_at.isoformat()
                    if latest_attempt.finished_at
                    else None
                ),
                "outcome": latest_attempt.outcome,
                "queued-job-count": latest_attempt.queued_job_count,
                "error": (
                    {
                        "type": latest_attempt.error_type,
                        "message": latest_attempt.error_message,
                    }
                    if latest_attempt.error_type or latest_attempt.error_message
                    else None
                ),
            }
            if latest_attempt is not None
            else None
        ),
        "jobs": [
            {
                "logical-job-key": intent.logical_job_key,
                "rq-job-id": intent.rq_job_id,
                "queue": intent.queue,
                "kind": intent.kind,
                "status": intent.status,
                "depends-on": list(intent.depends_on or []),
                "enqueued-at": (
                    intent.enqueued_at.isoformat() if intent.enqueued_at else None
                ),
                "started-at": (
                    intent.started_at.isoformat() if intent.started_at else None
                ),
                "finished-at": (
                    intent.finished_at.isoformat() if intent.finished_at else None
                ),
                "last-error": (
                    {
                        "type": intent.last_error_type,
                        "message": intent.last_error_message,
                    }
                    if intent.last_error_type or intent.last_error_message
                    else None
                ),
                "retry-count": intent.retry_count,
                # When the job is queued again, while it waits for a retry.
                "retry-due-at": (
                    intent.retry_due_at.isoformat() if intent.retry_due_at else None
                ),
            }
            for intent in run.job_intents
        ],
    }


def _count_automation_runs_per_state(
    automation_id: int, state_column
) -> dict[str, int]:
    """Count an automation's runs per value of one state column, in the database."""
    rows = db.session.execute(
        select(state_column, func.count())
        .where(AutomationRun.automation_id == automation_id)
        .group_by(state_column)
    ).all()
    return {state: count for state, count in rows}


def get_automation_run_stats(
    automation: Automation, may_read: Callable[[Automation], bool] | None = None
) -> dict[str, Any]:
    """Summarize durable automation runs for API and UI status displays.

    An automation keeps a run record per scheduled run, so its history grows without bound,
    while this summary only ever shows counts and the most recent few.
    Count in the database and read only those few in full, rather than loading a year of runs to render a panel.

    :param may_read:    whether the reader may read an automation, or None for a reader who may read every one (see `serialize_automation_run`).
    """
    dispatch_counts = _count_automation_runs_per_state(
        automation.id, AutomationRun.dispatch_state
    )
    execution_counts = _count_automation_runs_per_state(
        automation.id, AutomationRun.execution_state
    )
    recent_runs = db.session.scalars(
        select(AutomationRun)
        .where(AutomationRun.automation_id == automation.id)
        .order_by(AutomationRun.scheduled_at.desc(), AutomationRun.id.desc())
        .limit(AUTOMATION_RUN_STATS_RECENT_LIMIT)
        .options(
            # The serialization reads both of these for every run, so fetch them in one query each, not per run.
            selectinload(AutomationRun.attempts),
            selectinload(AutomationRun.job_intents),
        )
    ).all()
    serialized_runs = [serialize_automation_run(run, may_read) for run in recent_runs]
    return {
        "total": sum(dispatch_counts.values()),
        "dispatch": dispatch_counts,
        "execution": execution_counts,
        "latest-run": serialized_runs[0] if serialized_runs else None,
        "recent-runs": serialized_runs,
    }


def get_forecast_output_sensor(parameters: dict[str, Any]) -> Sensor:
    """Resolve the sensor on which a forecast automation registers beliefs."""
    sensor_reference = parameters.get("sensor-to-save")
    if sensor_reference is None:
        sensor_reference = parameters.get("sensor_to_save")
    if sensor_reference is None:
        sensor_reference = parameters.get("sensor")

    if isinstance(sensor_reference, Sensor):
        return sensor_reference
    sensor_id = _stored_sensor_id(sensor_reference)
    if sensor_id is None:
        raise ValueError("Forecast automation has no valid output sensor.")

    sensor = db.session.get(Sensor, sensor_id)
    if sensor is None:
        raise ValueError(
            f"Forecast automation output sensor {sensor_id} does not exist."
        )
    return sensor


def validate_automation_output_scope(
    asset_id: int, output_sensor: Sensor, automation_type: str
) -> None:
    """Require generated output on the automation asset or a descendant."""
    if not asset_is_in_subtree(asset_id, output_sensor.generic_asset_id):
        raise ValueError(
            f"{automation_type.capitalize()} automation output sensor {output_sensor.id} must belong to asset "
            f"{asset_id} or one of its descendants."
        )


def renew_automation_run_claim(
    run_id: int,
    owner: str,
    lease: timedelta = AUTOMATION_RUN_CLAIM_LEASE,
) -> bool:
    """Extend this runner's claim on a run, and say whether it still holds it.

    A runner claims every run it is about to work on at once, and then dispatches them one after the other,
    so the claim on the last of them may be older than the lease by the time its turn comes.
    Renewing it just before dispatching keeps the lease describing the dispatch that is actually happening.
    """
    now = _now_utc()
    result = db.session.execute(
        update(AutomationRun)
        .where(
            AutomationRun.id == run_id,
            AutomationRun.claim_owner == owner,
            AutomationRun.claim_expires_at > now,
        )
        .values(claim_expires_at=_claim_expires_at(now, lease))
        .execution_options(synchronize_session=False)
    )
    db.session.commit()
    return result.rowcount == 1


def dispatch_automation_run(
    claimed_run: ClaimedAutomationRun,
) -> dict[str, Any]:
    """Dispatch an already claimed automation run and record its attempt outcome.

    :raises AutomationRunClaimLost: if another runner took the run over while this one was working through its batch.
    """
    run = claimed_run.run
    # The attempt says which runner is dispatching, where the run itself says who holds it now, which may be another runner.
    owner = claimed_run.attempt.owner if claimed_run.attempt is not None else None
    if owner is not None and not renew_automation_run_claim(run.id, owner):
        # Say so on the attempt, so that the record shows why this runner queued nothing.
        _finish_attempt(claimed_run.attempt, "claim_lost", 0)
        db.session.commit()
        raise AutomationRunClaimLost(
            f"Automation run {run.id} is no longer claimed by {owner}, so another runner is dispatching it."
        )
    if run.automation.dependencies and not run.job_intents:
        # A run that queued jobs before was past its upstream runs already, so a retry does not wait for them again.
        verdict, found = check_upstream_runs(run)
        run.plan = {**dict(run.plan or {}), "upstream-runs": found}
        if verdict == "wait":
            return _hold_automation_run(claimed_run, found)
        if verdict == "skip":
            return _skip_automation_run(claimed_run, found)
        db.session.commit()
    try:
        returns = run_automation(run.automation, automation_run=run)
    except Exception as exc:
        mark_automation_run_dispatch_failed(run.id, claimed_run.attempt, exc)
        raise
    mark_automation_run_dispatch_queued(run.id, claimed_run.attempt)
    return {
        "run_id": run.id,
        "job_id": returns.get("job_id") if returns else None,
        "n_jobs": returns.get("n_jobs") if returns else 0,
        # Why it queued nothing, if it says so.
        "message": returns.get("message") if returns else None,
        "dispatch_state": "queued",
    }


def get_automations_waiting_for(automation: Automation) -> list[Automation]:
    """Return the automations that wait for this one directly, active or not."""
    return list(
        db.session.scalars(
            select(Automation)
            .join(
                AutomationDependency,
                AutomationDependency.automation_id == Automation.id,
            )
            .where(AutomationDependency.upstream_id == automation.id)
            .order_by(Automation.id)
        ).unique()
    )


def get_automations_in_scope(
    scope: str, account_ids: Collection[int]
) -> list[Automation]:
    """Return automations across assets, by ID.

    :param scope:       'public' for those on public assets, or 'all' to add those on the assets of these accounts.
    :param account_ids: the accounts whose assets count, for scope 'all'.
    """
    from flexmeasures.data.models.generic_assets import GenericAsset

    on_public_asset = GenericAsset.account_id.is_(None)
    return list(
        db.session.scalars(
            select(Automation)
            .join(GenericAsset, GenericAsset.id == Automation.asset_id)
            .where(
                on_public_asset
                if scope == "public"
                else on_public_asset | GenericAsset.account_id.in_(account_ids)
            )
            .order_by(Automation.id)
        ).unique()
    )


CHAIN_INCLUDES = ("upstream", "downstream")


def _reason_not_to_run(
    candidate: Automation,
    exclude: Collection[int],
    may_run: Callable[[Automation], bool] | None,
) -> str | None:
    """Say why an automation in a chain does not run along with it, if it does not."""
    if candidate.id in exclude:
        return "You left it out."
    if not candidate.active:
        return "It is inactive."
    if may_run is not None and not may_run(candidate):
        return "You may not run this automation."
    return None


def _in_chain_order(automations: list[Automation]) -> list[Automation]:
    """Order automations so that each comes after the ones among them it waits for, those that can run side by side by ID."""
    by_id = {automation.id: automation for automation in automations}
    waits_for = {
        automation.id: {
            dependency.upstream_id
            for dependency in automation.dependencies
            if dependency.upstream_id in by_id
        }
        for automation in automations
    }
    ordered: list[Automation] = []
    while waits_for:
        # Dependencies form no cycle (see `validate_automation_dependencies`), so there is always one ready.
        ready = sorted(
            automation_id
            for automation_id, upstream in waits_for.items()
            if not upstream
        ) or sorted(waits_for)
        for automation_id in ready:
            ordered.append(by_id[automation_id])
            del waits_for[automation_id]
        for upstream in waits_for.values():
            upstream.difference_update(ready)
    return ordered


def get_chain_automations(
    automation: Automation,
    include: str,
    exclude: Collection[int] = (),
    may_run: Callable[[Automation], bool] | None = None,
    may_read: Callable[[Automation], bool] | None = None,
) -> tuple[list[Automation], list[tuple[Automation, str]]]:
    """Return the automations to run along with this one, upstream or downstream of it, and those that do not run, with the reason.

    Upstream are the automations this one waits for, directly or through others; downstream are those that wait for it.
    An automation that does not run takes along what can only be reached through it:
    upstream, nothing would use their results, and downstream, they would compute with results that were not renewed.

    :param include:     'upstream' or 'downstream'.
    :param exclude:     IDs of automations not to run, as asked for.
    :param may_run:     whether an automation may be run, by default all of them.
    :param may_read:    whether an automation may be named, in the reason another one does not run along with it; by default all of them.
    :returns:           the automations that run, this one included, in the order they run (see `_in_chain_order`),
                        and those that do not, for being left out, inactive or not allowed,
                        followed by what they take along, each with the reason.
    """

    def neighbours_of(current: Automation) -> list[Automation]:
        if include == "upstream":
            return sorted(
                (dependency.upstream for dependency in current.dependencies),
                key=lambda upstream: upstream.id,
            )
        return get_automations_waiting_for(current)

    reached = {automation.id}
    frontier = [automation]
    running = [automation]
    excluded: list[tuple[Automation, str]] = []
    while frontier:
        found = []
        for current in frontier:
            for neighbour in neighbours_of(current):
                if neighbour.id in reached:
                    continue
                reached.add(neighbour.id)
                reason = _reason_not_to_run(neighbour, exclude, may_run)
                if reason is not None:
                    excluded.append((neighbour, reason))
                    continue
                running.append(neighbour)
                found.append(neighbour)
        frontier = found
    # What can only be reached through an automation that does not run does not run either, which is said, too.
    frontier = [step for step, _ in excluded]
    while frontier:
        found = []
        for current in frontier:
            if may_read is not None and not may_read(current):
                name = "an automation"
            else:
                name = current.name
            does_not_run = "you left out" if current.id in exclude else "does not run"
            for neighbour in neighbours_of(current):
                if neighbour.id in reached:
                    continue
                reached.add(neighbour.id)
                excluded.append(
                    (
                        neighbour,
                        (
                            f"Only runs for {name}, which {does_not_run}."
                            if include == "upstream"
                            else f"Waits for {name}, which {does_not_run}."
                        ),
                    )
                )
                found.append(neighbour)
        frontier = found
    return _in_chain_order(running), excluded


def plan_automation_chain(
    automation: Automation,
    include: str,
    exclude: Collection[int] = (),
    may_read: Callable[[Automation], bool] | None = None,
    may_run: Callable[[Automation], bool] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Say what running an automation along with what is upstream or downstream of it comes down to (see `get_chain_automations`).

    :returns:   under 'steps', the automations that run, in the order they run,
                each with what it waits for among them and among those that do not run,
                and under 'excluded', those that do not run, each with the reason,
                which of the steps wait for it, and when it last succeeded (null if never),
                as the steps that wait for it go by the results it produced then.
                One the user may not read is left out of both.
    """
    chain, excluded = get_chain_automations(
        automation, include, exclude, may_run, may_read
    )
    if may_read is not None:
        excluded = [(step, reason) for step, reason in excluded if may_read(step)]
    involved = {step.id for step in chain} | {step.id for step, _ in excluded}

    def describe(step: Automation) -> dict[str, Any]:
        if may_read is not None and not may_read(step):
            return {}
        return {
            "name": step.name,
            "asset": step.asset_id,
            "asset-name": step.asset.name,
        }

    def describe_excluded(step: Automation, reason: str) -> dict[str, Any]:
        described = {
            "automation": step.id,
            "reason": reason,
            "waited-for-by": [
                other.id
                for other in chain
                if any(
                    dependency.upstream_id == step.id
                    for dependency in other.dependencies
                )
            ],
            **describe(step),
        }
        if "name" in described:
            last_succeeded_at = get_last_succeeded_at(step)
            described["last-succeeded-at"] = (
                last_succeeded_at.isoformat() if last_succeeded_at is not None else None
            )
        return described

    return {
        "steps": [
            {
                "automation": step.id,
                "waits-for": [
                    dependency.upstream_id
                    for dependency in step.dependencies
                    if dependency.upstream_id in involved
                ],
                **describe(step),
            }
            for step in chain
        ],
        "excluded": [describe_excluded(step, reason) for step, reason in excluded],
    }


def get_last_succeeded_at(automation: Automation) -> datetime | None:
    """Return when the latest successful run of an automation ended, scheduled or on demand, or None if none did."""
    return db.session.scalar(
        select(func.max(AutomationRun.execution_completed_at)).where(
            AutomationRun.automation_id == automation.id,
            AutomationRun.execution_state == "succeeded",
        )
    )


def _get_latest_waited_for_run(automation: Automation) -> AutomationRun | None:
    """Return the run that ended last among the runs of an automation that scheduled runs waiting for it look at, leaving out the runs that say nothing about how it does.

    Those are its scheduled runs (see `check_upstream_runs`), of its current revision,
    as an edit starts a new revision whose runs have yet to show whether the edit fixed things, like its status does (see `flexmeasures.data.services.automation_status`).
    Left out are the runs canceled as it was deactivated, and the runs skipped for being older than a runner's catch-up bound
    (`ERROR_TYPES_NOT_COUNTING_AS_FAILED_RUN`), which do not stop what waits for them either (see `_upstream_run_state`).
    """
    return db.session.scalars(
        select(AutomationRun)
        .where(
            AutomationRun.automation_id == automation.id,
            AutomationRun.trigger == "schedule",
            AutomationRun.revision == automation.revision,
            AutomationRun.execution_completed_at.is_not(None),
            or_(
                AutomationRun.last_error_type.is_(None),
                AutomationRun.last_error_type.not_in(
                    ERROR_TYPES_NOT_COUNTING_AS_FAILED_RUN
                ),
            ),
        )
        .order_by(AutomationRun.execution_completed_at.desc())
        .limit(1)
    ).first()


def _has_ended_run(automation: Automation) -> bool:
    """Say whether any run of an automation ended, scheduled or on demand, of any revision, leaving out the runs that say nothing about how it does."""
    return (
        db.session.scalar(
            select(AutomationRun.id)
            .where(
                AutomationRun.automation_id == automation.id,
                AutomationRun.execution_completed_at.is_not(None),
                or_(
                    AutomationRun.last_error_type.is_(None),
                    AutomationRun.last_error_type.not_in(
                        ERROR_TYPES_NOT_COUNTING_AS_FAILED_RUN
                    ),
                ),
            )
            .limit(1)
        )
        is not None
    )


def get_upstream_warnings(
    automation: Automation, upstream_ids: Collection[int]
) -> list[dict[str, Any]]:
    """Warn about the automations this one waits for that do not deliver what its runs need yet, to help start a chain.

    Each of these upstream automations is warned about if:

    - it is inactive ('inactive'), so the runs waiting for it go ahead without its results;
    - its runs are refused, as its status says ('runs-refused'), for instance because the user it runs as is inactive,
      so the runs waiting for it are skipped until its runs can start, unless the dependency allows for failure;
      the message gives the reason its status gives;
    - its latest scheduled run did not succeed ('latest-run-failed'), so the runs waiting for it are skipped until it succeeds,
      unless the dependency allows for failure; only the scheduled runs of its current revision count, as those are what scheduled runs wait for
      (see `_get_latest_waited_for_run`), so a failed run on demand is not warned about;
    - it never succeeded ('never-succeeded'), so the runs waiting for it go ahead without its results until it does.

    An upstream automation whose failure is allowed for, and which succeeded before, is not warned about,
    as going ahead on the results it last produced is what allowing for its failure asks for.
    Nothing is run: running the chain up to this automation is left to the user (see `run_automation_chain`).

    :param upstream_ids:    the upstream automations to look at, such as the ones just added as dependencies.
    :returns:               for each upstream automation warned about, in the order of their IDs,
                            its ID, name and asset, the problem, when it last succeeded (null if never) and a message saying what that means.
    """
    warnings = []
    # Going by the upstream automations themselves, as the IDs on dependencies that were just set are only filled in once flushed.
    for dependency in sorted(automation.dependencies, key=lambda d: d.upstream.id):
        upstream = dependency.upstream
        if upstream.id not in upstream_ids:
            continue
        label = f"{upstream.name} (automation {upstream.id})"
        last_succeeded_at = get_last_succeeded_at(upstream)
        latest_run = _get_latest_waited_for_run(upstream)
        if not upstream.active:
            problem = "inactive"
            message = f"{label} is inactive, so this automation's runs go ahead without its results."
        elif upstream.status == STATUS_RUNS_REFUSED and not (
            dependency.allow_failure and last_succeeded_at is not None
        ):
            problem = "runs-refused"
            # The reason comes from the upstream automation's status, so the warning and the status cannot disagree.
            reason = (upstream.status_message or "").strip()
            if reason and reason[-1] not in ".!?":
                reason += "."
            message = (
                f"The runs of {label} are refused{': ' + reason if reason else '.'}"
            )
            message += (
                " Until they can start, the runs of this automation go ahead without its results."
                if dependency.allow_failure
                else " Until they can start, the runs of this automation are skipped."
            )
        elif (
            latest_run is not None
            and latest_run.execution_state != "succeeded"
            and not dependency.allow_failure
        ):
            problem = "latest-run-failed"
            message = (
                f"The latest run of {label} {_describe_unsuccessful_run(latest_run)}."
                " Until it succeeds, the runs of this automation are skipped."
            )
        elif last_succeeded_at is None:
            problem = "never-succeeded"
            if not _has_ended_run(upstream):
                message = f"{label} has not run yet, so this automation's runs go ahead without its results until it first runs."
            else:
                message = f"{label} has not succeeded yet, so this automation's runs go ahead without its results until it does."
        else:
            continue
        warnings.append(
            {
                "automation": upstream.id,
                "name": upstream.name,
                "asset": upstream.asset_id,
                "asset-name": upstream.asset.name,
                "problem": problem,
                "last-succeeded-at": (
                    last_succeeded_at.isoformat()
                    if last_succeeded_at is not None
                    else None
                ),
                "message": message,
            }
        )
    return warnings


def get_upstream_ids_to_warn_about(
    automation: Automation, waited_for: dict[int, bool]
) -> list[int]:
    """Say which of the automations an edited automation waits for to warn about (see `get_upstream_warnings`).

    These are the ones it newly waits for, and the ones whose failure it no longer allows for,
    as a failed run of those now gets its runs skipped.
    The others were warned about when they were added, so an edit that leaves them be does not repeat that.

    :param waited_for:  what the automation waited for before the edit: per upstream automation ID, whether its failure was allowed for.
    """
    # Going by the upstream automations themselves, as the IDs on dependencies that were just set are only filled in once flushed.
    return [
        dependency.upstream.id
        for dependency in automation.dependencies
        if dependency.upstream.id not in waited_for
        or (waited_for[dependency.upstream.id] and not dependency.allow_failure)
    ]


def _new_on_demand_run(
    automation: Automation, scheduled_at: datetime, dispatch_state: str
) -> AutomationRun:
    """Make a durable record for a run asked for on demand (not committed yet)."""
    run = AutomationRun(
        automation=automation,
        scheduled_at=scheduled_at,
        revision=automation.revision,
        trigger="on-demand",
        automation_type=automation.type,
        generator_id=automation.generator_id,
        dispatch_state=dispatch_state,
        execution_state="pending",
        attempt_count=0,
        parameters=dict(automation.parameters or {}),
        plan=_run_snapshot(automation, scheduled_at),
    )
    db.session.add(run)
    return run


def _start_on_demand_runs(
    automations: list[Automation],
    scheduled_at: datetime,
    owner: str,
    claimed_at: datetime,
) -> tuple[dict[int, AutomationRun], list[ClaimedAutomationRun]]:
    """Record a run for each of these automations, asked for together, and claim the ones that can start.

    An automation that waits for none of the others can start, and the others wait, for the runs asked for along with them only.

    :returns:   the runs per automation ID, and the claimed runs for the caller to dispatch.
    """
    involved = {automation.id for automation in automations}
    runs: dict[int, AutomationRun] = {}
    starting: list[AutomationRun] = []
    for automation in automations:
        waits = any(
            dependency.upstream_id in involved for dependency in automation.dependencies
        )
        run = _new_on_demand_run(
            automation, scheduled_at, "waiting" if waits else "claimed"
        )
        runs[automation.id] = run
        if not waits:
            run.claim_owner = owner
            run.claimed_at = claimed_at
            run.claim_expires_at = _claim_expires_at(
                claimed_at, AUTOMATION_RUN_CLAIM_LEASE
            )
            run.attempt_count = 1
            starting.append(run)
    db.session.flush()
    for automation in automations:
        run = runs[automation.id]
        if run not in starting:
            run.plan = {
                **dict(run.plan or {}),
                "chain-upstream-runs": [
                    {
                        "automation": dependency.upstream_id,
                        "run": runs[dependency.upstream_id].id,
                    }
                    for dependency in automation.dependencies
                    if dependency.upstream_id in runs
                ],
            }
    claimed_runs = [
        ClaimedAutomationRun(run=run, attempt=_new_attempt(run, owner, claimed_at))
        for run in starting
    ]
    db.session.commit()
    return runs, claimed_runs


def run_automation_chain(
    automation: Automation,
    include: str | None,
    exclude: Collection[int] = (),
    may_run: Callable[[Automation], bool] | None = None,
    now: datetime | None = None,
    owner: str | None = None,
    may_read: Callable[[Automation], bool] | None = None,
) -> tuple[list[AutomationRun], dict[str, Any] | None, list[tuple[Automation, str]]]:
    """Run an automation now, along with what is upstream or downstream of it (see `get_chain_automations`), each once the runs it waits for ended.

    Including what is downstream is how a chain is re-run, for instance once the data at its start was backfilled.
    Including what is upstream is how an automation is brought up to date, with what its results are based on.
    The runs that wait for none of the others start right away; each of the others waits for the runs asked for along with it only,
    and is skipped if one of those failed, as a scheduled run is, unless its dependency allows for failure.
    An automation that does not run is simply not waited for, so what waits for it goes by the results it already has.
    None of these runs affect the automations' recurrence, and the runner does not retry them if their jobs failed to queue.
    With nothing to include, the automation runs on its own, which is still recorded as a run, so its run history and when it last succeeded show it.

    :param include: 'upstream' or 'downstream', or None to run the automation on its own.
    :param exclude: IDs of automations not to run.
    :param may_run: whether an automation may be run, by default all of them.
    :param may_read: whether an automation may be named, and listed among those that do not run; by default all of them.
    :returns:       the runs in the order they run,
                    what this automation's own run dispatched if it started right away (see `dispatch_automation_run`),
                    and the automations that do not run, with the reason.
    :raises:        whatever this automation's own run raised while queueing its jobs, if it started right away.
    """
    claimed_at = _now_utc()
    if include is None:
        chain, excluded = [automation], []
    else:
        chain, excluded = get_chain_automations(
            automation, include, exclude, may_run, may_read
        )
        if may_read is not None:
            excluded = [(step, reason) for step, reason in excluded if may_read(step)]
    runs, claimed_runs = _start_on_demand_runs(
        chain,
        floor_to_minute(now or claimed_at),
        owner or _runner_owner(),
        claimed_at,
    )
    returns = None
    for claimed_run in claimed_runs:
        if claimed_run.run.automation_id == automation.id:
            # Whoever asked for this automation to run is told right away if it failed to queue its jobs, as for a single run.
            returns = dispatch_automation_run(claimed_run)
            continue
        try:
            dispatch_automation_run(claimed_run)
        except Exception as exc:
            # Any error, whatever its kind, was recorded on the run by the dispatch, which ends it (see `_dispatch_was_given_up`).
            # The other runs that can start have nothing to do with it, and a runner settles what waits for this one.
            current_app.logger.warning(
                f"Automation run {claimed_run.run.id} failed to dispatch: {exc}"
            )
    return [runs[step.id] for step in chain], returns, excluded


def run_automation(
    automation: Automation,
    automation_run: AutomationRun | None = None,
    scheduled_at: datetime | None = None,
) -> dict[str, Any] | None:
    """Queue the jobs for one run of an automation.

    A durable run (see `dispatch_automation_run`) carries the time it was scheduled for; a run on demand has none.

    :returns: a dict like {"job_id": <uuid>, "n_jobs": <int>}.
    """
    from flexmeasures.data.automations import get_automation_handler

    if scheduled_at is None and automation_run is not None:
        scheduled_at = automation_run.scheduled_at
    handler = get_automation_handler(automation.type)
    check_run_access(automation, automation_run)
    return handler.run(
        automation, automation_run=automation_run, scheduled_at=scheduled_at
    )


def generator_of_run(
    automation: Automation, automation_run: AutomationRun | None = None
) -> DataSource | None:
    """The data source a run computes with: the one it was claimed with, also when the automation has been pointed at another one since.

    A run on demand has no record, and computes with the automation's current data source.
    """
    if automation_run is not None and automation_run.generator_id is not None:
        return (
            db.session.get(DataSource, automation_run.generator_id)
            or automation.generator
        )
    return automation.generator


def _run_forecast_automation(
    automation: Automation,
    automation_run: AutomationRun | None = None,
    scheduled_at: datetime | None = None,
) -> dict[str, Any] | None:
    # A retry forecasts with the configuration the run was planned with.
    # That configuration decides how many jobs a run has,
    # so re-planning it with another one would plan jobs the run's intents do not describe (see `ensure_automation_run_job_intents`).
    generator = generator_of_run(automation, automation_run)
    if generator is None:
        raise ValueError(
            f"Automation {automation.id} has no data generator to run (generator_id is not set)."
        )
    # Work on a copy, as the data generator is cached on the data source,
    # which may be shared by several automations (as in `resolve_automation_sensors`).
    forecaster = copy(generator.data_generator)
    if not isinstance(forecaster, Forecaster):
        raise ValueError(
            f"Data source {generator.id} of automation {automation.id} does not store a Forecaster."
        )
    parameters = (
        dict(automation_run.parameters)
        if automation_run is not None
        else dict(automation.parameters)
    )
    output_sensor = get_forecast_output_sensor(parameters)
    validate_automation_output_scope(
        automation.asset_id, output_sensor, automation.type
    )
    # Wipe any parameter state the copy inherited from a previous run.
    forecaster._parameters = None
    forecaster.set_job_trigger(
        "automation",
        automation_id=automation.id,
        automation_run_id=automation_run.id if automation_run is not None else None,
    )
    return forecaster.compute(
        as_job=True,
        parameters=resolve_automation_window(
            parameters,
            automation.type,
            automation.timezone,
            scheduled_at,
        ),
    )


def _run_report_automation(
    automation: Automation,
    automation_run: AutomationRun | None = None,
    scheduled_at: datetime | None = None,
) -> dict[str, Any] | None:
    # A retried run reports with the data source and the parameters it was planned with, rather than whatever the automation says now.
    generator = generator_of_run(automation, automation_run)
    if generator is None:
        raise ValueError(
            f"Automation {automation.id} has no data generator to run (generator_id is not set)."
        )
    reporter = generator.data_generator
    if not isinstance(reporter, Reporter):
        raise ValueError(
            f"Data source {generator.id} of automation {automation.id} does not store a Reporter."
        )
    parameters = prepare_report_parameters(
        (
            dict(automation_run.parameters)
            if automation_run is not None
            else dict(automation.parameters)
        ),
        automation.cronstr,
        automation.timezone,
        automation_id=automation.id,
        scheduled_at=scheduled_at,
    )
    if pd.Timestamp(parameters["start"]) >= pd.Timestamp(parameters["end"]):
        # Not every reporter can compute a report on an empty window, and a failing job would not record coverage either,
        # so an empty window queues no job at all.
        current_app.logger.info(
            f"Report automation {automation.id} has nothing new to report on, up to {parameters['end']}, so it queues no job."
        )
        if automation_run is not None:
            record_automation_run_jobs(automation_run.id, [])
        return {
            "job_id": None,
            "n_jobs": 0,
            "message": f"Automation {automation.id} has nothing new to report on, as its reports already cover its window, which ends at {parameters['end']}.",
        }
    report_sensors = resolve_data_generator_sensors(
        reporter, reporter._parameters_schema.load(parameters)
    )
    for output_sensor in report_sensors["output_sensors"]:
        validate_automation_output_scope(
            automation.asset_id, output_sensor, automation.type
        )
    # The data generator instance is cached on the data source, which may be shared by several automations,
    # so wipe any parameter state from a previous run.
    reporter._parameters = None
    reporter.set_job_trigger(
        "automation",
        automation_id=automation.id,
        automation_run_id=automation_run.id if automation_run is not None else None,
    )
    returns = reporter.compute(as_job=True, parameters=parameters)
    if automation_run is not None:
        job = Job.fetch(
            returns["job_id"], connection=current_app.queues["reporting"].connection
        )
        record_automation_run_jobs(automation_run.id, [("report", "report", job)])
    return returns


def _run_schedule_automation(
    automation: Automation,
    automation_run: AutomationRun | None = None,
    scheduled_at: datetime | None = None,
) -> dict[str, Any]:
    from flexmeasures.data.schemas.scheduling import AssetTriggerSchema
    from flexmeasures.data.services.scheduling import (
        create_sequential_scheduling_job,
        create_simultaneous_scheduling_job,
    )

    # A retried run re-queues the jobs it was planned with, rather than whatever the automation says now.
    parameters = (
        dict(automation_run.parameters)
        if automation_run is not None
        else dict(automation.parameters)
    )
    # The scheduler and the flex config it merges in can both change between runs,
    # so record which data source this run actually computes under.
    generator = resolve_schedule_generator(
        automation.asset_id, parameters, automation.timezone, scheduled_at
    )
    if automation.generator_id != generator.id:
        automation.generator_id = generator.id
        db.session.commit()

    message = prepare_schedule_trigger_message(
        parameters, automation.asset_id, automation.timezone, scheduled_at
    )
    trigger_data = AssetTriggerSchema().load(message)
    start = trigger_data["start_of_schedule"]
    if automation_run is not None:
        # A schedule which left its start to the run time would resolve a later one on a retry,
        # so pin what this run schedules from, the first time it is dispatched.
        pin_automation_run_effective_start(automation_run.id, start=start)
    scheduler_kwargs = dict(
        start=start,
        end=start + trigger_data["duration"],
        belief_time=trigger_data.get("belief_time"),  # server time if not set
        flex_model=trigger_data["flex_model"],
        flex_context=trigger_data["flex_context"],
    )
    if trigger_data.get("resolution") is not None:
        scheduler_kwargs["resolution"] = trigger_data["resolution"]
    trigger = {"origin": "automation", "automation_id": automation.id}
    if automation_run is not None:
        trigger["automation_run_id"] = automation_run.id
    sequential = trigger_data["sequential"]
    f = (
        create_sequential_scheduling_job
        if sequential
        else create_simultaneous_scheduling_job
    )
    # A run's jobs are named after it, which is what lets a second attempt recognise the ones the first attempt queued.
    # A run dispatched outside a durable record, such as by `flexmeasures jobs run-automation`, leaves the naming to RQ.
    job_naming: dict[str, str] = {}
    device_sensors: list[Sensor] = []
    if automation_run is not None:
        if sequential:
            job_naming["job_id_prefix"] = f"automation-run-{automation_run.id}"
            # Which devices a sequential schedule computes for can be left to the asset tree,
            # so they are resolved here rather than guessed at, and handed on already resolved,
            # both so that the jobs planned are the jobs created, and so that nothing resolves them twice.
            from flexmeasures.data.services.scheduling import (
                find_scheduler_class,
                resolve_sequential_flex_model,
            )

            device_sensors = [
                entry["sensor"]
                for entry in resolve_sequential_flex_model(
                    trigger_data["asset"],
                    scheduler_kwargs,
                    find_scheduler_class(trigger_data["asset"]),
                )
            ]
        else:
            job_naming["job_id"] = f"automation-run-{automation_run.id}-schedule"
        # Say which jobs this run intends to create before any of them exists in Redis,
        # so that a second attempt can tell the jobs it already queued from the ones it still owes.
        intents = ensure_automation_run_job_intents(
            automation_run.id,
            _plan_schedule_jobs(automation_run.id, device_sensors, sequential),
        )
        already_queued = {
            intent.logical_job_key
            for intent in intents
            if reconcile_automation_job_intent(intent)
        }
    try:
        job = f(
            asset=trigger_data["asset"],
            enqueue=True,
            force_new_job_creation=trigger_data.get("force_new_job_creation", False),
            trigger=trigger,
            **job_naming,
            **scheduler_kwargs,
        )
    except Exception:
        if automation_run is not None:
            _record_jobs_queued_before_failure(automation_run)
        raise
    n_jobs = len(job.args[0]) + 1 if sequential else 1
    if automation_run is not None:
        # The jobs the creators found already in Redis were left alone (see `create_scheduling_job`),
        # so this records what this attempt queued, and leaves what an earlier one queued as it was.
        for intent in intents:
            if intent.logical_job_key not in already_queued:
                mark_automation_job_queued(
                    automation_run.id, intent.logical_job_key, intent.rq_job_id
                )
    return {"job_id": job.id, "n_jobs": n_jobs}


def _record_jobs_queued_before_failure(run: AutomationRun) -> None:
    """Mark the jobs that a failed attempt at this run did queue, so the run says what is in Redis.

    Otherwise it would report nothing queued until its next attempt finds them.
    The failure may have come from the database itself, so roll back first to get a usable session.
    """
    db.session.rollback()
    for intent in run.job_intents:
        reconcile_automation_job_intent(intent)


def _plan_schedule_jobs(
    run_id: int, device_sensors: list[Sensor], sequential: bool
) -> list[dict[str, Any]]:
    """Describe every job a schedule run intends to create, before any of them is queued.

    A sequential schedule computes one job per device, in a chain, and one job that wraps up.
    A simultaneous one computes the whole asset in a single job.
    The keys name what each job is for rather than where it ended up, so a second attempt plans the same jobs,
    which is what `ensure_automation_run_job_intents` holds it to.
    """

    def spec(logical_job_key: str, kind: str, depends_on: list[str]) -> dict[str, Any]:
        return {
            "logical_job_key": logical_job_key,
            "rq_job_id": f"automation-run-{run_id}-{logical_job_key}",
            "queue": "scheduling",
            "kind": kind,
            "depends_on": depends_on,
            # The jobs are built by the scheduling service from the trigger message, rather than from a payload recorded here.
            "payload": {},
        }

    if not sequential:
        return [spec("schedule", "schedule", [])]
    device_keys = [f"device-{sensor.id}" for sensor in device_sensors]
    # Each device is scheduled against the schedules of the devices before it, so its job waits on the previous one.
    return [
        spec(key, "schedule-device", device_keys[i - 1 : i])
        for i, key in enumerate(device_keys)
    ] + [spec("wrap-up", "schedule-wrap-up", device_keys)]
