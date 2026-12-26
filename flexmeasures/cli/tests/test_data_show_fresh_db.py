from datetime import datetime, timedelta, timezone
import time

import pytest

from flexmeasures.cli.tests.utils import check_command_ran_without_error


def test_list_plans(app, fresh_db):
    from flexmeasures.cli.data_show import list_plans
    from flexmeasures.data.models.user import Plan

    db = fresh_db
    db.session.add(
        Plan(
            name="Pro",
            trigger_rate_limit="60 per 5 minutes",
            max_assets=200,
            legacy=True,
        )
    )
    db.session.commit()

    runner = app.test_cli_runner()
    result = runner.invoke(list_plans)

    check_command_ran_without_error(result)
    assert "All plans on this" in result.output
    for expected in ("Pro", "60 per 5 minutes"):
        assert expected in result.output
    assert "Max active users" in result.output
    assert "Max assets" in result.output
    assert "200" in result.output


def test_list_plans_without_any_plan(app, fresh_db):
    from flexmeasures.cli.data_show import list_plans

    runner = app.test_cli_runner()
    result = runner.invoke(list_plans)

    assert result.exit_code != 0
    assert "No plans created yet" in result.output


def test_show_accounts(app, fresh_db, setup_accounts_fresh_db):
    from flexmeasures.cli.data_show import show_account

    fresh_db.session.flush()  # get IDs in DB

    runner = app.test_cli_runner()
    result = runner.invoke(
        show_account, ["--id", setup_accounts_fresh_db["Prosumer"].id]
    )

    assert "Account Test Prosumer Account" in result.output
    assert "No users in account" in result.output
    assert "Plan: No plan (server defaults apply)\n------\n" in result.output
    assert (
        f'Default API rate limit: {app.config["FLEXMEASURES_API_DEFAULT_RATE_LIMIT"]}'
        in result.output
    )
    assert (
        f'Trigger rate limit: {app.config["FLEXMEASURES_API_TRIGGER_RATE_LIMIT"]}'
        in result.output
    )
    assert result.output.index("Plan:") < result.output.index("No users in account")
    check_command_ran_without_error(result)


@pytest.mark.parametrize("system_timezone", ["UTC", "America/New_York", "Asia/Seoul"])
def test_show_account_logins_ignore_the_system_timezone(
    app, fresh_db, setup_roles_users_fresh_db, monkeypatch, system_timezone
):
    """How long ago users logged in does not depend on the timezone of the operating system."""
    from flexmeasures.cli.data_show import show_account
    from flexmeasures.data.models.user import User

    user = fresh_db.session.get(User, setup_roles_users_fresh_db["Test Prosumer User"])
    user.last_login_at = datetime.now(timezone.utc) - timedelta(hours=2, minutes=5)
    user.last_seen_at = datetime.now(timezone.utc) - timedelta(minutes=65)
    fresh_db.session.commit()

    monkeypatch.setenv("TZ", system_timezone)
    time.tzset()
    try:
        result = app.test_cli_runner().invoke(
            show_account, ["--id", str(user.account_id)]
        )
    finally:
        monkeypatch.undo()
        time.tzset()

    check_command_ran_without_error(result)
    [row] = [line for line in result.output.splitlines() if user.email in line]
    assert "2 hours ago" in row
    assert "an hour ago" in row
