"""Tests for an automation's status: whether its runs can start, stored on it and kept up to date."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from flexmeasures.cli.tests.utils import to_flags
from flexmeasures.data.models.automations import (
    Automation,
    AutomationRun,
    AutomationRunJob,
)
from flexmeasures.data.models.user import User
from flexmeasures.data.services.automation_status import (
    assess_automation_status,
    refresh_automation_status,
)
from flexmeasures.data.services.automations import (
    mark_automation_run_dispatch_failed,
    mark_automation_run_dispatch_queued,
    record_automation_job_failed,
    record_automation_job_succeeded,
    update_automation,
)


@pytest.fixture()
def forecast_automation(
    app, fresh_db, setup_fresh_test_forecast_data, setup_roles_users_fresh_db
):
    """A forecast automation set up through the CLI, on an asset of the prosumer account."""
    from flexmeasures.cli.data_add import add_automation

    sensor = setup_fresh_test_forecast_data["solar-sensor"]
    prosumer = fresh_db.session.get(
        User, setup_roles_users_fresh_db["Test Prosumer User"]
    )
    sensor.generic_asset.account_id = prosumer.account_id
    fresh_db.session.commit()
    result = app.test_cli_runner().invoke(
        add_automation,
        to_flags(
            {
                "asset": sensor.generic_asset_id,
                "name": "Solar forecasts",
                "cron": "0 1 * * *",
                "timezone": "UTC",
                "sensor": sensor.id,
                "duration": "PT2H",
            }
        ),
    )
    assert result.exit_code == 0, result.output
    return fresh_db.session.scalars(select(Automation)).one()


def user(db, username: str) -> User:
    return db.session.scalars(select(User).filter_by(username=username)).one()


def run_as(db, automation: Automation, username: str) -> Automation:
    update_automation(automation, run_as_user_id=user(db, username).id, origin="test")
    db.session.commit()
    return automation


def run_as_a_user_lacking_access(db, automation: Automation) -> Automation:
    """Have the automation run as a user of another organisation, as when its run user lost access after the runs were handed to them.

    Naming such a user in an edit is refused, so the run user is set directly, and the status worked out as an edit would.
    """
    automation.execution_user_id = user(db, "Test Dummy User").id
    refresh_automation_status(automation)
    db.session.commit()
    return automation


def a_run(db, automation: Automation, revision: int | None = None) -> AutomationRun:
    # Each run of an automation is due an hour after the one before, as a run per occurrence is all there can be.
    earlier_runs = len(
        db.session.scalars(
            select(AutomationRun.id).filter_by(automation_id=automation.id)
        ).all()
    )
    run = AutomationRun(
        automation=automation,
        scheduled_at=datetime(2026, 8, 5, 1, 0, tzinfo=timezone.utc)
        + timedelta(hours=earlier_runs),
        revision=automation.revision if revision is None else revision,
        automation_type=automation.type,
        generator_id=automation.generator_id,
        parameters=dict(automation.parameters),
        dispatch_state="claimed",
        execution_state="pending",
        attempt_count=1,
    )
    db.session.add(run)
    db.session.commit()
    return run


def test_a_new_automation_can_run(forecast_automation):
    assert forecast_automation.status == "ok"
    assert forecast_automation.status_reason is None
    assert forecast_automation.status_changed_at is not None


def test_runs_are_refused_while_the_run_user_is_inactive(fresh_db, forecast_automation):
    automation = run_as(fresh_db, forecast_automation, "Test Prosumer User")
    assert automation.status == "ok"

    user(fresh_db, "Test Prosumer User").active = False
    status = assess_automation_status(automation)

    assert status.status == "runs-refused"
    assert status.reason == "run-user-inactive"
    assert "Test Prosumer User" in status.message
    assert "missing or inactive" in status.message


def test_runs_are_refused_when_the_run_user_lacks_access(fresh_db, forecast_automation):
    automation = run_as_a_user_lacking_access(fresh_db, forecast_automation)

    assert automation.status == "runs-refused"
    assert automation.status_reason == "run-user-lacks-access"
    assert "Test Dummy User" in automation.status_message


def test_runs_are_refused_without_the_plugin_of_the_automation_type(
    fresh_db, forecast_automation
):
    forecast_automation.type = "uninstalled-plugin-type"
    status = assess_automation_status(forecast_automation)
    assert status.status == "runs-refused"
    assert status.reason == "plugin-unavailable"
    assert "uninstalled-plugin-type" in status.message


def test_runs_are_refused_without_the_plugin_of_the_data_generator(
    fresh_db, forecast_automation
):
    """An automation set up through the CLI runs as nobody, and still has its data generator checked."""
    generator = forecast_automation.generator
    generator.model = "UninstalledForecaster"
    generator._data_generator = None
    status = assess_automation_status(forecast_automation)
    assert status.status == "runs-refused"
    assert status.reason == "plugin-unavailable"
    assert "UninstalledForecaster" in status.message


def test_deleting_a_sensor_refuses_the_runs_of_the_automations_involving_it(
    app, fresh_db, forecast_automation, setup_fresh_test_forecast_data
):
    from flexmeasures.cli.data_delete import delete_sensor

    sensor = setup_fresh_test_forecast_data["solar-sensor"]
    result = app.test_cli_runner().invoke(
        delete_sensor, ["--id", str(sensor.id)], input="y\n"
    )
    assert result.exit_code == 0, result.output

    automation = fresh_db.session.get(Automation, forecast_automation.id)
    assert automation.status == "runs-refused"
    assert automation.status_reason == "definition-invalid"


def test_a_run_that_queued_its_jobs_marks_the_automation_as_able_to_run(
    fresh_db, forecast_automation
):
    forecast_automation.status = "unknown"
    fresh_db.session.commit()

    mark_automation_run_dispatch_queued(a_run(fresh_db, forecast_automation).id)

    assert forecast_automation.status == "ok"


def test_a_run_planned_before_an_edit_leaves_the_status_alone(
    fresh_db, forecast_automation
):
    forecast_automation.status = "unknown"
    forecast_automation.revision += 1
    fresh_db.session.commit()

    mark_automation_run_dispatch_queued(
        a_run(fresh_db, forecast_automation, revision=1).id
    )

    assert forecast_automation.status == "unknown"


def test_a_run_refused_at_dispatch_records_why(fresh_db, forecast_automation):
    from flexmeasures.data.automations import RunsRefused

    automation = run_as(fresh_db, forecast_automation, "Test Prosumer User")
    run = a_run(fresh_db, automation)
    user(fresh_db, "Test Prosumer User").active = False
    fresh_db.session.commit()

    mark_automation_run_dispatch_failed(
        run.id, None, RunsRefused("refused", automation.id, "run-user-inactive")
    )

    automation = fresh_db.session.get(Automation, automation.id)
    assert automation.status == "runs-refused"
    assert automation.status_reason == "run-user-inactive"
    # The record of the failure itself is kept.
    assert fresh_db.session.get(AutomationRun, run.id).last_error_type == "RunsRefused"


def test_a_dispatch_failing_for_another_reason_keeps_the_automation_able_to_run(
    fresh_db, forecast_automation
):
    """Redis being down says nothing about whether runs can start."""
    run = a_run(fresh_db, forecast_automation)

    mark_automation_run_dispatch_failed(run.id, None, ConnectionError("Redis down"))

    assert fresh_db.session.get(Automation, forecast_automation.id).status == "ok"


def test_taking_over_the_runs_clears_the_refusal(fresh_db, forecast_automation):
    automation = run_as_a_user_lacking_access(fresh_db, forecast_automation)
    assert automation.status == "runs-refused"

    automation = run_as(fresh_db, automation, "Test Prosumer User")

    assert automation.status == "ok"
    assert automation.status_reason is None
    assert automation.status_message is None


def test_an_unchanged_status_keeps_when_it_changed(fresh_db, forecast_automation):
    changed_at = forecast_automation.status_changed_at
    refresh_automation_status(forecast_automation)
    assert forecast_automation.status_changed_at == changed_at


def test_deleting_the_run_user_refuses_the_runs(app, fresh_db, forecast_automation):
    from flexmeasures.cli.data_delete import delete_a_user

    automation = run_as(fresh_db, forecast_automation, "Test Prosumer User")
    result = app.test_cli_runner().invoke(
        delete_a_user, ["--email", "test_prosumer_user@seita.nl", "--force"]
    )
    assert result.exit_code == 0, result.output

    automation = fresh_db.session.get(Automation, automation.id)
    assert automation.status == "runs-refused"
    assert automation.status_reason == "run-user-inactive"


@pytest.mark.parametrize(
    "run_user_active, expected_status, expected_reason",
    [(True, "ok", None), (False, "runs-refused", "run-user-inactive")],
)
def test_a_runner_slot_works_out_the_status_of_automations_made_before_it_existed(
    app,
    fresh_db,
    forecast_automation,
    run_user_active,
    expected_status,
    expected_reason,
):
    """Automations made before the migration that added the status start as unknown, also inactive ones, and the next runner slot works theirs out, once."""
    from flexmeasures.cli.jobs import run_automations

    automation = run_as(fresh_db, forecast_automation, "Test Prosumer User")
    user(fresh_db, "Test Prosumer User").active = run_user_active
    automation.active = False
    automation.status, automation.status_reason, automation.status_message = (
        "unknown",
        None,
        None,
    )
    automation.status_changed_at = None
    fresh_db.session.commit()

    result = app.test_cli_runner().invoke(run_automations)
    assert result.exit_code == 0, result.output
    assert "Worked out the status of 1 automation that had none yet." in result.output

    automation = fresh_db.session.get(Automation, automation.id)
    assert automation.status == expected_status
    assert automation.status_reason == expected_reason
    assert automation.status_changed_at is not None

    # Later slots find none left to work out.
    result = app.test_cli_runner().invoke(run_automations)
    assert result.exit_code == 0, result.output
    assert "Worked out the status" not in result.output


def test_cli_shows_why_runs_are_refused(app, fresh_db, forecast_automation):
    from flexmeasures.cli.data_show import list_automations

    run_as_a_user_lacking_access(fresh_db, forecast_automation)

    listing = app.test_cli_runner().invoke(list_automations)
    assert listing.exit_code == 0, listing.output
    assert "runs-refused (run-user-lacks-access)" in listing.output

    details = app.test_cli_runner().invoke(
        list_automations, ["--id", str(forecast_automation.id)]
    )
    assert details.exit_code == 0, details.output
    assert "Test Dummy User" in details.output.split("Status")[1]


def test_a_status_check_breaking_the_session_does_not_hide_the_dispatch_failure(
    app, fresh_db, forecast_automation, monkeypatch
):
    """A database error while working out the status must not replace the failure it follows, nor skip what comes after it, such as the critical-failure hooks."""
    from flexmeasures.data.services import automation_status, automations

    def break_the_session(automation):
        # A failed flush leaves the session refusing to commit until it is rolled back.
        automation.name = None
        fresh_db.session.flush()

    monkeypatch.setattr(
        automation_status, "refresh_automation_status", break_the_session
    )
    hooked = []
    monkeypatch.setattr(
        automations,
        "_dispatch_was_given_up",
        lambda run: hooked.append(run.id) or False,
    )
    run = a_run(fresh_db, forecast_automation)

    mark_automation_run_dispatch_failed(run.id, None, ConnectionError("Redis down"))

    assert run.id in hooked
    fresh_db.session.rollback()
    assert (
        fresh_db.session.get(AutomationRun, run.id).last_error_type == "ConnectionError"
    )


MISSING_PRICE = ValueError("Missing consumption price for commodity 'electricity'.")


def a_queued_run(db, automation: Automation) -> AutomationRun:
    """A run whose one job was queued, and has yet to end."""
    run = a_run(db, automation)
    run.dispatch_state = "queued"
    db.session.add(
        AutomationRunJob(
            run=run,
            logical_job_key="cycle-001",
            rq_job_id=f"automation-run-{run.id}-cycle-001",
            queue="forecasting",
            kind="forecast-cycle",
            status="queued",
            depends_on=[],
            payload={},
        )
    )
    db.session.commit()
    return run


def a_failed_run(db, automation: Automation) -> AutomationRun:
    run = a_queued_run(db, automation)
    record_automation_job_failed(run.id, "cycle-001", MISSING_PRICE)
    return run


def a_succeeded_run(db, automation: Automation) -> AutomationRun:
    run = a_queued_run(db, automation)
    record_automation_job_succeeded(run.id, "cycle-001")
    return run


def test_a_failed_job_marks_the_runs_as_failing(fresh_db, forecast_automation):
    """Runs that start, but whose jobs fail, say on a schedule's missing price, mark the automation as failing, saying on what."""
    a_failed_run(fresh_db, forecast_automation)

    assert forecast_automation.status == "runs-failing"
    assert forecast_automation.status_reason == "jobs-failed"
    assert forecast_automation.status_message == (
        "Its latest run failed on ValueError: Missing consumption price for commodity 'electricity'."
    )


