"""Find the automation runs that failed, so that monitoring can report them.

Also find the runs skipped because an automation they wait for failed in another organisation, or on a public asset,
whose failure is otherwise only reported to that organisation, or to the host.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import Integer, and_, column, func, not_, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import aliased, selectinload

from flexmeasures.auth.policy import (
    ACCOUNT_ADMIN_ROLE,
    CONSULTANT_ROLE,
    user_has_scoped_permission,
)
from flexmeasures.data import db
from flexmeasures.data.models.automations import (
    Automation,
    AutomationRun,
    AutomationRunJob,
)
from flexmeasures.data.models.generic_assets import GenericAsset
from flexmeasures.data.models.user import Role, User
from flexmeasures.data.services.automations import (
    AUTOMATION_RUN_RETRIED_TYPES,
    DIRECT_RUN_OF,
    FAILED_UPSTREAMS_ELSEWHERE,
    UPSTREAM_RUN_FAILED,
    max_dispatch_attempts_criterion,
)
from flexmeasures.utils.time_utils import server_now

EXECUTION_FAILED = "execution failed"
STUCK = "stuck"
DISPATCH_FAILED = "dispatch failed"


@dataclass(frozen=True)
class FailedAutomationRun:
    """An automation run that failed, with the way it failed."""

    run: AutomationRun
    reason: str


@dataclass
class AutomationFailures:
    """The failed runs of one automation, collapsed into what a digest says about them."""

    automation: Automation
    failed_runs: list[FailedAutomationRun] = field(default_factory=list)

    @property
    def reason_counts(self) -> Counter:
        """How many runs failed in each way."""
        return Counter(failed_run.reason for failed_run in self.failed_runs)

    @property
    def first_run(self) -> AutomationRun:
        """The failed run that was due first."""
        return min(
            (failed_run.run for failed_run in self.failed_runs),
            key=lambda run: (run.scheduled_at, run.id),
        )

    @property
    def runs_failed_while_unmonitored(self) -> list[AutomationRun]:
        """The failed runs that were due before monitoring was last switched back on.

        Had the automation been monitored then, an earlier digest would have reported them.
        """
        resumed_at = self.automation.monitoring_resumed_at
        if resumed_at is None:
            return []
        return [
            failed_run.run
            for failed_run in self.failed_runs
            if failed_run.run.scheduled_at < resumed_at
        ]

    @property
    def last_run(self) -> AutomationRun:
        """The failed run that was due most recently."""
        return max(
            (failed_run.run for failed_run in self.failed_runs),
            key=lambda run: (run.scheduled_at, run.id),
        )

    @property
    def last_error(self) -> str | None:
        """The error of the most recent failed run that recorded one, if any did."""
        runs_with_an_error = [
            failed_run.run
            for failed_run in self.failed_runs
            if failed_run.run.last_error_type or failed_run.run.last_error_message
        ]
        if not runs_with_an_error:
            return None
        run = max(runs_with_an_error, key=lambda run: (run.scheduled_at, run.id))
        return ": ".join(
            part for part in (run.last_error_type, run.last_error_message) if part
        )


def _dispatch_failed_for_good(now: datetime):
    """Return the criterion for a run whose dispatch did not finish and will not be attempted again.

    No runner may hold a live claim on it, or it is still being dispatched.
    A run waiting for the runs of other automations has not been dispatched yet, so it has not failed.
    Only a scheduled forecast or schedule run is dispatched again, until its attempts are used up (see `get_dispatchable_automation_runs`),
    so any other run has failed for good after its first attempt.
    """
    return and_(
        AutomationRun.dispatch_completed_at.is_(None),
        AutomationRun.dispatch_state != "waiting",
        or_(
            AutomationRun.claim_owner.is_(None),
            AutomationRun.claim_expires_at.is_(None),
            AutomationRun.claim_expires_at <= now,
        ),
        not_(
            and_(
                AutomationRun.trigger == "schedule",
                AutomationRun.automation_type.in_(AUTOMATION_RUN_RETRIED_TYPES),
                AutomationRun.attempt_count < max_dispatch_attempts_criterion(),
            )
        ),
    )


def unalerted_failure_criterion(stuck_after: timedelta, now: datetime):
    """Return the criterion for a run that failed and was not reported yet, whether or not its automation is monitored.

    A run failed when its execution failed, when its execution has been running for longer than ``stuck_after``,
    or when its dispatch failed and will not be attempted again.
    Pruning old runs (see `flexmeasures.data.services.automation_pruning`) uses it too, so that no failure is deleted before the monitor reported it.
    A direct run of a job is never reported, as whoever performs it sees how it goes (see `direct_run_of_automation_job`),
    so it is left out here, and pruned like any other run.
    """
    execution_failed = AutomationRun.execution_state == "failed"
    stuck = and_(
        AutomationRun.execution_state == "running",
        AutomationRun.execution_started_at <= now - stuck_after,
        # A run whose failed jobs wait to be retried is not stuck, and is reported once its retries end, if they do not make up for the failure.
        # Only a runner queues a retry, though, so a retry that has been due for longer than ``stuck_after`` means no runner came, and the run is stuck after all.
        not_(
            AutomationRun.job_intents.any(
                and_(
                    AutomationRunJob.status == "failed",
                    AutomationRunJob.retry_due_at > now - stuck_after,
                )
            )
        ),
    )
    return and_(
        AutomationRun.alerted_at.is_(None),
        ~AutomationRun.plan.has_key(DIRECT_RUN_OF),
        or_(execution_failed, stuck, _dispatch_failed_for_good(now)),
    )


def get_unalerted_failed_automation_runs(
    stuck_after: timedelta,
    now: datetime | None = None,
) -> list[FailedAutomationRun]:
    """Return the automation runs that failed and were not reported yet, oldest first.

    A run failed when its execution failed, when its execution has been running for longer than ``stuck_after``,
    or when its dispatch failed and will not be attempted again.
    This holds for every automation type, although only the types that record their execution can fail on it.
    Runs of an automation that opted out of monitoring are left out, and stay unreported until it opts back in.
    So are direct runs of a job, as whoever performs one sees how it goes.

    :param stuck_after: How long a run may execute before it counts as stuck.
    :param now:         The moment to judge by, which defaults to the server's current time.
    """
    if now is None:
        now = server_now()
    now = now.astimezone(timezone.utc)
    runs = db.session.scalars(
        select(AutomationRun)
        .join(AutomationRun.automation)
        .where(
            Automation.monitored.is_(True),
            unalerted_failure_criterion(stuck_after, now),
        )
        .options(
            selectinload(AutomationRun.automation)
            .joinedload(Automation.asset)
            .joinedload(GenericAsset.owner)
        )
        .order_by(
            AutomationRun.automation_id, AutomationRun.scheduled_at, AutomationRun.id
        )
    ).all()
    failed_runs = []
    for run in runs:
        if run.execution_state == "failed":
            reason = EXECUTION_FAILED
        elif (
            run.execution_state == "running"
            and run.execution_started_at <= now - stuck_after
        ):
            reason = STUCK
        else:
            reason = DISPATCH_FAILED
        failed_runs.append(FailedAutomationRun(run=run, reason=reason))
    return failed_runs


def group_failed_runs_by_automation(
    failed_runs: list[FailedAutomationRun],
) -> list[AutomationFailures]:
    """Collapse failed runs per automation, keeping the order in which the automations first appear."""
    failures: dict[int, AutomationFailures] = {}
    for failed_run in failed_runs:
        automation = failed_run.run.automation
        failures.setdefault(automation.id, AutomationFailures(automation=automation))
        failures[automation.id].failed_runs.append(failed_run)
    return list(failures.values())


def get_users_to_notify(
    failures: list[AutomationFailures],
    skips: list[AutomationSkips] = (),
) -> list[tuple[User, list[AutomationFailures], list[AutomationSkips]]]:
    """Return who should hear about which failed and skipped automations, in a digest of their own.

    Those are the account admins of each asset's organisation and the consultants of its consultancy organisation,
    as long as they are active, have an email address and may read the automation.
    Automations on public assets have no organisation, so only the host hears about them.

    :param failures:    The failed runs, collapsed per automation.
    :param skips:       The runs skipped because of another organisation's automation, collapsed per automation.
    :returns:           Each user to notify, ordered by ID, with the failures and skips that user may read, in the given order.
    """
    automations = [item.automation for item in (*failures, *skips)]
    owners = {
        automation.asset.owner
        for automation in automations
        if automation.asset.owner is not None
    }
    admin_account_ids = {owner.id for owner in owners}
    consultancy_account_ids = {
        ancestor.id
        for owner in owners
        for ancestor in owner.get_consultancy_ancestors()
    }
    if not admin_account_ids:
        return []
    users = db.session.scalars(
        select(User)
        .join(User.roles)
        .where(
            User.active.is_(True),
            # In SQL, this also leaves out users whose email is NULL.
            User.email != "",
            or_(
                and_(
                    User.account_id.in_(admin_account_ids),
                    Role.name == ACCOUNT_ADMIN_ROLE,
                ),
                and_(
                    User.account_id.in_(consultancy_account_ids),
                    Role.name == CONSULTANT_ROLE,
                ),
            ),
        )
        .distinct()
        .order_by(User.id)
    ).all()

    def may_read(user: User, automation: Automation) -> bool:
        # The roles above bring these users to the right organisations, and the ACL decides which automations they see there.
        return automation.asset.owner is not None and user_has_scoped_permission(
            user, "read", automation.__acl__()["read"]
        )

    users_to_notify = []
    for user in users:
        readable_failures = [
            failure for failure in failures if may_read(user, failure.automation)
        ]
        readable_skips = [skip for skip in skips if may_read(user, skip.automation)]
        if readable_failures or readable_skips:
            users_to_notify.append((user, readable_failures, readable_skips))
    return users_to_notify


@dataclass(frozen=True)
class SkippedAutomationRun:
    """A run skipped because a run it waits for failed in another organisation, or on a public asset.

    Within its own organisation, it is the first run skipped along that chain.
    The runs of its organisation skipped because of it come along, as they are not reported on their own.
    """

    run: AutomationRun
    # The failed runs across the organisation's border that the run was skipped for.
    upstream_runs: list[AutomationRun]
    skipped_after: list[AutomationRun]


@dataclass
class AutomationSkips:
    """The skipped runs of one automation, collapsed into what a digest says about them."""

    automation: Automation
    skipped_runs: list[SkippedAutomationRun] = field(default_factory=list)

    @property
    def first_run(self) -> AutomationRun:
        """The skipped run that was due first."""
        return min(
            (skipped_run.run for skipped_run in self.skipped_runs),
            key=lambda run: (run.scheduled_at, run.id),
        )

    @property
    def last_skipped_run(self) -> SkippedAutomationRun:
        """The skipped run that was due most recently."""
        return max(
            self.skipped_runs,
            key=lambda skipped_run: (skipped_run.run.scheduled_at, skipped_run.run.id),
        )

    @property
    def runs(self) -> list[AutomationRun]:
        """The skipped runs, along with the runs skipped because of them, which a digest reports at once."""
        return [
            run
            for skipped_run in self.skipped_runs
            for run in (skipped_run.run, *skipped_run.skipped_after)
        ]


def _skipped_for_another_organisation():
    """Return the criterion for a skipped run that waits for a failed run in another organisation, or on a public asset.

    Only the upstream runs whose failure the run does not allow for count, as only those are why it was skipped.
    An upstream automation that was passed over, rather than failing, does not count:
    within one organisation, that is not reported either.
    The skipped run's asset must belong to an organisation, as nobody but the host hears about a public asset.
    A run records these upstream automations when it is skipped (see `_failed_upstreams_elsewhere`),
    so that the skip is still found once they are deleted;
    for a run skipped before that was recorded, they are looked up.
    """
    return and_(
        AutomationRun.execution_state == "skipped",
        AutomationRun.last_error_type == UPSTREAM_RUN_FAILED,
        GenericAsset.account_id.is_not(None),
        or_(
            AutomationRun.plan.has_key(FAILED_UPSTREAMS_ELSEWHERE),
            _looked_up_failed_upstream_elsewhere(),
        ),
    )


def _looked_up_failed_upstream_elsewhere():
    """Return the criterion for a skipped run that waits for a failed run of an existing automation in another organisation, or on a public asset."""
    upstream = func.jsonb_array_elements(
        AutomationRun.plan["upstream-runs"]
    ).table_valued(column("value", JSONB))
    upstream_automation = aliased(Automation)
    upstream_asset = aliased(GenericAsset)
    return (
        select(upstream_automation.id)
        .select_from(upstream)
        .join(
            upstream_automation,
            upstream_automation.id
            == upstream.c.value["automation"].astext.cast(Integer),
        )
        .join(upstream_asset, upstream_asset.id == upstream_automation.asset_id)
        .where(
            upstream.c.value["state"].astext == "failed",
            upstream.c.value["allow-failure"].as_boolean().is_not(True),
            upstream_asset.account_id.is_distinct_from(GenericAsset.account_id),
        )
        .correlate(AutomationRun, GenericAsset)
        .exists()
    )


def _failed_upstream_runs_across_organisations(
    run: AutomationRun,
) -> list[AutomationRun]:
    """Return the failed runs in another organisation, or on a public asset, that the run was skipped for (see `_skipped_for_another_organisation`)."""
    upstream_runs = []
    for upstream in (run.plan or {}).get("upstream-runs", []):
        if upstream["state"] != "failed" or upstream["allow-failure"]:
            continue
        upstream_run = (
            db.session.get(AutomationRun, upstream["run"])
            if upstream["run"] is not None
            else None
        )
        if (
            upstream_run is not None
            and upstream_run.automation.asset.account_id
            != run.automation.asset.account_id
        ):
            upstream_runs.append(upstream_run)
    return upstream_runs


def _runs_skipped_after_each(
    runs: list[AutomationRun],
) -> dict[int, list[AutomationRun]]:
    """Return, for each of these runs, the unreported runs of its organisation that were skipped because of it, all the way down its chains.

    The chains of all runs are walked at once, a level at a time, so that the number of queries grows with the length of the chains,
    not with the number of runs.
    A run of another organisation skipped along the way is reported to that organisation in its own right,
    so the chain is not followed past it.
    Runs of an automation that opted out of monitoring are left out, but the runs skipped because of them are still found.
    """
    account_ids = {run.id: run.automation.asset.account_id for run in runs}
    # The runs skipped because of each run, within its organisation.
    skipped_because_of: dict[int, list[AutomationRun]] = defaultdict(list)
    level = list(runs)
    while level:
        level_ids = {run.id for run in level}
        candidates = db.session.scalars(
            select(AutomationRun)
            .join(AutomationRun.automation)
            .join(Automation.asset)
            .where(
                AutomationRun.alerted_at.is_(None),
                AutomationRun.execution_state == "skipped",
                AutomationRun.last_error_type == UPSTREAM_RUN_FAILED,
                or_(
                    *(
                        and_(
                            # Waiting for this run, without allowing for its failure.
                            AutomationRun.plan["upstream-runs"].contains(
                                [{"run": run.id, "allow-failure": False}]
                            ),
                            GenericAsset.account_id == account_ids[run.id],
                        )
                        for run in level
                    )
                ),
            )
            .order_by(AutomationRun.id)
        ).all()
        level = []
        for candidate in candidates:
            account_id = candidate.automation.asset.account_id
            for upstream in candidate.plan["upstream-runs"]:
                if (
                    upstream["run"] in level_ids
                    and upstream["allow-failure"] is False
                    and account_ids[upstream["run"]] == account_id
                ):
                    skipped_because_of[upstream["run"]].append(candidate)
            if candidate.id not in account_ids:
                account_ids[candidate.id] = account_id
                level.append(candidate)
    found_for_each = {}
    for run in runs:
        found: dict[int, AutomationRun] = {}
        to_visit = [run.id]
        while to_visit:
            for skipped in skipped_because_of[to_visit.pop()]:
                if skipped.id not in found:
                    found[skipped.id] = skipped
                    to_visit.append(skipped.id)
        found_for_each[run.id] = sorted(
            (skipped for skipped in found.values() if skipped.automation.monitored),
            key=lambda skipped: (
                skipped.automation_id,
                skipped.scheduled_at,
                skipped.id,
            ),
        )
    return found_for_each


def get_unreported_cross_organisation_skips() -> list[SkippedAutomationRun]:
    """Return the runs skipped because a run they wait for failed in another organisation, or on a public asset, and not reported yet.

    The failed run is reported to its own organisation (or, on a public asset, to the host),
    so the organisation of the skipped run would otherwise not hear about it.
    Only the first skipped run of each organisation along a chain is returned,
    with the runs of its organisation skipped because of it, which a skip within one organisation does not get reported for.
    Runs of an automation that opted out of monitoring are left out, as their failures are.
    """
    runs = db.session.scalars(
        select(AutomationRun)
        .join(AutomationRun.automation)
        .join(Automation.asset)
        .where(
            Automation.monitored.is_(True),
            AutomationRun.alerted_at.is_(None),
            _skipped_for_another_organisation(),
        )
        .options(
            selectinload(AutomationRun.automation)
            .joinedload(Automation.asset)
            .joinedload(GenericAsset.owner)
        )
        .order_by(
            AutomationRun.automation_id, AutomationRun.scheduled_at, AutomationRun.id
        )
    ).all()
    skipped_after = _runs_skipped_after_each(runs)
    # A run that also waits, within its organisation, for another reported run, is listed under that one.
    listed_under_another = {
        listed.id for listed_runs in skipped_after.values() for listed in listed_runs
    }
    return [
        SkippedAutomationRun(
            run=run,
            upstream_runs=_failed_upstream_runs_across_organisations(run),
            skipped_after=skipped_after[run.id],
        )
        for run in runs
        if run.id not in listed_under_another
    ]


def group_skipped_runs_by_automation(
    skipped_runs: list[SkippedAutomationRun],
) -> list[AutomationSkips]:
    """Collapse skipped runs per automation, keeping the order in which the automations first appear."""
    skips: dict[int, AutomationSkips] = {}
    for skipped_run in skipped_runs:
        automation = skipped_run.run.automation
        skips.setdefault(automation.id, AutomationSkips(automation=automation))
        skips[automation.id].skipped_runs.append(skipped_run)
    return list(skips.values())
