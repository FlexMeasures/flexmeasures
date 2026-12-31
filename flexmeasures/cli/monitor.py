"""
CLI commands for monitoring functionality.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import click
from flask import current_app as app
from flask.cli import with_appcontext
from flask_mail import Message
from marshmallow import ValidationError, fields
from werkzeug.exceptions import NotFound
from sentry_sdk import (
    capture_message as capture_message_for_sentry,
    set_context as set_sentry_context,
)
from sqlalchemy import exc as sqla_exc, select
from tabulate import tabulate

from flexmeasures.data import db
from flexmeasures.data.automations import get_automation_types
from flexmeasures.data.models.task_runs import LatestTaskRun
from flexmeasures.data.services.automation_failure_explanations import (
    FailureExplanation,
    explain_failure,
)
from flexmeasures.data.services.automation_monitoring import (
    AutomationFailures,
    UndispatchedAutomation,
    get_undispatched_automations,
    get_unalerted_failed_automation_runs,
    get_users_to_notify,
    group_failed_runs_by_automation,
    mark_undispatched_automations_reported,
    select_failures_users_can_act_on,
)
from flexmeasures.data.services.automations import format_automation_time
from flexmeasures.data.models.user import Account, User
from flexmeasures.data.schemas.account import AccountIdField
from flexmeasures.api.common.schemas.users import UserIdField
from flexmeasures.utils.flexmeasures_inflection import pluralize
from flexmeasures.utils.time_utils import exact_duration_str, server_now
from flexmeasures.cli.utils import LoggedClickExceptionGroup, MsgStyle


@click.group("monitor", cls=LoggedClickExceptionGroup)
def fm_monitor():
    """FlexMeasures: Monitor tasks."""


def get_default_monitoring_email_recipients():
    recipients = app.config.get("FLEXMEASURES_DEFAULT_MONITORING_MAIL_RECIPIENTS", [])
    deprecated_recipients = app.config.get("FLEXMEASURES_MONITORING_MAIL_RECIPIENTS")
    if deprecated_recipients:
        app.logger.warning(
            "FLEXMEASURES_MONITORING_MAIL_RECIPIENTS is deprecated. Use "
            "FLEXMEASURES_DEFAULT_MONITORING_MAIL_RECIPIENTS instead."
        )
        if not recipients:
            recipients = deprecated_recipients
    if isinstance(recipients, str):
        recipients = [recipients]
    return recipients


def get_monitoring_email_recipients(recipients: tuple[str, ...] = ()) -> list[str]:
    if not recipients:
        return get_default_monitoring_email_recipients()

    email_recipients = []
    for recipient in recipients:
        if recipient.isdecimal():
            try:
                user = UserIdField().deserialize(recipient)
            except NotFound as exc:
                raise click.BadParameter(
                    f"User {recipient} not found.", param_hint="--recipient"
                ) from exc
            email_recipients.append(user.email)
        else:
            try:
                email_recipients.append(fields.Email().deserialize(recipient))
            except ValidationError as exc:
                raise click.BadParameter(
                    f"Recipient {recipient} is neither a valid user ID nor email address.",
                    param_hint="--recipient",
                ) from exc
    return email_recipients


def send_task_monitoring_alert(
    task_name: str,
    msg: str,
    latest_run: LatestTaskRun | None = None,
    custom_msg: str | None = None,
    email_recipients: list[str] | None = None,
):
    """
    Send any monitoring message per Sentry and per email. Also log an error.
    """
    latest_run_txt = ""
    if latest_run:
        set_sentry_context(
            "latest_run", {"time": latest_run.datetime, "status": latest_run.status}
        )
        latest_run_txt = (
            f"Last run was at {latest_run.datetime}, status was: {latest_run.status}"
        )

    custom_msg_txt = ""
    if custom_msg:
        custom_msg_txt = f"\n\nNote: {custom_msg}"

    capture_message_for_sentry(msg)

    if email_recipients is None:
        email_recipients = get_default_monitoring_email_recipients()
    if len(email_recipients) > 0:
        app.logger.debug(
            f"Monitoring alert about latest task run of {task_name}, send to {email_recipients}"
        )
        email = Message(subject=f"Problem with task {task_name}", bcc=email_recipients)
        email.body = (
            f"{msg}\n\n{latest_run_txt}\nWe suggest to check the logs.{custom_msg_txt}"
        )
        app.mail.send(email)

    app.logger.error(f"{msg} {latest_run_txt} NOTE: {custom_msg}")


@fm_monitor.command("latest-run")
@with_appcontext
@click.option(
    "--task",
    type=(str, int),
    multiple=True,
    required=True,
    help="The name of the task and the maximal allowed minutes between successful runs. Use multiple times if needed.",
)
@click.option(
    "--custom-message",
    type=str,
    default="",
    help="Add this message to the monitoring alert (if one is sent).",
)
@click.option(
    "--recipient",
    type=str,
    multiple=True,
    help="User ID or email address to send the monitoring alert to. Use multiple times if needed. If not used, the default monitoring mail recipients are informed.",
)
def monitor_latest_run(
    task,
    custom_message,
    recipient: tuple[str, ...] = (),
):
    """
    Check if the given task's last successful execution happened less than the allowed time ago.

    Tasks are CLI commands with the @task_with_status_report decorator.
    If not, alert someone, via email or sentry.
    """
    email_recipients = get_monitoring_email_recipients(recipient)
    for t in task:
        task_name = t[0]
        app.logger.info(f"Checking latest run of task {task_name} ...")
        try:
            latest_run: LatestTaskRun = db.session.get(LatestTaskRun, task_name)
        except (sqla_exc.ResourceClosedError, sqla_exc.DatabaseError):
            msg = f"Task {task_name} could not be checked due to a database connectivity problem."
            send_task_monitoring_alert(
                task_name,
                msg,
                custom_msg=custom_message,
                email_recipients=email_recipients,
            )
            raise click.Abort()
        if latest_run is None:
            msg = f"Task {task_name} has no last run and thus cannot be monitored. Is it configured properly?"
            send_task_monitoring_alert(
                task_name,
                msg,
                custom_msg=custom_message,
                email_recipients=email_recipients,
            )
            raise click.Abort()

        now = server_now()
        acceptable_interval = timedelta(minutes=t[1])
        # check if latest run was recently enough
        if latest_run.datetime >= now - acceptable_interval:
            # latest run time is okay, let's check the status
            if latest_run.status is False:
                msg = f"A failure has been reported on task {task_name}."
                send_task_monitoring_alert(
                    task_name,
                    msg,
                    latest_run=latest_run,
                    custom_msg=custom_message,
                    email_recipients=email_recipients,
                )
        else:
            msg = (
                f"Task {task_name}'s latest run time is outside of the acceptable range"
                f" ({acceptable_interval})."
            )
            send_task_monitoring_alert(
                task_name,
                msg,
                latest_run=latest_run,
                custom_msg=custom_message,
                email_recipients=email_recipients,
            )
    app.logger.info("Done checking task runs ...")


def send_lastseen_monitoring_alert(
    users: list[User],
    last_seen_delta: timedelta,
    alerted_users: bool,
    account_ids: list[int] | None = None,
    client_account_ids: list[int] | None = None,
    consultant_account_id: int | None = None,
    account_role: str | None = None,
    user_role: str | None = None,
    txt_about_already_alerted_users: str = "",
    email_recipients: list[str] | None = None,
):
    """
    Tell monitoring recipients and Sentry about user(s) we haven't seen in a while.
    """

    user_info = [
        [
            user.username,
            user.id,
            user.account_id,
            user.last_seen_at.strftime("%d %b %Y %I:%M:%S %p"),
        ]
        for user in users
    ]

    msg = (
        f"The following user(s) have not contacted this FlexMeasures server for more"
        f" than {last_seen_delta}, even though we expect they would have:\n\n"
    )

    msg += tabulate(
        user_info, headers=["User", "User ID", "Account ID", "Last contact"]
    )

    # Sentry
    set_sentry_context(
        "last_seen_context",
        {
            "delta": last_seen_delta,
            "alerted_users": alerted_users,
            "account_ids": account_ids,
            "client_account_ids": client_account_ids,
            "consultant_account_id": consultant_account_id,
            "account_role": account_role,
            "user_role": user_role,
        },
    )
    capture_message_for_sentry(msg)

    # Email
    msg += "\n"
    if account_ids:
        if len(account_ids) == 1:
            msg += f"\nThis alert concerns users whose account has ID {account_ids[0]}."
        else:
            account_ids_txt = ", ".join(str(account_id) for account_id in account_ids)
            msg += f"\nThis alert concerns users whose accounts have IDs {account_ids_txt}."
    if consultant_account_id:
        msg += (
            "\nThis alert concerns users whose accounts are clients of consultancy "
            f"account {consultant_account_id}"
        )
        if client_account_ids:
            client_account_ids_txt = ", ".join(
                str(account_id) for account_id in client_account_ids
            )
            msg += f" ({client_account_ids_txt})."
        else:
            msg += "."
    if account_role:
        msg += f"\nThis alert concerns users whose accounts have the role '{account_role}'."
    if user_role:
        msg += f"\nThis alert concerns users who have the role '{user_role}'."
    if txt_about_already_alerted_users:
        msg += f"\n{txt_about_already_alerted_users}"
    if alerted_users:
        msg += "\n\nThe user(s) has/have been notified by email, as well."
    else:
        msg += (
            "\n\nThe user(s) has/have not been notified (--alert-users was not used)."
        )
    if email_recipients is None:
        email_recipients = get_default_monitoring_email_recipients()
    if len(email_recipients) > 0:
        email = Message(
            subject="Last contact by user(s) too long ago", bcc=email_recipients
        )
        email.body = msg
        app.mail.send(email)
    app.logger.debug(
        f"Monitoring alert about users not seen in a while, send to {email_recipients}"
    )

    app.logger.error(msg)


def get_absent_users(
    last_seen_delta: timedelta,
    account_ids: list[int],
    client_account_ids: list[int] | None = None,
    account_role: str | None = None,
    user_role: str | None = None,
) -> list[User]:
    """
    Get users whose last contact is too old, narrowed down by account and role filters.
    """
    query = select(User).filter(
        User.last_seen_at < datetime.now(timezone.utc) - last_seen_delta
    )
    if account_ids:
        query = query.filter(User.account_id.in_(account_ids))
    if client_account_ids is not None:
        query = query.filter(User.account_id.in_(client_account_ids))
    query = query.order_by(User.last_seen_at.asc())
    users = db.session.scalars(query).all()

    if account_role is not None:
        users = [user for user in users if user.account.has_role(account_role)]
    if user_role is not None:
        users = [user for user in users if user.has_role(user_role)]
    return users


@fm_monitor.command("last-seen")
@with_appcontext
@click.option(
    "--maximum-minutes-since-last-seen",
    type=int,
    required=True,
    help="Maximal number of minutes since last request.",
)
@click.option(
    "--alert-users/--do-not-alert-users",
    type=bool,
    default=False,
    help="If True, also send an email to the user. Defaults to False, as these users are often bots.",
)
@click.option(
    "--account-role",
    type=str,
    help="The name of an account role to filter for.",
)
@click.option(
    "--account",
    "accounts",
    required=False,
    type=AccountIdField(),
    multiple=True,
    help="The ID of an account to filter for. Use multiple times if needed.",
)
@click.option(
    "--consultancy",
    type=AccountIdField(),
    help="The ID of a consultancy account whose client accounts should be monitored.",
)
@click.option(
    "--user-role",
    type=str,
    help="The name of a user role to filter for.",
)
@click.option(
    "--custom-user-message",
    type=str,
    default="",
    help="Add this message to the monitoring alert email to users (if one is sent).",
)
@click.option(
    "--only-newly-absent-users/--all-absent-users",
    type=bool,
    default=True,
    help="If True, a user is only included in this alert once after they were absent for too long. Defaults to True, so as to keep regular emails to low volume with newsworthy alerts. See also --task-name.",
)
@click.option(
    "--task-name",
    type=str,
    default="monitor-last-seen-users",
    help="Optional name of the task, to distinguish finding out when the last monitoring happened (see --only-newly-absent-users). Helps to distinguish multiple versions of this command.",
)
@click.option(
    "--recipient",
    type=str,
    multiple=True,
    help="User ID or email address to send the monitoring alert to. Use multiple times if needed. If not used, the default monitoring mail recipients are informed.",
)
def monitor_last_seen(
    maximum_minutes_since_last_seen: int,
    alert_users: bool = False,
    account_role: str | None = None,
    accounts: tuple[Account, ...] = (),
    consultancy: Account | None = None,
    user_role: str | None = None,
    custom_user_message: str | None = None,
    only_newly_absent_users: bool = True,
    task_name: str = "monitor-last-seen-users",
    recipient: tuple[str, ...] = (),
):
    """
    Check if given users last contact (via a request) happened less than the allowed time ago.

    Helpful for user accounts that are expected to contact FlexMeasures regularly (in an automated fashion).
    If the last contact was too long ago, we send alerts via Sentry, as well as emails to monitoring mail recipients.
    The user can be informed, as well.

    The set of users can be narrowed down by roles.

    Per default, this function will only alert you once per absent user (to avoid information overload).
    To (still) keep an overview over all absentees, we recommend to run this command in short regular intervals as-is
    and with --all-absent-users once per longer interval (e.g. per 24h).

    If you run distinct filters, you can use distinct task names, so the --only-newly-absent-users feature
    will work for all filters independently.
    """
    last_seen_delta = timedelta(minutes=maximum_minutes_since_last_seen)
    latest_run: LatestTaskRun | None = None
    users: list[User] = []
    app.logger.debug(
        f"Checking which users have not been seen for more than {last_seen_delta} ..."
    )
    email_recipients = get_monitoring_email_recipients(recipient)
    account_ids = [account.id for account in accounts]
    client_account_ids = (
        [account.id for account in consultancy.get_all_client_accounts()]
        if consultancy is not None
        else None
    )

    try:
        latest_run: LatestTaskRun = db.session.get(LatestTaskRun, task_name)
        users = get_absent_users(
            last_seen_delta,
            account_ids,
            client_account_ids,
            account_role,
            user_role,
        )
    except (sqla_exc.ResourceClosedError, sqla_exc.DatabaseError):
        if len(email_recipients) > 0:
            email = Message(
                subject="Could not monitor last seen status of users",
                bcc=email_recipients,
            )
            email.body = "Due to a database connectivity problem, we could not check which users have not been seen in a while.\nWe suggest to check the logs."
            app.mail.send(email)
        raise click.Abort()

    # filter out users who we already included in this check's last run
    txt_about_already_alerted_users = ""
    if only_newly_absent_users and latest_run:
        original_length = len(users)
        users = [
            user
            for user in users
            if user.last_seen_at.replace(tzinfo=timezone.utc) + last_seen_delta
            > latest_run.datetime
        ]
        if len(users) < original_length:
            txt_about_already_alerted_users = "There are (also) users who have been absent long, but one of the earlier monitoring runs already included them (run monitoring with --all-absent-users to see them)."
    if not users:
        click.secho(
            f"All good ― no users were found with relevant criteria and last_seen_at longer than {maximum_minutes_since_last_seen} minutes ago. {txt_about_already_alerted_users}",
            **MsgStyle.SUCCESS,
        )
        raise click.Abort()

    # inform users & monitoring recipients
    if alert_users:
        for user in users:
            msg = (
                f"We noticed that user {user.username} has not been in contact with this FlexMeasures server"
                f" for at least {maximum_minutes_since_last_seen} minutes (last contact was {user.last_seen_at})."
            )
            if custom_user_message:
                msg += f"\n\n{custom_user_message}"
            else:
                msg += (
                    "\nBy our own accounting, this should usually not happen."
                    "\n\nMaybe you want to check if your local code is still working well."
                )
            email = Message(
                subject=f"Last contact by user {user.username} has been too long ago",
                recipients=[user.email],
            )
            email.body = msg
            app.mail.send(email)
    else:
        click.secho("Users are not being alerted.", **MsgStyle.ERROR)

    send_lastseen_monitoring_alert(
        users,
        last_seen_delta,
        alerted_users=alert_users,
        account_ids=account_ids,
        client_account_ids=client_account_ids,
        consultant_account_id=consultancy.id if consultancy else None,
        account_role=account_role,
        user_role=user_role,
        txt_about_already_alerted_users=txt_about_already_alerted_users,
        email_recipients=email_recipients,
    )

    # remember that we checked at this time
    LatestTaskRun.record_run(task_name, True)
    db.session.commit()


# Error messages can carry a whole traceback, which does not help a digest that lists many automations.
MAX_ERROR_LENGTH_IN_DIGEST = 500


def _format_utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _times(count: int) -> str:
    return "once" if count == 1 else f"{count} times"


def automation_page_url(automation) -> str | None:
    """Link to the Automations page of the automation's asset, opening that automation's info, if the server knows its own address."""
    base_url = app.config.get("FLEXMEASURES_BASE_URL")
    if not base_url:
        return None
    return f"{base_url.rstrip('/')}/assets/{automation.asset_id}/automations?automation={automation.id}"


def _describe_automation(automation) -> str:
    """Name the automation and its asset, for the first line of an entry in the monitoring digest."""
    asset = automation.asset
    if asset.owner is None:
        where = f"public asset {asset.id} '{asset.name}'"
    else:
        where = f"asset {asset.id} '{asset.name}' of organisation '{asset.owner.name}' (id {asset.owner.id})"
    return f"Automation {automation.id} '{automation.name}' ({automation.type}) on {where}:"


def _quoted_list(names: list[str]) -> str:
    quoted = [f"'{name}'" for name in names]
    if len(quoted) == 1:
        return quoted[0]
    return ", ".join(quoted[:-1]) + " and " + quoted[-1]


def describe_automation_failures(failures: AutomationFailures) -> str:
    """Describe the failed runs of one automation in a few lines, for the monitoring digest."""
    automation = failures.automation
    reasons = ", ".join(
        f"{reason}: {count}" for reason, count in failures.reason_counts.items()
    )
    last_run = failures.last_run
    # With more than one failure, the first one tells how long the automation has been failing.
    first_at = (
        f" first at {_format_utc(failures.first_run.scheduled_at)},"
        if len(failures.failed_runs) > 1
        else ""
    )
    lines = [
        _describe_automation(automation),
        f"  failed {_times(len(failures.failed_runs))} ({reasons}),{first_at}"
        f" last at {_format_utc(last_run.scheduled_at)} (run {last_run.id})",
    ]
    unmonitored_runs = failures.runs_failed_while_unmonitored
    if unmonitored_runs:
        lines.append(
            f"  {len(unmonitored_runs)} of these failed while the automation was not monitored,"
            f" before monitoring was switched back on at {_format_utc(automation.monitoring_resumed_at)}"
        )
    unstarted_queues = failures.unstarted_queues
    if unstarted_queues:
        queues = "queue" if len(unstarted_queues) == 1 else "queues"
        lines.append(
            f"  no worker took the jobs on the {_quoted_list(unstarted_queues)} {queues}"
        )
    last_error = failures.last_error
    if last_error:
        if len(last_error) > MAX_ERROR_LENGTH_IN_DIGEST:
            last_error = last_error[:MAX_ERROR_LENGTH_IN_DIGEST] + " ..."
        lines.append(f"  last error: {last_error}")
    url = automation_page_url(automation)
    if url:
        lines.append(f"  runs and jobs: {url}")
    return "\n".join(lines)


def describe_undispatched_automation(undispatched: UndispatchedAutomation) -> str:
    """Describe an automation whose runs were not dispatched in a few lines, for the monitoring digest."""
    automation = undispatched.automation
    lines = [
        _describe_automation(automation),
        # Not the cursor: for an automation that was never dispatched, that is just the minute before its creation.
        f"  not dispatched: its runs due from {_format_utc(undispatched.first_missed_at)} on",
    ]
    url = automation_page_url(automation)
    if url:
        lines.append(f"  runs and jobs: {url}")
    return "\n".join(lines)


def compose_automation_digest(
    failures: list[AutomationFailures],
    stuck_after: timedelta,
    undispatched: list[UndispatchedAutomation] | None = None,
    not_started_after: timedelta | None = None,
    not_dispatched_after: timedelta | None = None,
) -> tuple[str, str]:
    """Return the subject and body of the host's digest about these failed automations, and those whose runs were not dispatched.

    :param undispatched:            The automations whose runs were not dispatched.
    :param not_started_after:       How long the jobs of a run may wait for a worker, which defaults to FLEXMEASURES_MONITOR_AUTOMATIONS_NOT_STARTED_AFTER.
    :param not_dispatched_after:    How long a run may be due without being dispatched, which defaults to FLEXMEASURES_MONITOR_AUTOMATIONS_NOT_DISPATCHED_AFTER.
    """
    undispatched = undispatched or []
    if not_started_after is None:
        not_started_after = app.config[
            "FLEXMEASURES_MONITOR_AUTOMATIONS_NOT_STARTED_AFTER"
        ]
    if not_dispatched_after is None:
        not_dispatched_after = app.config[
            "FLEXMEASURES_MONITOR_AUTOMATIONS_NOT_DISPATCHED_AFTER"
        ]
    subjects = []
    if failures:
        subjects.append(f"Failed runs of {len(failures)} automation(s)")
    if undispatched:
        subjects.append(f"Runs of {len(undispatched)} automation(s) not dispatched")
    subject = "; ".join(subjects)
    sections = []
    if failures:
        sections.append(
            f"These automations have runs that failed, that have been executing for longer than {exact_duration_str(stuck_after)},"
            f" or whose jobs no worker started within {exact_duration_str(not_started_after)}, which were not reported before:\n\n"
            + "\n\n".join(describe_automation_failures(f) for f in failures)
        )
    if undispatched:
        sections.append(
            f"Runs not dispatched: these automations have runs that have been due for more than {exact_duration_str(not_dispatched_after)},"
            " but which were not dispatched:\n\n"
            + "\n\n".join(describe_undispatched_automation(u) for u in undispatched)
            + "\n\nWe suggest to check that `flexmeasures jobs run-automations` runs every minute, for instance from cron."
        )
    closing_lines = []
    # With the server's address configured, each automation links to its page instead.
    if not app.config.get("FLEXMEASURES_BASE_URL"):
        closing_lines.append(
            "Each automation's runs are listed on the Automations page of its asset."
        )
    if failures:
        closing_lines.append("We suggest to check the logs.")
    body = "\n\n".join(sections)
    if closing_lines:
        body += "\n\n" + "\n".join(closing_lines)
    return subject, body


def explain_automation_failures(failures: AutomationFailures) -> str:
    """Tell a user in plain words what is wrong with one automation, and what they can do about it.

    :param failures: Failed runs of one automation that can be explained to a user (see `select_failures_users_can_act_on`).
    """
    automation = failures.automation
    last_run = failures.last_run
    # Runs may have failed for different reasons, so explain each kind once, going by the most recent run it happened to.
    explanations: dict[str, FailureExplanation] = {}
    for failed_run in sorted(
        failures.failed_runs,
        key=lambda failed_run: (failed_run.run.scheduled_at, failed_run.run.id),
        reverse=True,
    ):
        explanation = explain_failure(failed_run.run)
        explanations.setdefault(explanation.advice, explanation)
    result = getattr(
        get_automation_types().get(automation.type), "result_noun", "result"
    )
    count = len(failures.failed_runs)
    # Some jobs of a failed run may have done their work, so do not say that there is no result at all.
    if count == 1:
        what_failed = f"The run of {format_automation_time(automation, last_run.scheduled_at)} did not finish its {result}."
    else:
        what_failed = (
            f"{count} runs did not finish their {result}, from {format_automation_time(automation, failures.first_run.scheduled_at)}"
            f" to {format_automation_time(automation, last_run.scheduled_at)}."
        )
    owner = automation.asset.owner
    lines = [
        f"'{automation.name}' on asset '{automation.asset.name}' of organisation '{owner.name}' (id {owner.id})",
        f"  {what_failed}",
    ]
    for i, explanation in enumerate(explanations.values()):
        lines += [
            f"  {'What is wrong' if i == 0 else 'Before that'}: {explanation.problem}",
            f"  What you can do: {explanation.advice}",
        ]
    url = automation_page_url(automation)
    if url:
        lines.append(f"  Open the automation: {url}")
    return "\n".join(lines)


def compose_user_digest(failures: list[AutomationFailures]) -> tuple[str, str]:
    """Return the subject and body of a digest that asks a user to look after these automations.

    :param failures: The failed runs that can be explained to a user (see `select_failures_users_can_act_on`), collapsed per automation.
    """
    n_automations = pluralize("automation", len(failures), include_count=True)
    needs = "needs" if len(failures) == 1 else "need"
    subject = f"{n_automations} {needs} your attention"
    body = f"{n_automations} on assets you look after could not do {'its' if len(failures) == 1 else 'their'} work, and you can help:\n\n"
    body += "\n\n".join(explain_automation_failures(f) for f in failures)
    # With the server's address configured, each automation links to its page instead.
    if not app.config.get("FLEXMEASURES_BASE_URL"):
        body += "\n\nYou can find each automation on the Automations page of its asset."
    return subject, body


def send_automation_digests_to_users(failures: list[AutomationFailures]):
    """Email each user subscribed to a failed automation's organisation a digest of the failed automations they may read, and can do something about.

    Failures that only the host can solve are left out, and a user with no others gets no email.
    The runs are already marked as reported, so a digest that cannot be sent is logged rather than tried again.
    """
    users_to_notify = get_users_to_notify(select_failures_users_can_act_on(failures))
    undelivered = []
    for user, user_failures in users_to_notify:
        subject, body = compose_user_digest(user_failures)
        email = Message(subject=subject, recipients=[user.email])
        email.body = body
        try:
            app.mail.send(email)
        except OSError as exc:  # SMTP errors are OSErrors, too
            app.logger.error(
                f"Could not email user {user.id} about failed automation runs: {exc}"
            )
            undelivered.append(user.email)
    delivered = len(users_to_notify) - len(undelivered)
    click.secho(
        f"Sent a digest of failed automation runs to {delivered} user(s).",
        **MsgStyle.WARN,
    )
    if undelivered:
        click.secho(
            f"Could not send a digest to {', '.join(undelivered)}.",
            **MsgStyle.ERROR,
        )


def _minutes_or_setting(minutes: int | None, setting: str) -> timedelta:
    if minutes is not None:
        return timedelta(minutes=minutes)
    return app.config[setting]


@fm_monitor.command("automations")
@with_appcontext
@click.option(
    "--stuck-after-minutes",
    type=click.IntRange(min=1),
    default=None,
    help="Report a run as stuck once it has been executing for this many minutes. Defaults to the FLEXMEASURES_MONITOR_AUTOMATIONS_STUCK_AFTER setting (6 hours).",
)
@click.option(
    "--not-started-after-minutes",
    type=click.IntRange(min=1),
    default=None,
    help="Report a run once its jobs were queued this many minutes ago, and no worker started any of them. Defaults to the FLEXMEASURES_MONITOR_AUTOMATIONS_NOT_STARTED_AFTER setting (30 minutes).",
)
@click.option(
    "--not-dispatched-after-minutes",
    type=click.IntRange(min=1),
    default=None,
    help="Report an automation once a run of it has been due for this many minutes, and no runner dispatched it. Defaults to the FLEXMEASURES_MONITOR_AUTOMATIONS_NOT_DISPATCHED_AFTER setting (15 minutes).",
)
@click.option(
    "--recipient",
    type=str,
    multiple=True,
    help="User ID or email address to send the digest to. Use multiple times if needed. If not used, the default monitoring mail recipients are informed.",
)
@click.option(
    "--notify-users/--no-notify-users",
    default=True,
    help="Email each subscribed user of a failed automation's organisation a digest of "
    "the automations they may read, if they can do something about the failure, such as when data is missing. Use --no-notify-users to send only the host digest "
    "for this run; nobody's subscription changes.",
)
def monitor_automations(
    stuck_after_minutes: int | None = None,
    not_started_after_minutes: int | None = None,
    not_dispatched_after_minutes: int | None = None,
    recipient: tuple[str, ...] = (),
    notify_users: bool = True,
):
    """
    Email a digest of the automation runs that failed since the last check, and of the runs that were not dispatched.

    A run is reported when its execution failed, when it has been executing for too long (see --stuck-after-minutes),
    when no worker started any of its jobs for too long (see --not-started-after-minutes),
    or when its dispatch failed and will not be attempted again.
    Each run is reported once, so a monitoring run that was missed is made up for by the next one.
    Repeated failures are collapsed per automation, and no email is sent when nothing failed.

    An active automation is also reported when one of its runs has been due for too long (see --not-dispatched-after-minutes),
    but no runner dispatched it, which most likely means that `flexmeasures jobs run-automations` is not running.
    That is reported once per outage: until a runner dispatches a run of the automation again.

    Besides the host's digest, each user subscribed to an asset's organisation (see `AutomationMonitoring`)
    also receives a digest, listing only the automations they may read,
    and only the failures they can do something about, such as missing data, in plain words.
    The per-user digests can be switched off for one run with --no-notify-users.
    A run counts as reported once the host's digest is sent.

    Meant to be run regularly, for instance hourly from cron.
    """
    email_recipients = get_monitoring_email_recipients(recipient)
    if not email_recipients:
        # Marking runs as reported without telling anyone would hide them from the next monitoring run.
        raise click.UsageError(
            "Nobody to send the digest to. Set FLEXMEASURES_DEFAULT_MONITORING_MAIL_RECIPIENTS or use --recipient."
        )
    stuck_after = _minutes_or_setting(
        stuck_after_minutes, "FLEXMEASURES_MONITOR_AUTOMATIONS_STUCK_AFTER"
    )
    not_started_after = _minutes_or_setting(
        not_started_after_minutes, "FLEXMEASURES_MONITOR_AUTOMATIONS_NOT_STARTED_AFTER"
    )
    not_dispatched_after = _minutes_or_setting(
        not_dispatched_after_minutes,
        "FLEXMEASURES_MONITOR_AUTOMATIONS_NOT_DISPATCHED_AFTER",
    )

    now = server_now()
    failed_runs = get_unalerted_failed_automation_runs(
        stuck_after, now=now, not_started_after=not_started_after
    )
    undispatched = get_undispatched_automations(not_dispatched_after, now=now)
    if not failed_runs and not undispatched:
        click.secho(
            "All good ― no automation runs failed or went undispatched since the last check.",
            **MsgStyle.SUCCESS,
        )
        return
    failures = group_failed_runs_by_automation(failed_runs)

    subject, body = compose_automation_digest(
        failures,
        stuck_after,
        undispatched=undispatched,
        not_started_after=not_started_after,
        not_dispatched_after=not_dispatched_after,
    )
    capture_message_for_sentry(subject)
    email = Message(subject=subject, bcc=email_recipients)
    email.body = body
    app.mail.send(email)
    app.logger.error(body)

    # Only once the digest is out, so that a failure to send it leaves the runs to the next monitoring run.
    for failed_run in failed_runs:
        failed_run.run.alerted_at = now
    db.session.commit()
    mark_undispatched_automations_reported(undispatched)
    reported = []
    if failed_runs:
        reported.append(
            f"{len(failed_runs)} failed run(s) of {len(failures)} automation(s)"
        )
    if undispatched:
        reported.append(f"{len(undispatched)} automation(s) not dispatched")
    click.secho(
        f"Reported {' and '.join(reported)} to {', '.join(email_recipients)}.",
        **MsgStyle.WARN,
    )
    if notify_users:
        send_automation_digests_to_users(failures)


app.cli.add_command(fm_monitor)
