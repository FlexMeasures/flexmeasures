"""Whether an automation's runs can start and work, kept on the automation as its status.

An automation can look fine while every run of it is refused:
its run user was deactivated, lacks access to one of its sensors,
a sensor in its parameters was deleted, or the plugin it needs is not installed.
It can also look fine while its runs start, but their jobs fail,
say because a schedule's asset no longer has a price to schedule against.
Its status says so, in one field that also says when all is well, and that new kinds of trouble can extend.

Working the status out takes resolving the automation's sensors and checking access to each,
which is too much to do for every automation in a listing.
So it is stored on the automation, and kept up to date:

- after each run's dispatch (see `note_dispatch_queued` and `note_dispatch_failed`),
- when a run's jobs end (see `note_run_executed`),
- when the automation is created or edited,
- when a user whom automations run as is changed or deleted (see `automations_run_by`),
- and when a sensor an automation involves is deleted, also along with its asset (see `automations_involving_assets`).

Automations made before the status was introduced get theirs on a runner's next slot (see `refresh_unknown_automation_statuses`).

Refused runs come first, as runs that cannot start say nothing about whether their jobs would work.
Failing runs come next: the latest run of the automation's current revision whose jobs ended, failed.
An edit that starts a new revision so starts with a clean slate, as its runs have yet to show whether the edit fixed things.
"""

from __future__ import annotations

from dataclasses import dataclass

from flask import current_app
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from flexmeasures.data import db
from flexmeasures.data.models.automations import Automation, AutomationRun
from flexmeasures.data.models.generic_assets import GenericAsset
from flexmeasures.utils.time_utils import server_now

STATUS_OK = "ok"
STATUS_RUNS_REFUSED = "runs-refused"
STATUS_RUNS_FAILING = "runs-failing"
STATUS_UNKNOWN = "unknown"

# Why runs are refused.
REASON_RUN_USER_INACTIVE = "run-user-inactive"
REASON_RUN_USER_LACKS_ACCESS = "run-user-lacks-access"
REASON_PLUGIN_UNAVAILABLE = "plugin-unavailable"
REASON_DEFINITION_INVALID = "definition-invalid"
# Why runs are failing.
REASON_JOBS_FAILED = "jobs-failed"

# An error message can be long (say, a solver's log), while the status only has to say what went wrong.
MAX_FAILURE_MESSAGE_LENGTH = 500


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


def _status_of_executed_run(run: AutomationRun) -> AutomationStatus:
    """Say what a run whose jobs ended tells about the automation: that its runs work, or that they are failing, and on what."""
    if run.execution_state != "failed":
        return OK
    if run.last_error_message is None:
        message = "Its latest run failed."
    else:
        error = run.last_error_message
        if len(error) > MAX_FAILURE_MESSAGE_LENGTH:
            error = error[: MAX_FAILURE_MESSAGE_LENGTH - 1] + "…"
        on = f"{run.last_error_type}: " if run.last_error_type else ""
        message = f"Its latest run failed on {on}{error}"
    return AutomationStatus(STATUS_RUNS_FAILING, REASON_JOBS_FAILED, message)


def _latest_executed_run(automation: Automation) -> AutomationRun | None:
    """Find the latest run of the automation's current revision whose jobs ended, failed or succeeded."""
    return db.session.scalars(
        select(AutomationRun)
        .filter(
            AutomationRun.automation_id == automation.id,
            AutomationRun.revision == automation.revision,
            AutomationRun.execution_state.in_(("succeeded", "failed")),
        )
        .order_by(AutomationRun.id.desc())
        .limit(1)
    ).one_or_none()