def test_a_run_that_works_clears_the_failure(fresh_db, forecast_automation):
    a_failed_run(fresh_db, forecast_automation)

    a_succeeded_run(fresh_db, forecast_automation)

    assert forecast_automation.status == "ok"
    assert forecast_automation.status_reason is None


def test_failing_runs_stay_failing_until_a_run_works(fresh_db, forecast_automation):
    """Neither queuing the next run, nor an event that has the status worked out anew, says the runs work again."""
    a_failed_run(fresh_db, forecast_automation)
    since = forecast_automation.status_changed_at

    mark_automation_run_dispatch_queued(a_run(fresh_db, forecast_automation).id)
    assert forecast_automation.status == "runs-failing"
    refresh_automation_status(forecast_automation)
    assert forecast_automation.status == "runs-failing"
    # A next run failing on the same error keeps when the runs started failing.
    a_failed_run(fresh_db, forecast_automation)
    assert forecast_automation.status_changed_at == since


def test_a_new_revision_clears_the_failure(fresh_db, forecast_automation):
    """An edit that starts a new revision may have fixed what the runs failed on, while a rename cannot have."""
    a_failed_run(fresh_db, forecast_automation)

    update_automation(forecast_automation, name="Renamed", origin="test")
    assert forecast_automation.status == "runs-failing"
    update_automation(forecast_automation, cronstr="0 2 * * *", origin="test")
    assert forecast_automation.status == "ok"


