"""Find the automation runs that failed, so that monitoring can report them."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from flask import current_app
from redis.exceptions import RedisError
from sqlalchemy import and_, delete, not_, or_, select
from sqlalchemy.orm import joinedload, selectinload

from flexmeasures.auth.policy import (
    ACCOUNT_ADMIN_ROLE,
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
from flexmeasures.data.models.user import Account, Role, User
from flexmeasures.data.services.automation_failure_explanations import (
    explain_failure,
)
from flexmeasures.data.services.automations import (
    DIRECT_RUN_OF,
    floor_to_minute,
    get_next_scheduled_run,
    max_dispatch_attempts_criterion,
    types_retrying_dispatch,
)
from flexmeasures.utils.time_utils import server_now

EXECUTION_FAILED = "execution failed"
STUCK = "stuck"
DISPATCH_FAILED = "dispatch failed"
NOT_STARTED = "jobs not started"

# Remembers, per automation, the cursor it had when the monitor reported that its runs were not dispatched (see `get_undispatched_automations`).
NOT_DISPATCHED_REPORTED_REDIS_KEY = "flexmeasures:automation-not-dispatched-reported:{}"
# A runner that stays down for longer than this is reported again, as a reminder.
NOT_DISPATCHED_REPORT_MEMORY = timedelta(days=30)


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
    def unstarted_queues(self) -> list[str]:
        """The queues of the jobs that no worker started, of the runs that failed that way, in alphabetical order."""
        return sorted(
            {
                job.queue
                for failed_run in self.failed_runs
                if failed_run.reason == NOT_STARTED
                for job in failed_run.run.job_intents
                if job.started_at is None
            }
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
    Only a scheduled run is dispatched again, until its attempts are used up (see `get_dispatchable_automation_runs`),
    so a run on demand, or one of a type that is not retried (see `types_retrying_dispatch`), has failed for good after its first attempt.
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
                AutomationRun.automation_type.in_(types_retrying_dispatch()),
                AutomationRun.attempt_count < max_dispatch_attempts_criterion(),
            )
        ),
    )


def _jobs_not_started(not_started_after: timedelta, now: datetime):
    """Return the criterion for a run whose jobs were queued more than ``not_started_after`` ago, none of which started.

    Its first job to start would have set its execution going (see `record_automation_job_started`),
    so most likely no worker listens to the queues of its jobs, or none is running at all.
    """
    return and_(
        AutomationRun.execution_state == "pending",
        AutomationRun.execution_started_at.is_(None),
        # Spelled out, as a NULL comparison would make the whole criterion NULL, and its negation in pruning, too.
        AutomationRun.first_enqueued_at.is_not(None),
        AutomationRun.first_enqueued_at <= now - not_started_after,
    )


def unalerted_failure_criterion(
    stuck_after: timedelta, now: datetime, not_started_after: timedelta
):
    """Return the criterion for a run that failed and was not reported yet, whether or not its automation is monitored.

    A run failed when its execution failed, when its execution has been running for longer than ``stuck_after``,
    when its jobs were queued more than ``not_started_after`` ago and none of them started,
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
        or_(
            execution_failed,
            stuck,
            _jobs_not_started(not_started_after, now),
            _dispatch_failed_for_good(now),
        ),
    )