def assess_automation_status(automation: Automation) -> AutomationStatus:
    """Work out whether the runs of an automation can start, doing the checks a run's dispatch does, and whether they work.

    Unlike a run, this also works out the sensors of an automation that runs as nobody (one set up through the CLI),
    as a sensor it names may have been deleted, or the plugin of its data generator be missing.
    Runs that can start are failing when the latest run of the current revision whose jobs ended, failed.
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
    latest_run = _latest_executed_run(automation)
    return _status_of_executed_run(latest_run) if latest_run is not None else OK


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


def automations_involving_assets(assets: list[GenericAsset]) -> list[Automation]:
    """List the automations on other assets that read from or write to a sensor of these assets or of their offspring.

    Deleting an asset deletes its offspring and their sensors with it, in one statement, which notes no sensor's deletion,
    so the automations elsewhere that involve one of those sensors are looked up beforehand, to refresh their status afterwards.
    The automations on the deleted assets themselves go with them.
    Like `get_automations_involving_sensor`, this works out the sensors of every automation,
    which is acceptable for something as rare as deleting an asset.
    """
    from flexmeasures.data.models.time_series import Sensor
    from flexmeasures.data.services.automations import get_automation_sensors

    asset_ids = {
        subtree_asset.id
        for asset in assets
        for subtree_asset in [asset, *asset.offspring]
    }
    sensor_ids = set(
        db.session.scalars(
            select(Sensor.id).filter(Sensor.generic_asset_id.in_(asset_ids))
        ).all()
    )
    if not sensor_ids:
        return []
    involved = []
    for automation in db.session.scalars(
        select(Automation).filter(Automation.asset_id.notin_(asset_ids))
    ).unique():
        try:
            automation_sensors = get_automation_sensors(automation)
        except Exception as exc:  # noqa: B902
            # One broken automation (say, with an asset attribute naming a module that does not exist) keeps the status it had.
            current_app.logger.warning(
                f"Could not tell which sensors automation {automation.id} involves: {exc.__class__.__name__}: {exc}"
            )
            continue
        if sensor_ids & {
            sensor.id
            for key in ("input_sensors", "output_sensors")
            for sensor in automation_sensors[key]
        }:
            involved.append(automation)
    return involved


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


def refresh_unknown_automation_statuses() -> int:
    """Work out the status of the automations that have none yet, commit it, and return how many there were.

    Automations made before the status was introduced start out as `unknown`.
    Working out a status takes the app with its plugins, so the migration cannot, and a runner's slot does it instead, once:
    after that, slots find none, as new automations get their status when they are created.
    One whose status cannot be worked out stays `unknown`, and is tried again on the next slot.
    """
    # Once-off, for instances upgrading past the migration that added the status: to be removed, see issue #2984.
    automations = list(
        db.session.scalars(
            select(Automation).filter(Automation.status == STATUS_UNKNOWN)
        ).unique()
    )
    if automations:
        commit_refreshed_automation_statuses(
            automations, after="the upgrade that introduced automation statuses"
        )
    return len(automations)


def note_dispatch_queued(run: AutomationRun) -> None:
    """Mark an automation as able to run, now that a run of it queued its jobs, without committing.

    The run passed the checks a status stands for, but only for what the automation was when the run was planned.
    A run planned before the latest edit says nothing about the automation as it is now, so it leaves the status alone.
    Failing runs stay failing, as jobs that were just queued have yet to show whether they work (see `note_run_executed`).
    """
    automation = run.automation
    if (
        automation is None
        or run.revision != automation.revision
        or automation.status == STATUS_RUNS_FAILING
    ):
        return
    record_automation_status(automation, OK)


def note_run_executed(run: AutomationRun) -> None:
    """Mark an automation's runs as working or failing, now that the jobs of a run of it ended, without committing.

    Only the latest run of the automation's current revision counts,
    so that a run planned before the latest edit, or one that ends after a later run did, leaves the status alone.
    Neither does it lift refused runs, which only the checks of a dispatch or an event lift,
    as jobs that were queued before the runs were refused can still end after.
    """
    automation = run.automation
    if (
        automation is None
        or run.execution_state not in ("succeeded", "failed")
        or run.revision != automation.revision
        or automation.status == STATUS_RUNS_REFUSED
    ):
        return
    later_executed_run = db.session.scalars(
        select(AutomationRun.id)
        .filter(
            AutomationRun.automation_id == automation.id,
            AutomationRun.revision == automation.revision,
            AutomationRun.execution_state.in_(("succeeded", "failed")),
            AutomationRun.id > run.id,
        )
        .limit(1)
    ).first()
    if later_executed_run is not None:
        return
    record_automation_status(automation, _status_of_executed_run(run))


def note_run_executed_and_commit(run_id: int) -> None:
    """Mark an automation's runs as working or failing after a job of a run of it ended (see `note_run_executed`), and commit it.

    Call this once the job's outcome itself was committed.
    A database error while doing so is logged and rolled back rather than raised,
    so that it neither loses the job's outcome nor keeps the critical-failure hooks from being called.
    """
    try:
        run = db.session.get(AutomationRun, run_id)
        if run is None:
            return
        note_run_executed(run)
        db.session.commit()
    except SQLAlchemyError as exc:
        db.session.rollback()
        current_app.logger.warning(
            f"Could not record the status of the automation of run {run_id} after its jobs ended: {exc.__class__.__name__}: {exc}"
        )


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