def test_a_run_ending_after_a_later_one_leaves_the_status_alone(
    fresh_db, forecast_automation
):
    earlier = a_queued_run(fresh_db, forecast_automation)
    a_succeeded_run(fresh_db, forecast_automation)

    record_automation_job_failed(earlier.id, "cycle-001", MISSING_PRICE)

    assert forecast_automation.status == "ok"


def test_a_job_ending_leaves_refused_runs_refused(fresh_db, forecast_automation):
    """Jobs queued before the runs were refused can still end after, which says nothing about whether new runs can start."""
    run = a_queued_run(fresh_db, forecast_automation)
    run_as_a_user_lacking_access(fresh_db, forecast_automation)
    dummy = user(fresh_db, "Test Dummy User")
    dummy.active = False
    refresh_automation_status(forecast_automation)
    fresh_db.session.commit()
    assert forecast_automation.status == "runs-refused"

    record_automation_job_succeeded(run.id, "cycle-001")

    assert forecast_automation.status == "runs-refused"


def test_a_status_check_breaking_the_session_does_not_hide_the_job_failure(
    fresh_db, forecast_automation, monkeypatch
):
    """A database error while working out the status must not lose the record of the job's failure, nor skip the critical-failure hooks."""
    from flexmeasures.data.services import automation_failure_hooks, automation_status

    def break_the_session(run):
        # A failed flush leaves the session refusing to commit until it is rolled back.
        run.automation.name = None
        fresh_db.session.flush()

    monkeypatch.setattr(automation_status, "note_run_executed", break_the_session)
    hooked = []
    monkeypatch.setattr(
        automation_failure_hooks,
        "notify_critical_automation_failure",
        lambda run, stage: hooked.append(run.id),
    )
    run = a_queued_run(fresh_db, forecast_automation)

    record_automation_job_failed(run.id, "cycle-001", MISSING_PRICE)

    assert run.id in hooked
    fresh_db.session.rollback()
    assert fresh_db.session.get(AutomationRun, run.id).execution_state == "failed"