def get_unalerted_failed_automation_runs(
    stuck_after: timedelta,
    now: datetime | None = None,
    not_started_after: timedelta | None = None,
) -> list[FailedAutomationRun]:
    """Return the automation runs that failed and were not reported yet, oldest first.

    A run failed when its execution failed, when its execution has been running for longer than ``stuck_after``,
    when its jobs were queued more than ``not_started_after`` ago and none of them started,
    or when its dispatch failed and will not be attempted again.
    This holds for every automation type, although only the types that record their execution can fail on it.
    Runs of an automation that opted out of monitoring are left out, and stay unreported until it opts back in.
    So are direct runs of a job, as whoever performs one sees how it goes.

    :param stuck_after:         How long a run may execute before it counts as stuck.
    :param now:                 The moment to judge by, which defaults to the server's current time.
    :param not_started_after:   How long the jobs of a run may wait for a worker, which defaults to FLEXMEASURES_MONITOR_AUTOMATIONS_NOT_STARTED_AFTER.
    """
    if now is None:
        now = server_now()
    now = now.astimezone(timezone.utc)
    if not_started_after is None:
        not_started_after = current_app.config[
            "FLEXMEASURES_MONITOR_AUTOMATIONS_NOT_STARTED_AFTER"
        ]
    runs = db.session.scalars(
        select(AutomationRun)
        .join(AutomationRun.automation)
        .where(
            Automation.monitored.is_(True),
            unalerted_failure_criterion(stuck_after, now, not_started_after),
        )
        .options(
            selectinload(AutomationRun.automation)
            .joinedload(Automation.asset)
            .joinedload(GenericAsset.owner),
            selectinload(AutomationRun.job_intents),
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
        elif (
            run.execution_state == "pending"
            and run.execution_started_at is None
            and run.first_enqueued_at is not None
            and run.first_enqueued_at <= now - not_started_after
        ):
            reason = NOT_STARTED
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


@dataclass(frozen=True)
class UndispatchedAutomation:
    """An active automation with a run that has been due for too long, while no runner dispatched it."""

    automation: Automation
    # The scheduled time of the most recent run a runner committed to (the automation's cursor).
    dispatched_through: datetime
    # The first run due after that one, which no runner dispatched.
    first_missed_at: datetime


def _not_dispatched_redis_key(automation_id: int) -> str:
    return NOT_DISPATCHED_REPORTED_REDIS_KEY.format(automation_id)


def _cursor_of(automation: Automation) -> datetime:
    """Return the automation's cursor, reading a missing one as the minute before its creation, as the runner does (see `get_due_automations`)."""
    if automation.cursor is not None:
        return automation.cursor
    return floor_to_minute(automation.created_at) - timedelta(minutes=1)


def get_undispatched_automations(
    not_dispatched_after: timedelta,
    now: datetime | None = None,
) -> list[UndispatchedAutomation]:
    """Return the active, monitored automations whose runs were not dispatched, and which were not reported yet, ordered by ID.

    Runners dispatch a run in the minute it is due, by moving the automation's cursor to it (see `claim_due_automation_run`),
    and record a run they skip on purpose (see `skip_stale_automation_runs`) by moving the cursor past it, too.
    So the first run due after the cursor has not been dispatched, and once that was more than ``not_dispatched_after`` ago,
    most likely no runner is running (`flexmeasures jobs run-automations`).
    This only reads the cursor, and leaves it to the runners to claim and catch up the runs they missed, once they are back.

    Each automation is reported once per position of its cursor (see `mark_undispatched_automations_reported`):
    as long as no runner dispatched anything for it, the runs that become due are part of the same outage.

    :param not_dispatched_after:    How long a run may be due without being dispatched.
    :param now:                     The moment to judge by, which defaults to the server's current time.
    """
    if now is None:
        now = server_now()
    now = now.astimezone(timezone.utc)
    automations = db.session.scalars(
        select(Automation)
        .where(Automation.active.is_(True), Automation.monitored.is_(True))
        .options(joinedload(Automation.asset).joinedload(GenericAsset.owner))
        .order_by(Automation.id)
    ).all()
    undispatched = []
    for automation in automations:
        cursor = _cursor_of(automation)
        # This is None for a recurrence that cannot be worked out, which no runner dispatches either, and which the runner logs every minute.
        first_missed_at = get_next_scheduled_run(automation, cursor)
        if first_missed_at is None or first_missed_at > now - not_dispatched_after:
            continue
        if _was_reported_as_undispatched(automation.id, cursor):
            continue
        undispatched.append(
            UndispatchedAutomation(
                automation=automation,
                dispatched_through=cursor,
                first_missed_at=first_missed_at,
            )
        )
    return undispatched


def _was_reported_as_undispatched(automation_id: int, cursor: datetime) -> bool:
    """Return whether the monitor reported the automation as not dispatched while it had this cursor.

    Without Redis, this cannot be known, so the automation is reported, rather than an outage go unnoticed.
    """
    try:
        reported = current_app.redis_connection.get(
            _not_dispatched_redis_key(automation_id)
        )
    except RedisError as exc:
        current_app.logger.warning(
            f"Could not look up whether automation {automation_id} was reported as not dispatched: {exc}"
        )
        return False
    if isinstance(reported, bytes):
        reported = reported.decode()
    return reported == cursor.astimezone(timezone.utc).isoformat()


def mark_undispatched_automations_reported(
    undispatched: list[UndispatchedAutomation],
) -> None:
    """Remember that these automations were reported as not dispatched, until a runner moves their cursor.

    This is kept in Redis rather than in the database, so that it needs no column of its own,
    and expires after `NOT_DISPATCHED_REPORT_MEMORY`, so that an outage which lasts longer is reported again, as a reminder.
    """
    for item in undispatched:
        try:
            current_app.redis_connection.set(
                _not_dispatched_redis_key(item.automation.id),
                item.dispatched_through.astimezone(timezone.utc).isoformat(),
                ex=int(NOT_DISPATCHED_REPORT_MEMORY.total_seconds()),
            )
        except RedisError as exc:
            current_app.logger.warning(
                f"Could not remember that automation {item.automation.id} was reported as not dispatched: {exc}"
            )


def get_subscribable_accounts(user: User) -> list[Account]:
    """Return the accounts whose automations the user may subscribe to, ordered by name.

    That is always the user's own account, and, for a user with the consultant role, every client account of it.
    """
    accounts = [user.account]
    if user.has_role(CONSULTANT_ROLE):
        accounts.extend(user.account.get_all_client_accounts())
    return sorted(accounts, key=lambda account: account.name)


def get_monitored_account_ids(user: User) -> set[int]:
    """Return the IDs of the accounts the user explicitly subscribed to (a `subscribed` row)."""
    return set(
        db.session.scalars(
            select(AutomationMonitoring.account_id).where(
                AutomationMonitoring.user_id == user.id,
                AutomationMonitoring.subscribed.is_(True),
            )
        )
    )


def get_account_choices(user: User) -> dict[int, bool]:
    """Return the user's explicit choices per account: account ID -> subscribed."""
    return dict(
        db.session.execute(
            select(
                AutomationMonitoring.account_id, AutomationMonitoring.subscribed
            ).where(AutomationMonitoring.user_id == user.id)
        ).all()
    )


def is_subscribed_by_default(user: User, account: Account) -> bool:
    """Return whether the user is subscribed to the account when they have no explicit choice for it.

    That follows the role, not the upgrade date: account admins are subscribed to their own account,
    and consultants to each client account of theirs. Other users are subscribed to nothing.
    """
    if account.id == user.account_id:
        return user.has_role(ACCOUNT_ADMIN_ROLE)
    return user.has_role(CONSULTANT_ROLE)


def get_effective_monitored_account_ids(
    user: User,
    choices: dict[int, bool] | None = None,
    subscribable_accounts: list[Account] | None = None,
) -> set[int]:
    """Return the IDs of the accounts whose automations the user is emailed about.

    That is each subscribable account (see `get_subscribable_accounts`) the user did not explicitly
    unsubscribe from, plus each they explicitly subscribed to; without a choice, the role decides
    (see `is_subscribed_by_default`). A stored choice outlives the right it rests on: a user who is
    moved to another account keeps the choices about the account they left, which count again once
    they may monitor it again. Until then they take no effect, so the monitor checks them against the user's current
    authorisation at send time, rather than relying on every write path that can change a role or
    an account to prune the table.

    :param choices:               The user's explicit choices, if already fetched (see `get_account_choices`).
    :param subscribable_accounts: The accounts the user may monitor, if already resolved (see `get_subscribable_accounts`).
    """
    if choices is None:
        choices = get_account_choices(user)
    if subscribable_accounts is None:
        subscribable_accounts = get_subscribable_accounts(user)
    return {
        account.id
        for account in subscribable_accounts
        if choices.get(account.id, is_subscribed_by_default(user, account))
    }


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

    That is each account the user may subscribe to, ticked as the user's choice or the role's default
    says (see `get_effective_monitored_account_ids`), and each explicit subscription that no longer
    takes effect, which the dialogue shows ticked and disabled, with a warning: the user cannot add
    such an account until they may monitor it again.
    """
    subscribable_accounts = get_subscribable_accounts(user)
    choices = get_account_choices(user)
    rows = [
        NotificationSubscription(
            account=account,
            subscribed=choices.get(account.id, is_subscribed_by_default(user, account)),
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
    """Return the accounts the user explicitly subscribed to and may no longer monitor, ordered by name."""
    subscribable_ids = {account.id for account in get_subscribable_accounts(user)}
    stale_ids = get_monitored_account_ids(user) - subscribable_ids
    if not stale_ids:
        return []
    return sorted(
        db.session.scalars(select(Account).where(Account.id.in_(stale_ids))),
        key=lambda account: account.name,
    )


def set_monitored_accounts(user: User, account_ids: list[int]) -> None:
    """Record the user's choice for exactly the given accounts: subscribed to those, unsubscribed from the rest.

    Only a choice that differs from the role's default (see `is_subscribed_by_default`) is stored, as a row;
    a box left as the role sets it stores nothing, so that it keeps following the role: an account admin
    who saved the dialogue and later loses the role stops hearing about their own account, and a user who
    saved it and later becomes an account admin or consultant starts hearing about the accounts that role brings.
    An untick of a box the role ticks is stored, and sticks.

    Only subscribable accounts (see `get_subscribable_accounts`) may be chosen.
    Choices about accounts the user may no longer monitor are left alone:
    they take no effect until the right is back (see `get_effective_monitored_account_ids`),
    and are replaced once the user may monitor the account again and saves the dialogue.
    The changes are flushed, not committed: the caller commits, so that one user action is one transaction.
    """
    subscribable_accounts = get_subscribable_accounts(user)
    subscribable_ids = {account.id for account in subscribable_accounts}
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
    chosen_ids = set(account_ids)
    for account in sorted(subscribable_accounts, key=lambda account: account.id):
        subscribed = account.id in chosen_ids
        if subscribed != is_subscribed_by_default(user, account):
            db.session.add(
                AutomationMonitoring(
                    user_id=user.id, account_id=account.id, subscribed=subscribed
                )
            )
    db.session.flush()


def select_failures_users_can_act_on(
    failures: list[AutomationFailures],
) -> list[AutomationFailures]:
    """Leave out the failed runs that only the host can do something about, and the automations that have no others.

    A user can act on a run that failed on an error we can explain to them (see `explain_failure`).
    A run that is stuck, or whose jobs no worker started, is up to the host, whatever error it recorded before.
    """
    actionable = []
    for failure in failures:
        failed_runs = [
            failed_run
            for failed_run in failure.failed_runs
            if failed_run.reason in (EXECUTION_FAILED, DISPATCH_FAILED)
            and explain_failure(failed_run.run) is not None
        ]
        if failed_runs:
            actionable.append(
                AutomationFailures(
                    automation=failure.automation, failed_runs=failed_runs
                )
            )
    return actionable


def get_users_to_notify(
    failures: list[AutomationFailures],
) -> list[tuple[User, list[AutomationFailures]]]:
    """Return who should hear about which failed automations, in a digest of their own.

    Those are the users emailed about each asset's organisation (see `get_effective_monitored_account_ids`),
    as long as they are active, have an email address and may read the automation.
    A digest holds the failures of the organisations the user is emailed about, which the ACL then
    narrows down to the automations they may read, so a consultant who unsubscribed from one client
    organisation does not hear about its failures, nor about those of their own organisation unless
    they are subscribed to it. Automations on public assets have no organisation, so only the host
    hears about them.

    :param failures:    The failed runs, collapsed per automation.
    :returns:           Each user to notify, ordered by ID, with the failures that user is emailed about and may read, in the given order.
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
        .where(
            User.active.is_(True),
            # In SQL, this also leaves out users whose email is NULL.
            User.email != "",
            # Users of the failed organisations' own, and consultants, whose client organisations may be among them.
            or_(
                User.account_id.in_(account_ids),
                User.flexmeasures_roles.any(Role.name == CONSULTANT_ROLE),
            ),
        )
        .options(joinedload(User.account), selectinload(User.flexmeasures_roles))
        .order_by(User.id)
    ).all()
    if not users:
        return []
    # All explicit choices of the candidate users in one query, and the subscribable accounts with their
    # role-based defaults resolved once per (account, roles) combination — the roles are part of what the
    # answer depends on, so part of the key — so that this function does not run a query per user.
    choices_by_user: dict[int, dict[int, bool]] = defaultdict(dict)
    for user_id, account_id, subscribed in db.session.execute(
        select(
            AutomationMonitoring.user_id,
            AutomationMonitoring.account_id,
            AutomationMonitoring.subscribed,
        ).where(AutomationMonitoring.user_id.in_([user.id for user in users]))
    ):
        choices_by_user[user_id][account_id] = subscribed
    subscribable_by_key: dict[tuple[int, bool, bool], dict[int, bool]] = {}

    def get_effective_ids(user: User) -> set[int]:
        is_consultant = user.has_role(CONSULTANT_ROLE)
        is_account_admin = user.has_role(ACCOUNT_ADMIN_ROLE)
        key = (user.account_id, is_consultant, is_account_admin)
        if key not in subscribable_by_key:
            accounts = [user.account]
            if is_consultant:
                accounts.extend(user.account.get_all_client_accounts())
            subscribable_by_key[key] = {
                account.id: (
                    is_account_admin if account.id == user.account_id else is_consultant
                )
                for account in accounts
            }
        subscribable_defaults = subscribable_by_key[key]
        choices = choices_by_user[user.id]
        return {
            account_id
            for account_id, default in subscribable_defaults.items()
            if choices.get(account_id, default)
        }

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
