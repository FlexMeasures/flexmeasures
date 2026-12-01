"""Whether an automation's runs can start, kept on the automation as its status.

An automation can look fine while every run of it is refused:
its run user was deactivated, lacks access to one of its sensors,
a sensor in its parameters was deleted, or the plugin it needs is not installed.
Its status says so, in one field that also says when all is well, and that new kinds of refusal can extend.

Working the status out takes resolving the automation's sensors and checking access to each,
which is too much to do for every automation in a listing.
So it is stored on the automation, and kept up to date:

- after each run's dispatch (see `note_dispatch_queued` and `note_dispatch_failed`),
- when the automation is created or edited,
- when a user whom automations run as is changed or deleted (see `automations_run_by`),
- and when a sensor an automation involves is deleted.

What the status does not track is whether a run's jobs succeeded, which the run itself records.
"""

from __future__ import annotations

from dataclasses import dataclass

from flask import current_app
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from flexmeasures.data import db
from flexmeasures.data.models.automations import Automation, AutomationRun
from flexmeasures.utils.time_utils import server_now

STATUS_OK = "ok"
STATUS_RUNS_REFUSED = "runs-refused"
STATUS_UNKNOWN = "unknown"

# Why runs are refused.
REASON_RUN_USER_INACTIVE = "run-user-inactive"
REASON_RUN_USER_LACKS_ACCESS = "run-user-lacks-access"
REASON_PLUGIN_UNAVAILABLE = "plugin-unavailable"
REASON_DEFINITION_INVALID = "definition-invalid"


@dataclass(frozen=True)
class AutomationStatus:
    """Whether an automation's runs can start, and if not, why not."""

    status: str
    reason: str | None = None
    message: str | None = None


OK = AutomationStatus(STATUS_OK)


def _status_of_refusal(exc: Exception) -> AutomationStatus:
    """Say which kind of refusal an exception from checking an automation stands for."""
    from flexmeasures.data.automations import AutomationTypeUnavailable, RunsRefused
    from flexmeasures.data.models.data_sources import DataGeneratorUnavailable

    if isinstance(exc, RunsRefused):
        return AutomationStatus(STATUS_RUNS_REFUSED, exc.reason, exc.refusal)
    # The sensors cannot be worked out when the data generator's plugin is missing, which installing it fixes,
    # so that is told apart from a definition that no longer holds, say because a sensor it names was deleted.
    unavailable = (AutomationTypeUnavailable, DataGeneratorUnavailable)
    cause = exc if isinstance(exc, unavailable) else exc.__cause__
    if isinstance(cause, unavailable):
        return AutomationStatus(
            STATUS_RUNS_REFUSED, REASON_PLUGIN_UNAVAILABLE, str(cause)
        )
    return AutomationStatus(STATUS_RUNS_REFUSED, REASON_DEFINITION_INVALID, str(exc))


def assess_automation_status(automation: Automation) -> AutomationStatus:
    """Work out whether the runs of an automation can start, doing the checks a run's dispatch does.

    Unlike a run, this also works out the sensors of an automation that runs as nobody (one set up through the CLI),
    as a sensor it names may have been deleted, or the plugin of its data generator be missing.
    It does not commit or change the automation (see `refresh_automation_status`).
    """
    from flexmeasures.data.automations import (
        AutomationTypeUnavailable,
        RunsRefused,
        get_automation_handler,
    )
    from flexmeasures.data.models.data_sources import DataGeneratorUnavailable
    from flexmeasures.data.services.automations import (
        AutomationSensorsUnknown,
        check_run_access,
        resolve_automation_sensors,
    )

    if automation.generator is not None:
        # The status has to reflect what is stored now, rather than a data generator set up before, say, a sensor its config names was deleted.
        automation.generator.forget_data_generator()
    try:
        get_automation_handler(automation.type)
        if automation.execution_user_id is None:
            resolve_automation_sensors(automation)
        else:
            check_run_access(automation)
    except (
        RunsRefused,
        AutomationSensorsUnknown,
        AutomationTypeUnavailable,
        DataGeneratorUnavailable,
    ) as exc:
        return _status_of_refusal(exc)
    return OK


