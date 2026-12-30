"""Find the automation runs that failed, so that monitoring can report them.

Also find the runs skipped because an automation they wait for failed in another organisation, or on a public asset,
whose failure is otherwise only reported to that organisation, or to the host.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import Integer, and_, column, delete, func, not_, or_, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import aliased, joinedload, selectinload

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
from flexmeasures.data.services.automations import (
    AUTOMATION_RUN_RETRIED_TYPES,
    DIRECT_RUN_OF,
    FAILED_UPSTREAMS_ELSEWHERE,
    SKIPPED_UPSTREAMS_AFTER_FAILURES_ELSEWHERE,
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


def get_users_to_notify(
    failures: list[AutomationFailures],
    skips: list[AutomationSkips] = (),
) -> list[tuple[User, list[AutomationFailures], list[AutomationSkips]]]:
    """Return who should hear about which failed and skipped automations, in a digest of their own.

    Those are the users emailed about each asset's organisation (see `get_effective_monitored_account_ids`),
    as long as they are active, have an email address and may read the automation.
    A digest holds the failures and skips of the organisations the user is emailed about, which the ACL then
    narrows down to the automations they may read, so a consultant who unsubscribed from one client
    organisation does not hear about its failures, nor about those of their own organisation unless
    they are subscribed to it. Automations on public assets have no organisation, so only the host
    hears about them.

    :param failures:    The failed runs, collapsed per automation.
    :param skips:       The runs skipped because of another organisation's automation, collapsed per automation.
    :returns:           Each user to notify, ordered by ID, with the failures and skips that user is emailed about and may read, in the given order.
    """
    automations = [item.automation for item in (*failures, *skips)]
    owners = {
        automation.asset.owner
        for automation in automations
        if automation.asset.owner is not None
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

        def is_emailed_about(automation: Automation) -> bool:
            return (
                automation.asset.owner is not None
                and automation.asset.account_id in monitored_account_ids
                and user_has_scoped_permission(
                    user, "read", automation.__acl__()["read"]
                )
            )

        readable_failures = [
            failure for failure in failures if is_emailed_about(failure.automation)
        ]
        readable_skips = [skip for skip in skips if is_emailed_about(skip.automation)]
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
    # The failed runs across the organisation's border that the run was skipped for,
    # or the skipped runs of its organisation it was skipped for, when those are not reported along with it.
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
    A run skipped after a run of its own organisation that was skipped for such a failure counts, too (see `_skipped_upstreams_after_failures_elsewhere`),
    so that it is still reported when that run's automation is not monitored, or was reported before.
    """
    return and_(
        AutomationRun.execution_state == "skipped",
        AutomationRun.last_error_type == UPSTREAM_RUN_FAILED,
        GenericAsset.account_id.is_not(None),
        or_(
            _recorded_skip_after_failure_elsewhere(),
            _looked_up_failed_upstream_elsewhere(),
        ),
    )


def _recorded_skip_after_failure_elsewhere():
    """Return the criterion for a skipped run that recorded a failure in another organisation, or on a public asset, as why it was skipped (see `_skip_automation_run`)."""
    return or_(
        AutomationRun.plan.has_key(FAILED_UPSTREAMS_ELSEWHERE),
        AutomationRun.plan.has_key(SKIPPED_UPSTREAMS_AFTER_FAILURES_ELSEWHERE),
    )


def unreported_skip_criterion():
    """Return the criterion for a run skipped because of a failed run in another organisation, or on a public asset, and not reported yet.

    Pruning old runs (see `flexmeasures.data.services.automation_pruning`) uses it, so that no such skip is deleted before the monitor reported it.
    It counts the runs that recorded why they were skipped, which covers the runs skipped after the first one, in its organisation, too.
    A skip within one organisation is never reported, so it is not kept.
    """
    return and_(
        AutomationRun.alerted_at.is_(None),
        AutomationRun.execution_state == "skipped",
        AutomationRun.last_error_type == UPSTREAM_RUN_FAILED,
        _recorded_skip_after_failure_elsewhere(),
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
    """Return the failed runs in another organisation, or on a public asset, that the run was skipped for (see `_skipped_for_another_organisation`).

    For a run skipped after runs of its own organisation that were skipped for such a failure, those runs are returned as well,
    as the digest tells what became of them.
    """
    upstream_runs = [
        upstream_run
        for run_id in (run.plan or {}).get(
            SKIPPED_UPSTREAMS_AFTER_FAILURES_ELSEWHERE, []
        )
        if (upstream_run := db.session.get(AutomationRun, run_id)) is not None
    ]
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
    A run skipped after such a run is returned in its own right, though, as it is not reported along with it,
    and so is a run skipped after a run that was reported in an earlier digest.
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
