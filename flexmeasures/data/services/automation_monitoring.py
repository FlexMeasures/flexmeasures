"""Find the automation runs that failed, so that monitoring can report them."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, delete, not_, or_, select
from sqlalchemy.orm import joinedload, selectinload

from flexmeasures.auth.policy import (
    CONSULTANT_ROLE,
    user_has_scoped_permission,
)
from flexmeasures.data import db
from flexmeasures.data.models.automations import (
    Automation,
    AutomationMonitoring,
    AutomationRun,
    AutomationRunJob,
)
from flexmeasures.data.models.generic_assets import GenericAsset
from flexmeasures.data.models.user import Account, User
from flexmeasures.data.services.automations import (
    AUTOMATION_RUN_RETRIED_TYPES,
    DIRECT_RUN_OF,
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


def get_subscribable_accounts(user: User) -> list[Account]:
    """Return the accounts whose automations the user may subscribe to, ordered by name.

    That is always the user's own account, and, for a user with the consultant role, every client account of it.
    """
    accounts = [user.account]
    if user.has_role(CONSULTANT_ROLE):
        accounts.extend(user.account.get_all_client_accounts())
    return sorted(accounts, key=lambda account: account.name)


def get_monitored_account_ids(user: User) -> set[int]:
    """Return the IDs of the accounts whose automations the user subscribes to."""
    return set(
        db.session.scalars(
            select(AutomationMonitoring.account_id).where(
                AutomationMonitoring.user_id == user.id
            )
        )
    )


def get_effective_monitored_account_ids(
    user: User,
    monitored_account_ids: set[int] | None = None,
    subscribable_account_ids: set[int] | None = None,
) -> set[int]:
    """Return the IDs of the accounts whose automations the user subscribes to and may still monitor.

    A subscription outlives the right it rests on: a consultant who loses the consultant role keeps their client subscriptions,
    which count again once the role is back, and a user who is moved to another account keeps the subscriptions of the account they left.
    Until then they take no effect, so the monitor checks them against the user's current authorisation at send time,
    rather than relying on every write path that can change a role or an account to prune the table.

    :param monitored_account_ids:   The user's subscriptions, if already fetched (see `get_monitored_account_ids`).
    :param subscribable_account_ids: The accounts the user may monitor, if already resolved (see `get_subscribable_accounts`).
    """
    if monitored_account_ids is None:
        monitored_account_ids = get_monitored_account_ids(user)
    if subscribable_account_ids is None:
        subscribable_account_ids = {
            account.id for account in get_subscribable_accounts(user)
        }
    return monitored_account_ids & subscribable_account_ids


@dataclass(frozen=True)
class NotificationSubscription:
    """One row of the notifications dialogue.

    That is an account the user may subscribe to, or a subscription they can no longer use, which is shown so that they can see it and know why no mail arrives.
    """

    account: Account
    subscribed: bool
    effective: bool


def get_notification_subscriptions(user: User) -> list[NotificationSubscription]:
    """Return the rows of the notifications dialogue, ordered by the account's name.

    That is each account the user may subscribe to, and each subscription that no longer takes effect (see `get_effective_monitored_account_ids`),
    which the dialogue shows ticked and disabled, with a warning: the user cannot add such an account until they may monitor it again.
    """
    subscribable_accounts = get_subscribable_accounts(user)
    monitored_account_ids = get_monitored_account_ids(user)
    rows = [
        NotificationSubscription(
            account=account,
            subscribed=account.id in monitored_account_ids,
            effective=True,
        )
        for account in subscribable_accounts
    ]
    rows.extend(
        NotificationSubscription(account=account, subscribed=True, effective=False)
        for account in get_stale_subscription_accounts(user)
    )
    return sorted(rows, key=lambda row: row.account.name)


def get_stale_subscription_accounts(user: User) -> list[Account]:
    """Return the accounts the user subscribed to and may no longer monitor, ordered by name."""
    subscribable_ids = {account.id for account in get_subscribable_accounts(user)}
    stale_ids = get_monitored_account_ids(user) - subscribable_ids
    if not stale_ids:
        return []
    return sorted(
        db.session.scalars(select(Account).where(Account.id.in_(stale_ids))),
        key=lambda account: account.name,
    )


def set_monitored_accounts(user: User, account_ids: list[int]) -> None:
    """Subscribe the user to the automations of exactly the given accounts.

    Only subscribable accounts (see `get_subscribable_accounts`) may be monitored.
    Subscriptions to accounts the user may no longer monitor are left alone:
    they take no effect until the right is back (see `get_effective_monitored_account_ids`),
    and are removed once the user may monitor the account again and unticks it.
    The changes are flushed, not committed: the caller commits, so that one user action is one transaction.
    """
    subscribable_ids = {account.id for account in get_subscribable_accounts(user)}
    invalid_ids = sorted(set(account_ids) - subscribable_ids)
    if invalid_ids:
        raise ValueError(
            f"User {user.id} may not monitor account(s) {invalid_ids}: "
            "only their own account and, as a consultant, its client accounts."
        )
    db.session.execute(
        delete(AutomationMonitoring).where(
            AutomationMonitoring.user_id == user.id,
            AutomationMonitoring.account_id.in_(subscribable_ids),
        )
    )
    for account_id in sorted(set(account_ids)):
        db.session.add(AutomationMonitoring(user_id=user.id, account_id=account_id))
    db.session.flush()


def get_users_to_notify(
    failures: list[AutomationFailures],
) -> list[tuple[User, list[AutomationFailures]]]:
    """Return who should hear about which failed automations, in a digest of their own.

    Those are the users subscribed to each asset's organisation (see `AutomationMonitoring`),
    as long as they are active, have an email address and may still monitor that organisation (see `get_effective_monitored_account_ids`).
    A digest holds the failures of the organisations the user subscribed to, which the ACL then narrows down to the automations they may read,
    so a consultant who subscribes to one client organisation does not hear about the failures of another, nor about those of their own organisation.
    Automations on public assets have no organisation, so only the host hears about them.

    :param failures:    The failed runs, collapsed per automation.
    :returns:           Each user to notify, ordered by ID, with the failures that user subscribed to and may read, in the given order.
    """
    owners = {
        failure.automation.asset.owner
        for failure in failures
        if failure.automation.asset.owner is not None
    }
    account_ids = {owner.id for owner in owners}
    if not account_ids:
        return []
    users = db.session.scalars(
        select(User)
        .join(AutomationMonitoring, AutomationMonitoring.user_id == User.id)
        .where(
            User.active.is_(True),
            # In SQL, this also leaves out users whose email is NULL.
            User.email != "",
            AutomationMonitoring.account_id.in_(account_ids),
        )
        .options(joinedload(User.account), selectinload(User.flexmeasures_roles))
        .distinct()
        .order_by(User.id)
    ).all()
    if not users:
        return []
    # All subscriptions of the candidate users in one query, and the subscribable accounts resolved once per
    # (account, consultant role) pair — the role is part of what the answer depends on, so part of the key —
    # so that this function does not run a query per user.
    monitored_by_user: dict[int, set[int]] = defaultdict(set)
    for user_id, monitored_account_id in db.session.execute(
        select(AutomationMonitoring.user_id, AutomationMonitoring.account_id).where(
            AutomationMonitoring.user_id.in_([user.id for user in users])
        )
    ):
        monitored_by_user[user_id].add(monitored_account_id)
    subscribable_ids_by_key: dict[tuple[int, bool], set[int]] = {}

    def get_effective_ids(user: User) -> set[int]:
        is_consultant = user.has_role(CONSULTANT_ROLE)
        key = (user.account_id, is_consultant)
        if key not in subscribable_ids_by_key:
            accounts = [user.account]
            if is_consultant:
                accounts.extend(user.account.get_all_client_accounts())
            subscribable_ids_by_key[key] = {account.id for account in accounts}
        return get_effective_monitored_account_ids(
            user, monitored_by_user[user.id], subscribable_ids_by_key[key]
        )

    users_to_notify = []
    for user in users:
        # The subscriptions decide which organisations the user hears about, as far as the user's current roles and account allow,
        # and the ACL narrows that down to the automations they may read.
        monitored_account_ids = get_effective_ids(user)
        readable_failures = [
            failure
            for failure in failures
            if failure.automation.asset.owner is not None
            and failure.automation.asset.account_id in monitored_account_ids
            and user_has_scoped_permission(
                user, "read", failure.automation.__acl__()["read"]
            )
        ]
        if readable_failures:
            users_to_notify.append((user, readable_failures))
    return users_to_notify