def record_automation_status(automation: Automation, status: AutomationStatus) -> bool:
    """Store a status on an automation, without committing.

    It is only written when it changed, so that a run that goes as the one before it leaves the automation's row alone.

    :returns: whether the status changed.
    """
    if (
        automation.status == status.status
        and automation.status_reason == status.reason
        and automation.status_message == status.message
    ):
        return False
    automation.status = status.status
    automation.status_reason = status.reason
    automation.status_message = status.message
    automation.status_changed_at = server_now()
    return True


def refresh_automation_status(automation: Automation) -> AutomationStatus:
    """Work out an automation's status anew and store it, without committing."""
    status = assess_automation_status(automation)
    record_automation_status(automation, status)
    return status


def refresh_automation_statuses(automations: list[Automation]) -> None:
    """Refresh the status of several automations, without committing.

    One automation whose status cannot be worked out (say, because its asset names a module that does not exist)
    keeps the status it had, rather than keeping the others, or the change that set this off, from going through.
    """
    for automation in automations:
        try:
            refresh_automation_status(automation)
        except Exception as exc:  # noqa: B902
            current_app.logger.warning(
                f"Could not work out the status of automation {automation.id}: {exc.__class__.__name__}: {exc}"
            )


def automations_run_by(user_ids: list[int]) -> list[Automation]:
    """List the automations that run as any of these users."""
    return list(
        db.session.scalars(
            select(Automation).filter(Automation.execution_user_id.in_(user_ids))
        ).unique()
    )


def commit_refreshed_automation_statuses(
    automations: list[Automation], after: str
) -> None:
    """Refresh the status of several automations and commit them, after a change that was committed already.

    A database error while doing so is logged and rolled back, rather than raised,
    so that keeping statuses up to date never fails the change that set it off, nor what comes after it.

    :param after: what happened, for the log, such as "user 12 was deactivated".
    """
    try:
        refresh_automation_statuses(automations)
        db.session.commit()
    except SQLAlchemyError as exc:
        db.session.rollback()
        current_app.logger.warning(
            f"Could not record the status of automations {[automation.id for automation in automations]} after {after}: {exc.__class__.__name__}: {exc}"
        )


def note_dispatch_queued(run: AutomationRun) -> None:
    """Mark an automation as able to run, now that a run of it queued its jobs, without committing.

    The run passed the checks a status stands for, but only for what the automation was when the run was planned.
    A run planned before the latest edit says nothing about the automation as it is now, so it leaves the status alone.
    """
    automation = run.automation
    if automation is None or run.revision != automation.revision:
        return
    record_automation_status(automation, OK)


def note_dispatch_failed(run_id: int) -> None:
    """Work out an automation's status anew after a run of it failed to queue its jobs, and commit it.

    The dispatch may have failed for a reason that says nothing about whether runs can start, such as Redis being down,
    so the status is worked out from the automation rather than read from the error.
    Call this once the failure itself was committed, as working out the status may roll back the session.
    A database error while doing so is logged rather than raised (see `commit_refreshed_automation_statuses`),
    so that it neither replaces the failure it follows nor keeps the critical-failure hooks from being called.
    """
    run = db.session.get(AutomationRun, run_id)
    if run is None or run.automation is None:
        return
    commit_refreshed_automation_statuses(
        [run.automation], after=f"run {run_id} failed to dispatch"
    )


def serialize_automation_status(automation: Automation) -> dict[str, str | None]:
    """Render an automation's status for the API: just its state when all is well, with a reason and a message when not."""
    serialized: dict[str, str | None] = {"state": automation.status}
    if automation.status_reason is not None:
        serialized["reason"] = automation.status_reason
    if automation.status_message is not None:
        serialized["message"] = automation.status_message
    serialized["since"] = (
        automation.status_changed_at.isoformat()
        if automation.status_changed_at is not None
        else None
    )
    return serialized
