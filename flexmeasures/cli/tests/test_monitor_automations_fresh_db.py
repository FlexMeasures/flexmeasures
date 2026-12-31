"""Tests for `flexmeasures monitor automations`, which emails a digest of failed automation runs."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, select

from flexmeasures.cli.tests.utils import to_flags
from flexmeasures.data.models.automations import Automation, AutomationRun
from flexmeasures.data.services.automations import (
    AUTOMATION_RUN_MAX_DISPATCH_ATTEMPTS,
    record_automation_job_started,
)

RECIPIENT = "ops@example.test"
DUE_AT = datetime(2026, 8, 5, 1, 0, tzinfo=timezone.utc)


@pytest.fixture(scope="function")
def clean_redis(app):
    app.redis_connection.flushdb()
    yield
    app.redis_connection.flushdb()


@pytest.fixture()
def forecast_automation(
    app, fresh_db, clean_redis, setup_fresh_test_forecast_data, freeze_server_now
):
    """Create a forecast automation which is due at the frozen minute."""
    from flexmeasures.cli.data_add import add_automation

    freeze_server_now(DUE_AT - timedelta(minutes=2))
    sensor = setup_fresh_test_forecast_data["solar-sensor"]
    result = app.test_cli_runner().invoke(
        add_automation,
        to_flags(
            {
                "asset": sensor.generic_asset_id,
                "name": "Monitored forecasts",
                "cron": "0 1 * * *",
                "timezone": "UTC",
                "sensor": sensor.id,
                "duration": "PT2H",
                "forecast-frequency": "PT1H",
                "max-forecast-horizon": "PT2H",
                "retrain-frequency": "PT1H",
            }
        ),
    )
    assert result.exit_code == 0, result.output
    freeze_server_now(DUE_AT)
    return fresh_db.session.scalars(select(Automation)).one()


# An error that users can do something about, as a run records it.
MISSING_DATA = dict(
    last_error_type="NotEnoughDataException",
    last_error_message="Sensor inverter power (ID: 512)_target has 80.0% missing values which exceeds the allowed threshold of 50.0%",
)


def run_automations(app, exit_code: int = 0):
    from flexmeasures.cli.jobs import run_automations as run_automations_command

    result = app.test_cli_runner().invoke(run_automations_command)
    assert result.exit_code == exit_code, result.output


def monitor(app, *args: str):
    """Run the monitor, returning its result and the emails it sent."""
    from flexmeasures.cli.monitor import monitor_automations

    with app.mail.record_messages() as outbox:
        result = app.test_cli_runner().invoke(
            monitor_automations, ["--recipient", RECIPIENT, *args]
        )
    return result, outbox


def perform_job(app, intent):
    from rq import SimpleWorker

    queue = app.queues["forecasting"]
    worker = SimpleWorker([queue], connection=queue.connection)
    worker.execute_job(queue.fetch_job(intent.rq_job_id), queue)


def add_run(
    db, automation: Automation, scheduled_at: datetime, **columns
) -> AutomationRun:
    """Record a run of the automation in whatever state the test needs, dispatched by default."""
    columns = {
        "automation_type": automation.type,
        "dispatch_state": "queued",
        "dispatch_completed_at": scheduled_at,
        "execution_state": "pending",
        "attempt_count": 1,
        **columns,
    }
    run = AutomationRun(
        automation=automation,
        scheduled_at=scheduled_at,
        revision=automation.revision,
        generator_id=automation.generator_id,
        parameters={},
        plan={},
        **columns,
    )
    db.session.add(run)
    db.session.commit()
    return run


def test_a_failed_forecast_is_reported_once(app, fresh_db, forecast_automation):
    """A forecast run whose job failed on the worker is emailed about, and only the first time the monitor runs."""
    run_automations(app)
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    queue = app.queues["forecasting"]
    wrap_up = next(i for i in run.job_intents if i.kind == "forecast-wrap-up")
    cycle = next(i for i in run.job_intents if i.kind == "forecast-cycle")
    # Make the wrap-up job fail by taking away one of the cycle jobs it reports on.
    queue.fetch_job(cycle.rq_job_id).delete()
    perform_job(app, wrap_up)
    fresh_db.session.refresh(run)
    assert run.execution_state == "failed"

    result, outbox = monitor(app)

    assert result.exit_code == 0, result.output
    assert len(outbox) == 1
    assert outbox[0].bcc == [RECIPIENT]
    assert outbox[0].subject == "Failed runs of 1 automation(s)"
    body = outbox[0].body
    assert (
        f"Automation {forecast_automation.id} 'Monitored forecasts' (forecasting)"
        in body
    )
    assert "failed once (execution failed: 1), last at 2026-08-05 01:00 UTC" in body
    assert f"last error: {run.last_error_type}" in body
    fresh_db.session.refresh(run)
    assert run.alerted_at == DUE_AT

    result, outbox = monitor(app)

    assert result.exit_code == 0, result.output
    assert outbox == []
    assert "All good" in result.output


def test_a_running_forecast_is_reported_once_it_is_stuck(
    app, fresh_db, forecast_automation, freeze_server_now
):
    """A forecast run which started executing is reported once it has been at it for longer than the configured threshold."""
    run_automations(app)
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    # The wrap-up job succeeds while the cycle jobs have not run, so the run keeps executing.
    perform_job(app, next(i for i in run.job_intents if i.kind == "forecast-wrap-up"))
    fresh_db.session.refresh(run)
    assert run.execution_state == "running"

    freeze_server_now(DUE_AT + timedelta(hours=5, minutes=59))
    result, outbox = monitor(app)
    assert result.exit_code == 0, result.output
    assert outbox == []

    freeze_server_now(DUE_AT + timedelta(hours=6))
    result, outbox = monitor(app)
    assert result.exit_code == 0, result.output
    assert len(outbox) == 1
    assert "failed once (stuck: 1)" in outbox[0].body
    assert "last error" not in outbox[0].body


def test_the_stuck_threshold_comes_from_the_config_or_the_command_line(
    app, fresh_db, forecast_automation, freeze_server_now, monkeypatch
):
    """The command-line option overrides the configured threshold, which overrides the default of six hours."""
    stuck_since = DUE_AT - timedelta(hours=2)
    add_run(
        fresh_db,
        forecast_automation,
        stuck_since,
        execution_state="running",
        execution_started_at=stuck_since,
    )

    result, outbox = monitor(app, "--stuck-after-minutes", "180")
    assert result.exit_code == 0, result.output
    assert outbox == []

    monkeypatch.setitem(
        app.config, "FLEXMEASURES_MONITOR_AUTOMATIONS_STUCK_AFTER", timedelta(hours=1)
    )
    result, outbox = monitor(app, "--stuck-after-minutes", "180")
    assert result.exit_code == 0, result.output
    assert outbox == []

    result, outbox = monitor(app)
    assert result.exit_code == 0, result.output
    assert len(outbox) == 1
    assert "longer than 1 hour" in outbox[0].body


def test_a_forecast_dispatch_is_reported_once_its_attempts_are_used_up(
    app, fresh_db, forecast_automation, freeze_server_now, mocker
):
    """A forecast run whose dispatch failed is retried, so it is only reported once it will not be tried again."""
    from flexmeasures.data.services.automations import (
        AUTOMATION_RUN_MAX_DISPATCH_ATTEMPTS,
    )

    mocker.patch.object(
        app.queues["forecasting"],
        "enqueue_job",
        side_effect=RuntimeError("redis unavailable"),
    )
    run_automations(app, exit_code=1)
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    assert run.dispatch_state == "failed"

    result, outbox = monitor(app)
    assert result.exit_code == 0, result.output
    assert outbox == []

    # Each attempt waits longer than the last, so stepping an hour ahead each time takes them all.
    for attempt_no in range(2, AUTOMATION_RUN_MAX_DISPATCH_ATTEMPTS + 1):
        freeze_server_now(DUE_AT + timedelta(hours=attempt_no))
        result, outbox = monitor(app)
        assert outbox == [], f"reported before attempt {attempt_no}"
        run_automations(app, exit_code=1)
    fresh_db.session.refresh(run)
    assert run.attempt_count == AUTOMATION_RUN_MAX_DISPATCH_ATTEMPTS

    result, outbox = monitor(app)
    assert result.exit_code == 0, result.output
    assert len(outbox) == 1
    assert "failed once (dispatch failed: 1)" in outbox[0].body
    assert "last error: RuntimeError: redis unavailable" in outbox[0].body


def test_which_runs_count_as_failed(fresh_db, forecast_automation):
    """Failures are judged the same way for every automation type, except that a run of a type whose plugin is gone is not dispatched again."""
    from flexmeasures.data.services.automation_monitoring import (
        get_unalerted_failed_automation_runs,
    )

    def add(minute: int, **columns) -> AutomationRun:
        return add_run(
            fresh_db, forecast_automation, DUE_AT - timedelta(minutes=minute), **columns
        )

    expected = {
        add(1, execution_state="failed").id: "execution failed",
        add(
            2,
            execution_state="running",
            execution_started_at=DUE_AT - timedelta(hours=7),
        ).id: "stuck",
        # A schedule run is dispatched again until its attempts are used up.
        add(
            3,
            automation_type="scheduling",
            dispatch_state="failed",
            dispatch_completed_at=None,
            attempt_count=AUTOMATION_RUN_MAX_DISPATCH_ATTEMPTS,
            claim_expires_at=DUE_AT + timedelta(minutes=1),
        ).id: "dispatch failed",
        # A runner which died mid-dispatch leaves its claim behind, until its lease runs out.
        add(
            4,
            automation_type="gone-plugin",
            dispatch_state="claimed",
            dispatch_completed_at=None,
            claim_owner="runner:dead",
            claim_expires_at=DUE_AT - timedelta(minutes=1),
        ).id: "dispatch failed",
        # Its jobs were queued over half an hour ago, and no worker started any of them.
        add(
            12, first_enqueued_at=DUE_AT - timedelta(minutes=31)
        ).id: "jobs not started",
    }
    not_failed = [
        add(5, execution_state="succeeded"),
        add(
            6,
            execution_state="running",
            execution_started_at=DUE_AT - timedelta(hours=5),
        ),
        # A forecast run with attempts to spare will be dispatched again.
        add(7, dispatch_state="failed", dispatch_completed_at=None),
        # So will a schedule run, and a report run.
        add(
            16,
            automation_type="reporting",
            dispatch_state="failed",
            dispatch_completed_at=None,
            attempt_count=1,
        ),
        add(
            11,
            automation_type="scheduling",
            dispatch_state="failed",
            dispatch_completed_at=None,
            attempt_count=1,
        ),
        # A runner is still dispatching this one.
        add(
            8,
            automation_type="scheduling",
            dispatch_state="claimed",
            dispatch_completed_at=None,
            claim_owner="runner:alive",
            claim_expires_at=DUE_AT + timedelta(minutes=5),
        ),
        add(9, execution_state="failed", alerted_at=DUE_AT - timedelta(hours=1)),
        # Its jobs have not waited for a worker for long enough to count.
        add(13, first_enqueued_at=DUE_AT - timedelta(minutes=29)),
        # A worker started its jobs.
        add(
            14,
            first_enqueued_at=DUE_AT - timedelta(hours=2),
            execution_state="running",
            execution_started_at=DUE_AT - timedelta(hours=1),
        ),
        add(
            15,
            first_enqueued_at=DUE_AT - timedelta(hours=2),
            execution_state="succeeded",
            execution_started_at=DUE_AT - timedelta(hours=1),
        ),
        # A run waiting for the runs of other automations is not dispatched yet, and nobody holds a claim on it.
        add(
            10,
            automation_type="scheduling",
            dispatch_state="waiting",
            dispatch_completed_at=None,
            execution_state="skipped",
        ),
    ]

    failed_runs = get_unalerted_failed_automation_runs(timedelta(hours=6), now=DUE_AT)

    assert {f.run.id: f.reason for f in failed_runs} == expected
    assert not {run.id for run in not_failed} & {f.run.id for f in failed_runs}


def test_repeated_failures_are_collapsed_per_automation(
    app, fresh_db, forecast_automation
):
    """An automation which failed several times takes up one entry, naming its latest failure and error."""
    for hours_ago, error in ((3, "first"), (1, "latest"), (2, "middle")):
        add_run(
            fresh_db,
            forecast_automation,
            DUE_AT - timedelta(hours=hours_ago),
            execution_state="failed",
            last_error_type="ValueError",
            last_error_message=error,
        )
    add_run(
        fresh_db,
        forecast_automation,
        DUE_AT - timedelta(minutes=30),
        automation_type="scheduling",
        dispatch_state="failed",
        dispatch_completed_at=None,
        # Its attempts are used up, so it will not be dispatched again.
        attempt_count=AUTOMATION_RUN_MAX_DISPATCH_ATTEMPTS,
    )

    result, outbox = monitor(app)

    assert result.exit_code == 0, result.output
    assert len(outbox) == 1
    body = outbox[0].body
    assert body.count(f"Automation {forecast_automation.id} ") == 1
    assert (
        "failed 4 times (execution failed: 3, dispatch failed: 1), first at 2026-08-04 22:00 UTC, last at 2026-08-05 00:30 UTC"
        in body
    )
    # The dispatch failure recorded no error, so the latest error is that of the latest failed execution.
    assert "last error: ValueError: latest" in body
    assert all(
        run.alerted_at is not None
        for run in fresh_db.session.scalars(select(AutomationRun))
    )


def test_without_recipients_nothing_is_marked_as_reported(
    app, fresh_db, forecast_automation, monkeypatch
):
    """Without anyone to email, the monitor refuses to run, rather than marking runs as reported that nobody heard of."""
    from flexmeasures.cli.monitor import monitor_automations

    monkeypatch.setitem(
        app.config, "FLEXMEASURES_DEFAULT_MONITORING_MAIL_RECIPIENTS", []
    )
    monkeypatch.setitem(app.config, "FLEXMEASURES_MONITORING_MAIL_RECIPIENTS", [])
    run = add_run(fresh_db, forecast_automation, DUE_AT, execution_state="failed")

    result = app.test_cli_runner().invoke(monitor_automations)

    assert result.exit_code == 2
    assert "Nobody to send the digest to" in result.output
    fresh_db.session.refresh(run)
    assert run.alerted_at is None


@pytest.fixture()
def automations_per_organisation(fresh_db, setup_roles_users_fresh_db):
    """Create one automation on an asset of the prosumer organisation, one on an asset of the consultancy client, and one on a public asset.

    Also subscribe the prosumer account admin to the prosumer account and both consultants to the client account,
    and add the users who should not hear about any of them: an inactive account admin and one without an email address.
    """
    from flexmeasures.data.models.automations import AutomationMonitoring
    from flexmeasures.data.models.data_sources import DataSource
    from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType
    from flexmeasures.data.models.user import Account, Role, User

    accounts = {
        account.name: account for account in fresh_db.session.scalars(select(Account))
    }
    account_admin = fresh_db.session.scalars(
        select(Role).filter_by(name="account-admin")
    ).one()
    users = {user.email: user for user in fresh_db.session.scalars(select(User))}
    # The consultancy client gets an account admin of its own.
    users["test_consultant_client@seita.nl"].roles.append(account_admin)
    for email, account_name in (
        ("test_prosumer_user_2@seita.nl", "Test Prosumer Account"),
        ("test_consultant@seita.nl", "Test ConsultancyClient Account"),
        ("test_consultant_client@seita.nl", "Test ConsultancyClient Account"),
    ):
        fresh_db.session.add(
            AutomationMonitoring(
                user_id=users[email].id, account_id=accounts[account_name].id
            )
        )
    for email, active in (
        ("inactive_prosumer_admin@seita.nl", False),
        (None, True),
        ("", True),
    ):
        fresh_db.session.add(
            User(
                username=f"Prosumer admin {email!r} {active}",
                email=email,
                active=active,
                account=accounts["Test Prosumer Account"],
                roles=[account_admin],
                fs_uniquifier=uuid.uuid4().hex,
            )
        )
    asset_type = GenericAssetType(name="site")
    generator = DataSource(name="Monitored forecaster", type="forecaster")
    automations = {}
    for key, owner in (
        ("prosumer", accounts["Test Prosumer Account"]),
        ("client", accounts["Test ConsultancyClient Account"]),
        ("public", None),
    ):
        asset = GenericAsset(
            name=f"{key} site", generic_asset_type=asset_type, owner=owner
        )
        automations[key] = Automation(
            asset=asset,
            name=f"{key} forecasts",
            cronstr="0 1 * * *",
            generator=generator,
        )
        fresh_db.session.add(automations[key])
    fresh_db.session.commit()
    for automation in automations.values():
        add_run(fresh_db, automation, DUE_AT, execution_state="failed", **MISSING_DATA)
    return automations


@pytest.fixture()
def automations_of_a_consultancy_and_its_client(fresh_db, automations_per_organisation):
    """Add a failing automation on an asset of the consultancy's own organisation, next to those of the fixture.

    The consultant may read it, as it is their own organisation, so the subscription is what decides whether it reaches their digest.
    """
    from flexmeasures.data.models.automations import Automation
    from flexmeasures.data.models.data_sources import DataSource
    from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType
    from flexmeasures.data.models.user import Account

    accounts = {
        account.name: account for account in fresh_db.session.scalars(select(Account))
    }
    asset_type = fresh_db.session.scalars(
        select(GenericAssetType).filter_by(name="site")
    ).one()
    generator = fresh_db.session.scalars(
        select(DataSource).filter_by(name="Monitored forecaster")
    ).one()
    automation = Automation(
        asset=GenericAsset(
            name="consultancy site",
            generic_asset_type=asset_type,
            owner=accounts["Test Consultancy Account"],
        ),
        name="consultancy forecasts",
        cronstr="0 1 * * *",
        generator=generator,
    )
    fresh_db.session.add(automation)
    fresh_db.session.commit()
    add_run(fresh_db, automation, DUE_AT, execution_state="failed", **MISSING_DATA)
    return automation


def emails_by_user(outbox) -> dict[str, str]:
    """Map each user who got their own digest to its body, leaving out the host's digest."""
    return {
        recipient: message.body
        for message in outbox
        if not message.bcc
        for recipient in message.recipients
    }


def test_users_hear_only_about_the_automations_they_may_read(
    app, fresh_db, automations_per_organisation
):
    """Subscribed users each get one digest, about their subscribed organisations' automations, while the host hears about all of them."""
    prosumer, client, public = (
        automations_per_organisation[key] for key in ("prosumer", "client", "public")
    )

    result, outbox = monitor(app)

    assert result.exit_code == 0, result.output
    host_digests = [message for message in outbox if message.bcc]
    assert len(host_digests) == 1
    assert host_digests[0].bcc == [RECIPIENT]
    for automation in (prosumer, client, public):
        assert f"Automation {automation.id} " in host_digests[0].body
    digests = emails_by_user(outbox)
    # Plain users, inactive users, users without an email address,
    # users of other organisations and users without a subscription hear nothing.
    assert set(digests) == {
        "test_prosumer_user_2@seita.nl",
        "test_consultant_client@seita.nl",
        "test_consultant@seita.nl",
    }
    assert len(outbox) == 1 + len(digests)
    assert f"'{prosumer.name}' on asset" in digests["test_prosumer_user_2@seita.nl"]
    for email in ("test_consultant_client@seita.nl", "test_consultant@seita.nl"):
        assert f"'{client.name}' on asset" in digests[email]
    for body in digests.values():
        assert body.count("' on asset '") == 1
        assert public.name not in body
        assert "on assets you look after" in body
        assert "check the logs" not in body
    assert "Sent a digest of failed automation runs to 3 user(s)." in result.output


def test_the_digest_line_names_the_organisations_id(
    app, fresh_db, automations_per_organisation
):
    """The line naming where an automation runs carries the organisation's id, so two organisations of the same name stay apart, in the host's digest as well as the user digests."""
    client = automations_per_organisation["client"]
    account = client.asset.owner
    where = f"of organisation '{account.name}' (id {account.id})"

    result, outbox = monitor(app)

    assert result.exit_code == 0, result.output
    host_digest = next(message for message in outbox if message.bcc)
    assert where in host_digest.body
    assert where in emails_by_user(outbox)["test_consultant_client@seita.nl"]


def test_a_consultant_hears_nothing_about_their_own_organisation_unless_subscribed(
    app,
    fresh_db,
    automations_per_organisation,
    automations_of_a_consultancy_and_its_client,
):
    """The consultant is subscribed to the client organisation only, so their own organisation's failure stays out of their digest, though they may read it."""
    client = automations_per_organisation["client"]
    own = automations_of_a_consultancy_and_its_client
    assert own.asset.owner.name == "Test Consultancy Account"

    result, outbox = monitor(app)

    assert result.exit_code == 0, result.output
    digests = emails_by_user(outbox)
    assert f"'{client.name}' on asset" in digests["test_consultant@seita.nl"]
    assert own.name not in digests["test_consultant@seita.nl"]
    # The host still hears about the new failure.
    assert f"Automation {own.id} " in next(
        message.body for message in outbox if message.bcc
    )


def test_a_consultant_subscribed_to_their_own_organisation_hears_about_it(
    app,
    fresh_db,
    automations_per_organisation,
    automations_of_a_consultancy_and_its_client,
):
    """Subscribing to their own organisation is how a consultant keeps hearing about it, and then the client's failures stay out instead."""
    from flexmeasures.data.models.user import Account, User
    from flexmeasures.data.services.automation_monitoring import (
        set_monitored_accounts,
    )

    client = automations_per_organisation["client"]
    own = automations_of_a_consultancy_and_its_client
    consultant = fresh_db.session.scalars(
        select(User).filter_by(email="test_consultant@seita.nl")
    ).one()
    own_account_id = fresh_db.session.scalars(
        select(Account.id).filter_by(name="Test Consultancy Account")
    ).one()
    set_monitored_accounts(consultant, [own_account_id])

    result, outbox = monitor(app)

    assert result.exit_code == 0, result.output
    digest = emails_by_user(outbox)["test_consultant@seita.nl"]
    assert f"'{own.name}' on asset" in digest
    assert client.name not in digest


def test_users_without_a_subscription_hear_nothing(
    app, fresh_db, automations_per_organisation
):
    """A user who unsubscribes from an account no longer gets a digest about its automations, and the runs still count as reported."""
    from flexmeasures.data.models.user import User
    from flexmeasures.data.services.automation_monitoring import set_monitored_accounts

    prosumer_admin = fresh_db.session.scalars(
        select(User).filter_by(email="test_prosumer_user_2@seita.nl")
    ).one()
    set_monitored_accounts(prosumer_admin, [])

    result, outbox = monitor(app)

    assert result.exit_code == 0, result.output
    assert outbox[0].bcc == [RECIPIENT]
    assert set(emails_by_user(outbox)) == {
        "test_consultant_client@seita.nl",
        "test_consultant@seita.nl",
    }
    assert all(
        run.alerted_at is not None
        for run in fresh_db.session.scalars(select(AutomationRun))
    )


def test_no_notify_users_sends_only_the_host_digest(
    app, fresh_db, automations_per_organisation
):
    """With --no-notify-users, only the host is told on that run, and the runs still count as reported."""
    result, outbox = monitor(app, "--no-notify-users")

    assert result.exit_code == 0, result.output
    assert len(outbox) == 1
    assert outbox[0].bcc == [RECIPIENT]
    assert emails_by_user(outbox) == {}
    assert "Sent a digest of failed automation runs to" not in result.output
    assert all(
        run.alerted_at is not None
        for run in fresh_db.session.scalars(select(AutomationRun))
    )


def test_a_consultant_who_lost_the_role_hears_nothing(
    app, fresh_db, automations_per_organisation
):
    """A subscription that rests on a role takes no effect once the role is gone, and stays, so it comes back with the role."""
    from flexmeasures.auth.policy import CONSULTANT_ROLE
    from flexmeasures.data.models.user import User
    from flexmeasures.data.services.automation_monitoring import (
        get_monitored_account_ids,
    )

    consultant = fresh_db.session.scalars(
        select(User).filter_by(email="test_consultant@seita.nl")
    ).one()
    client_account_id = automations_per_organisation["client"].asset.account_id
    consultant.flexmeasures_roles = [
        role for role in consultant.flexmeasures_roles if role.name != CONSULTANT_ROLE
    ]
    fresh_db.session.commit()

    result, outbox = monitor(app)

    assert result.exit_code == 0, result.output
    assert "test_consultant@seita.nl" not in emails_by_user(outbox)
    assert "Sent a digest of failed automation runs to 2 user(s)." in result.output
    assert get_monitored_account_ids(consultant) == {client_account_id}


def test_a_deactivated_subscriber_hears_nothing(
    app, fresh_db, automations_per_organisation
):
    """Deactivating a user takes them off the digest, though their subscription stays in the table."""
    from flexmeasures.data.models.user import User
    from flexmeasures.data.services.automation_monitoring import (
        get_monitored_account_ids,
    )

    prosumer_admin = fresh_db.session.scalars(
        select(User).filter_by(email="test_prosumer_user_2@seita.nl")
    ).one()
    prosumer_admin.active = False
    fresh_db.session.commit()

    result, outbox = monitor(app)

    assert result.exit_code == 0, result.output
    assert "test_prosumer_user_2@seita.nl" not in emails_by_user(outbox)
    assert get_monitored_account_ids(prosumer_admin) == {
        automations_per_organisation["prosumer"].asset.account_id
    }


def test_a_user_digest_that_cannot_be_sent_is_not_sent_again(
    app, fresh_db, automations_per_organisation, monkeypatch
):
    """Runs count as reported once the host is told, so a user digest that fails is logged, while the other users still get theirs."""
    from smtplib import SMTPRecipientsRefused

    send = app.mail.send

    def refuse_the_consultant(message):
        if message.recipients == ["test_consultant@seita.nl"]:
            raise SMTPRecipientsRefused({"test_consultant@seita.nl": (550, b"no")})
        send(message)

    monkeypatch.setattr(app.mail, "send", refuse_the_consultant)

    result, outbox = monitor(app)

    assert result.exit_code == 0, result.output
    assert set(emails_by_user(outbox)) == {
        "test_prosumer_user_2@seita.nl",
        "test_consultant_client@seita.nl",
    }
    assert "Sent a digest of failed automation runs to 2 user(s)." in result.output
    assert "Could not send a digest to test_consultant@seita.nl." in result.output
    assert all(
        run.alerted_at is not None
        for run in fresh_db.session.scalars(select(AutomationRun))
    )

    result, outbox = monitor(app)

    assert result.exit_code == 0, result.output
    assert outbox == []


def test_an_unmonitored_automation_is_reported_once_it_is_monitored_again(
    app, fresh_db, forecast_automation
):
    """The failed runs of an automation that opted out of monitoring are left out, until it opts back in."""
    forecast_automation.monitored = False
    fresh_db.session.commit()
    run = add_run(fresh_db, forecast_automation, DUE_AT, execution_state="failed")

    result, outbox = monitor(app)

    assert result.exit_code == 0, result.output
    assert outbox == []
    fresh_db.session.refresh(run)
    assert run.alerted_at is None

    forecast_automation.monitored = True
    fresh_db.session.commit()

    result, outbox = monitor(app)

    assert result.exit_code == 0, result.output
    assert len(outbox) == 1
    assert f"Automation {forecast_automation.id} " in outbox[0].body
    fresh_db.session.refresh(run)
    assert run.alerted_at == DUE_AT


def test_users_hear_nothing_about_an_unmonitored_automation(
    app, fresh_db, automations_per_organisation
):
    """Opting out of monitoring also keeps the automation out of the digests to subscribed users."""
    client = automations_per_organisation["client"]
    client.monitored = False
    fresh_db.session.commit()

    result, outbox = monitor(app)

    assert result.exit_code == 0, result.output
    assert f"Automation {client.id} " not in outbox[0].body
    digests = emails_by_user(outbox)
    assert set(digests) == {"test_prosumer_user_2@seita.nl"}
    for body in digests.values():
        assert f"Automation {client.id} " not in body


def test_the_digest_says_which_runs_failed_while_unmonitored(
    app, fresh_db, forecast_automation, freeze_server_now
):
    """Once monitoring is switched back on, the digest names the first failure and says how many runs failed while it was off."""
    from flexmeasures.data.services.automations import update_automation

    update_automation(forecast_automation, monitored=False, origin="test")
    fresh_db.session.commit()
    for hours_ago in (72, 48, 24):
        add_run(
            fresh_db,
            forecast_automation,
            DUE_AT - timedelta(hours=hours_ago),
            execution_state="failed",
        )
    switched_on_at = DUE_AT - timedelta(hours=2)
    freeze_server_now(switched_on_at)
    update_automation(forecast_automation, monitored=True, origin="test")
    fresh_db.session.commit()
    freeze_server_now(DUE_AT)
    # One more failure once it is monitored again.
    add_run(fresh_db, forecast_automation, DUE_AT, execution_state="failed")

    result, outbox = monitor(app)

    assert result.exit_code == 0, result.output
    body = outbox[0].body
    assert (
        "failed 4 times (execution failed: 4), first at 2026-08-02 01:00 UTC, last at 2026-08-05 01:00 UTC"
        in body
    )
    assert (
        "  3 of these failed while the automation was not monitored, before monitoring was switched back on at 2026-08-04 23:00 UTC"
        in body
    )


def test_the_digest_links_to_the_automation_once_the_base_url_is_set(
    app, fresh_db, forecast_automation, monkeypatch
):
    """With the server's own address configured, each automation in the digest links to its info on the Automations page."""
    add_run(fresh_db, forecast_automation, DUE_AT, execution_state="failed")
    link = f"/assets/{forecast_automation.asset_id}/automations?automation={forecast_automation.id}"

    result, outbox = monitor(app)

    assert result.exit_code == 0, result.output
    assert link not in outbox[0].body

    add_run(
        fresh_db,
        forecast_automation,
        DUE_AT - timedelta(hours=1),
        execution_state="failed",
    )
    monkeypatch.setitem(
        app.config, "FLEXMEASURES_BASE_URL", "https://ems.example.test/"
    )

    result, outbox = monitor(app)

    assert result.exit_code == 0, result.output
    assert f"  runs and jobs: https://ems.example.test{link}" in outbox[0].body


def test_digests_do_not_depend_on_the_order_users_are_processed_in(
    app, fresh_db, setup_accounts_fresh_db, setup_roles_users_fresh_db
):
    """A plain user and a consultant of one organisation each get the digest their subscription says, whichever of them has the lower user id.

    Regression test: the subscribable accounts were cached per account only, so the first candidate of an
    organisation decided the set for all users of it, and a consultant processed after a plain user of the
    same organisation heard about no client at all.
    """
    from flexmeasures.data.models.automations import AutomationMonitoring
    from flexmeasures.data.models.data_sources import DataSource
    from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType
    from flexmeasures.data.models.user import Account, AccountRole, Role, User

    consultant_role = fresh_db.session.scalars(
        select(Role).filter_by(name="consultant")
    ).one()
    member_role = fresh_db.session.scalars(
        select(Role).filter_by(name="account-member")
    ).one()
    consultancy = Account(
        name="Order Test Consultancy",
        account_roles=[
            fresh_db.session.scalars(
                select(AccountRole).filter_by(name="Consultancy")
            ).one()
        ],
    )
    fresh_db.session.add(consultancy)
    fresh_db.session.flush()
    client = Account(
        name="Order Test Client",
        account_roles=[
            fresh_db.session.scalars(
                select(AccountRole).filter_by(name="ConsultancyClient")
            ).one()
        ],
        consultancy_account_id=consultancy.id,
    )
    fresh_db.session.add(client)
    fresh_db.session.flush()
    # The plain user is created first, so it gets the lower id and is processed first.
    plain = User(
        username="Order test plain user",
        email="order_test_plain@seita.nl",
        account=consultancy,
        flexmeasures_roles=[member_role],
        active=True,
        fs_uniquifier=uuid.uuid4().hex,
    )
    consultant = User(
        username="Order test consultant",
        email="order_test_consultant@seita.nl",
        account=consultancy,
        flexmeasures_roles=[member_role, consultant_role],
        active=True,
        fs_uniquifier=uuid.uuid4().hex,
    )
    fresh_db.session.add_all([plain, consultant])
    fresh_db.session.flush()
    fresh_db.session.add_all(
        [
            AutomationMonitoring(user_id=plain.id, account_id=consultancy.id),
            AutomationMonitoring(user_id=consultant.id, account_id=client.id),
        ]
    )
    asset_type = GenericAssetType(name="order test site")
    generator = DataSource(name="Order test forecaster", type="forecaster")
    automations = {}
    for key, owner in (("consultancy", consultancy), ("client", client)):
        automation = Automation(
            asset=GenericAsset(
                name=f"order test {key} site",
                generic_asset_type=asset_type,
                owner=owner,
            ),
            name=f"order test {key} forecasts",
            cronstr="0 1 * * *",
            generator=generator,
        )
        automations[key] = automation
        fresh_db.session.add(automation)
    fresh_db.session.commit()
    for automation in automations.values():
        add_run(fresh_db, automation, DUE_AT, execution_state="failed", **MISSING_DATA)

    result, outbox = monitor(app)

    assert result.exit_code == 0, result.output
    digests = emails_by_user(outbox)
    consultant_digest = digests["order_test_consultant@seita.nl"]
    assert automations["client"].name in consultant_digest
    assert automations["consultancy"].name not in consultant_digest
    plain_digest = digests["order_test_plain@seita.nl"]
    assert automations["consultancy"].name in plain_digest
    assert automations["client"].name not in plain_digest


def test_admins_and_consultants_are_emailed_by_default_without_any_saved_choice(
    app, fresh_db, automations_per_organisation
):
    """No subscription rows at all: the role alone subscribes account admins to their own organisation and consultants to each client organisation, so new ones are covered from day one."""
    from flexmeasures.data.models.automations import AutomationMonitoring

    fresh_db.session.execute(delete(AutomationMonitoring))
    fresh_db.session.commit()
    prosumer, client, _public = (
        automations_per_organisation[key] for key in ("prosumer", "client", "public")
    )

    result, outbox = monitor(app)

    assert result.exit_code == 0, result.output
    digests = emails_by_user(outbox)
    assert f"'{prosumer.name}' on asset" in digests["test_prosumer_user_2@seita.nl"]
    assert f"'{client.name}' on asset" in digests["test_consultant@seita.nl"]
    assert f"'{client.name}' on asset" in digests["test_consultant_client@seita.nl"]
    # Plain users are subscribed to nothing by default.
    assert "test_prosumer_user@seita.nl" not in digests
    assert "test_prosumer_user_3@seita.nl" not in digests


def test_jobs_that_no_worker_started_are_reported_once_with_their_queue(
    app, fresh_db, forecast_automation, freeze_server_now
):
    """A run whose jobs were queued, but which no worker started for half an hour, is reported once, naming the queue its jobs wait in."""
    run_automations(app)
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    assert run.first_enqueued_at == DUE_AT
    assert {intent.queue for intent in run.job_intents} == {"forecasting"}

    freeze_server_now(DUE_AT + timedelta(minutes=29))
    result, outbox = monitor(app)
    assert result.exit_code == 0, result.output
    assert outbox == []

    freeze_server_now(DUE_AT + timedelta(minutes=30))
    result, outbox = monitor(app, "--not-started-after-minutes", "60")
    assert result.exit_code == 0, result.output
    assert outbox == []

    result, outbox = monitor(app)
    assert result.exit_code == 0, result.output
    assert len(outbox) == 1
    body = outbox[0].body
    assert "failed once (jobs not started: 1)" in body
    assert "no worker took the jobs on the 'forecasting' queue" in body
    assert "no worker started within 30 minutes" in body
    assert "Runs not dispatched" not in body
    fresh_db.session.refresh(run)
    assert run.alerted_at == DUE_AT + timedelta(minutes=30)

    result, outbox = monitor(app)
    assert result.exit_code == 0, result.output
    assert outbox == []


def test_a_run_reported_as_not_started_is_reported_again_if_it_fails_once_a_worker_took_it(
    app, fresh_db, forecast_automation, freeze_server_now
):
    """A run reported because no worker started its jobs, whose jobs a worker takes later, and which then fails, is reported again, for that failure."""
    run_automations(app)
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    freeze_server_now(DUE_AT + timedelta(minutes=30))
    result, outbox = monitor(app)
    assert result.exit_code == 0, result.output
    assert "jobs not started: 1" in outbox[0].body

    # A worker is back, and the wrap-up job fails, as one of the cycle jobs it reports on is gone.
    freeze_server_now(DUE_AT + timedelta(minutes=40))
    queue = app.queues["forecasting"]
    wrap_up = next(i for i in run.job_intents if i.kind == "forecast-wrap-up")
    cycle = next(i for i in run.job_intents if i.kind == "forecast-cycle")
    queue.fetch_job(cycle.rq_job_id).delete()
    perform_job(app, wrap_up)
    fresh_db.session.refresh(run)
    assert run.execution_state == "failed"

    freeze_server_now(DUE_AT + timedelta(minutes=41))
    result, outbox = monitor(app)
    assert result.exit_code == 0, result.output
    assert len(outbox) == 1
    assert "failed once (execution failed: 1)" in outbox[0].body
    assert "no worker took the jobs" not in outbox[0].body

    result, outbox = monitor(app)
    assert result.exit_code == 0, result.output
    assert outbox == []


def test_a_run_reported_for_its_dispatch_is_not_reported_again_once_a_job_of_it_starts(
    app, fresh_db, forecast_automation, freeze_server_now, mocker
):
    """A run whose dispatch was given up after queueing some of its jobs is reported once, also if a worker starts one of those jobs only later."""
    queue = app.queues["forecasting"]
    enqueue_job = queue.enqueue_job
    n_enqueued = 0

    def enqueue_only_the_first(job, *args, **kwargs):
        nonlocal n_enqueued
        n_enqueued += 1
        if n_enqueued > 1:
            raise RuntimeError("redis unavailable")
        return enqueue_job(job, *args, **kwargs)

    mocker.patch.object(queue, "enqueue_job", side_effect=enqueue_only_the_first)
    run_automations(app, exit_code=1)
    for attempt_no in range(2, AUTOMATION_RUN_MAX_DISPATCH_ATTEMPTS + 1):
        freeze_server_now(DUE_AT + timedelta(hours=attempt_no))
        run_automations(app, exit_code=1)
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    fresh_db.session.refresh(run)
    assert run.attempt_count == AUTOMATION_RUN_MAX_DISPATCH_ATTEMPTS
    assert run.dispatch_state == "partially_queued"
    result, outbox = monitor(app)
    assert result.exit_code == 0, result.output
    assert len(outbox) == 1

    queued = next(i for i in run.job_intents if i.status == "queued")
    record_automation_job_started(run.id, queued.logical_job_key)
    fresh_db.session.refresh(run)
    assert run.execution_state == "running"

    result, outbox = monitor(app)
    assert result.exit_code == 0, result.output
    assert outbox == []


def test_a_job_that_started_before_its_run_recorded_it_counts_as_started(
    app, fresh_db, forecast_automation, freeze_server_now
):
    """A job whose start did not reach its run's record is recorded as started from Redis, so that its run is not reported as never started."""
    from rq.job import JobStatus

    from flexmeasures.data.services.automations import (
        reconcile_unfinished_automation_jobs,
    )

    run_automations(app)
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    intent = next(i for i in run.job_intents if i.kind == "forecast-cycle")
    queue = app.queues["forecasting"]
    queue.fetch_job(intent.rq_job_id).set_status(JobStatus.STARTED)

    freeze_server_now(DUE_AT + timedelta(minutes=1))
    reconcile_unfinished_automation_jobs()

    fresh_db.session.refresh(run)
    fresh_db.session.refresh(intent)
    assert intent.started_at == DUE_AT + timedelta(minutes=1)
    assert run.execution_state == "running"
    freeze_server_now(DUE_AT + timedelta(minutes=30))
    result, outbox = monitor(app)
    assert result.exit_code == 0, result.output
    assert outbox == []


def test_a_runner_outage_is_reported_once_per_automation(
    app, fresh_db, forecast_automation, freeze_server_now
):
    """An automation whose run has been due for 15 minutes without being dispatched is reported, once, until a runner dispatches it again."""
    freeze_server_now(DUE_AT + timedelta(minutes=14))
    result, outbox = monitor(app)
    assert result.exit_code == 0, result.output
    assert outbox == []

    freeze_server_now(DUE_AT + timedelta(minutes=15))
    result, outbox = monitor(app, "--not-dispatched-after-minutes", "16")
    assert result.exit_code == 0, result.output
    assert outbox == []

    result, outbox = monitor(app)
    assert result.exit_code == 0, result.output
    assert len(outbox) == 1
    assert outbox[0].subject == "Runs of 1 automation(s) not dispatched"
    body = outbox[0].body
    assert "Runs not dispatched" in body
    assert (
        f"Automation {forecast_automation.id} 'Monitored forecasts' (forecasting)"
        in body
    )
    assert "not dispatched: its runs due from 2026-08-05 01:00 UTC on" in body
    assert "check that `flexmeasures jobs run-automations` runs every minute" in body
    assert "check the logs" not in body
    assert "1 automation(s) not dispatched" in result.output
    # Nothing about the run itself was recorded, so the runner can still catch it up.
    assert fresh_db.session.scalars(select(AutomationRun)).all() == []

    # The outage goes on, and the next day's run is missed, too, but that is the same outage.
    for moment in (
        DUE_AT + timedelta(minutes=25),
        DUE_AT + timedelta(days=1, minutes=15),
    ):
        freeze_server_now(moment)
        result, outbox = monitor(app)
        assert result.exit_code == 0, result.output
        assert outbox == [], moment
        assert "All good" in result.output

    # A runner is back, and catches up the latest missed run.
    run_automations(app)
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    assert run.scheduled_at == DUE_AT + timedelta(days=1)
    result, outbox = monitor(app)
    assert result.exit_code == 0, result.output
    assert outbox == []

    # Once it is gone again, the next missed run is a new outage.
    freeze_server_now(DUE_AT + timedelta(days=2, minutes=15))
    result, outbox = monitor(app, "--not-started-after-minutes", "6000")
    assert result.exit_code == 0, result.output
    assert len(outbox) == 1
    assert "not dispatched: its runs due from 2026-08-07 01:00 UTC on" in outbox[0].body


def test_a_frequent_automation_is_reported_from_its_first_missed_run(
    app, fresh_db, forecast_automation, freeze_server_now
):
    """However often an automation is due, its latest run is always recent, so it is the first run it missed that counts."""
    forecast_automation.cronstr = "*/15 * * * *"
    fresh_db.session.commit()

    freeze_server_now(DUE_AT + timedelta(minutes=15))
    result, outbox = monitor(app)

    assert result.exit_code == 0, result.output
    assert len(outbox) == 1
    assert "not dispatched: its runs due from 2026-08-05 01:00 UTC on" in outbox[0].body


def test_a_run_skipped_as_too_old_to_catch_up_counts_as_dispatched(
    app, fresh_db, forecast_automation, freeze_server_now
):
    """A runner that skips a missed run on purpose (see --max-catchup) records it, so the monitor does not report it as not dispatched."""
    from flexmeasures.cli.jobs import run_automations as run_automations_command

    freeze_server_now(DUE_AT + timedelta(minutes=20))
    result = app.test_cli_runner().invoke(
        run_automations_command, ["--max-catchup", "5"]
    )
    assert result.exit_code == 0, result.output
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    assert run.execution_state == "skipped"

    result, outbox = monitor(app)

    assert result.exit_code == 0, result.output
    assert outbox == []


@pytest.mark.parametrize("column", ["active", "monitored"])
def test_inactive_and_unmonitored_automations_are_not_reported_as_not_dispatched(
    app, fresh_db, forecast_automation, freeze_server_now, column
):
    """An inactive automation is not due at all, and an automation that opted out of monitoring is left out, like its failures."""
    setattr(forecast_automation, column, False)
    fresh_db.session.commit()
    freeze_server_now(DUE_AT + timedelta(hours=1))

    result, outbox = monitor(app)

    assert result.exit_code == 0, result.output
    assert outbox == []


def test_only_the_host_hears_about_automations_that_were_not_dispatched(
    app, fresh_db, automations_per_organisation, freeze_server_now
):
    """A user cannot get the runner going again, so their digest only holds the failure they can do something about."""
    prosumer = automations_per_organisation["prosumer"]
    # Two days later, the daily run of each automation was due a day ago.
    freeze_server_now(prosumer.created_at + timedelta(days=2))

    result, outbox = monitor(app)

    assert result.exit_code == 0, result.output
    host_digest = next(message for message in outbox if message.bcc)
    assert (
        host_digest.subject
        == "Failed runs of 3 automation(s); Runs of 3 automation(s) not dispatched"
    )
    assert "check the logs" in host_digest.body
    assert "flexmeasures jobs run-automations" in host_digest.body
    body = emails_by_user(outbox)["test_prosumer_user_2@seita.nl"]
    assert body.count(f"'{prosumer.name}' on asset") == 1
    assert "dispatched" not in body


def test_a_user_reads_what_is_wrong_and_what_to_do(
    app, fresh_db, automations_per_organisation, monkeypatch
):
    """The digest of a user is in plain words, on the automation's own clock, while the raw error only goes to the host."""
    monkeypatch.setitem(app.config, "FLEXMEASURES_BASE_URL", "https://fm.example.com")
    prosumer = automations_per_organisation["prosumer"]
    prosumer.timezone = "Europe/Amsterdam"
    owner_id = prosumer.asset.owner.id
    add_run(
        fresh_db,
        prosumer,
        DUE_AT + timedelta(hours=1),
        execution_state="failed",
        **MISSING_DATA,
    )

    result, outbox = monitor(app)

    assert result.exit_code == 0, result.output
    [message] = [m for m in outbox if m.recipients == ["test_prosumer_user_2@seita.nl"]]
    assert message.subject == "1 automation needs your attention"
    assert (
        message.body
        == f"""1 automation on assets you look after could not do its work, and you can help:

'prosumer forecasts' on asset 'prosumer site' of organisation 'Test Prosumer Account' (id {owner_id})
  2 runs did not finish their forecast, from 2026-08-05 03:00 CEST to 2026-08-05 04:00 CEST.
  What is wrong: Sensor 512 ('inverter power') misses 80.0% of the values this needs, while at most 50.0% may be missing.
  What you can do: Check whether that sensor still receives data, for instance whether the device that sends it is online.
  Open the automation: https://fm.example.com/assets/{prosumer.asset_id}/automations?automation={prosumer.id}"""
    )
    [host_digest] = [m for m in outbox if m.bcc]
    assert "NotEnoughDataException" in host_digest.body


def test_a_user_reads_about_each_kind_of_problem_once(
    app, fresh_db, automations_per_organisation
):
    """Runs of one automation that failed for different reasons are each explained, starting with the most recent reason."""
    prosumer = automations_per_organisation["prosumer"]
    for hours, error in (
        (1, MISSING_DATA),
        (2, dict(last_error_type="InfeasibleProblemException")),
        (3, dict(last_error_type="OperationalError")),
    ):
        add_run(
            fresh_db,
            prosumer,
            DUE_AT + timedelta(hours=hours),
            execution_state="failed",
            **error,
        )

    result, outbox = monitor(app)

    assert result.exit_code == 0, result.output
    body = emails_by_user(outbox)["test_prosumer_user_2@seita.nl"]
    assert "3 runs did not finish their forecast" in body
    assert body.count("What is wrong: No schedule can meet all the limits") == 1
    assert body.count("Before that: Sensor 512 ('inverter power') misses 80.0%") == 1
    assert body.count("What you can do: ") == 2


@pytest.mark.parametrize(
    "failure",
    [
        dict(last_error_type="AbandonedJobError"),
        dict(
            last_error_type="OperationalError",
            last_error_message="(psycopg.OperationalError) connection refused",
        ),
        dict(last_error_type="ValueError", last_error_message="some bug of ours"),
        # RQ says why it failed such a job in words only.
        dict(last_error_message="Work-horse terminated unexpectedly"),
        # Stuck, whatever went wrong with an earlier attempt.
        dict(
            execution_state="running",
            execution_started_at=DUE_AT - timedelta(hours=7),
            **MISSING_DATA,
        ),
        dict(
            execution_state="pending",
            first_enqueued_at=DUE_AT - timedelta(hours=1),
            **MISSING_DATA,
        ),
    ],
)
def test_only_the_host_hears_about_failures_users_can_do_nothing_about(
    app, fresh_db, automations_per_organisation, failure
):
    """Failures of the platform, and those we cannot explain, are left out of the digests of users, and a user with no others gets no email."""
    prosumer = automations_per_organisation["prosumer"]
    client = automations_per_organisation["client"]
    [client_run] = client.runs
    [prosumer_run] = prosumer.runs
    for column in ("last_error_type", "last_error_message"):
        setattr(prosumer_run, column, None)
    for column, value in failure.items():
        setattr(prosumer_run, column, value)
    fresh_db.session.commit()

    result, outbox = monitor(app)

    assert result.exit_code == 0, result.output
    [host_digest] = [message for message in outbox if message.bcc]
    assert f"Automation {prosumer.id} " in host_digest.body
    assert set(emails_by_user(outbox)) == {
        "test_consultant_client@seita.nl",
        "test_consultant@seita.nl",
    }
    # It counts as reported, so that it does not reach the user later either.
    fresh_db.session.refresh(prosumer_run)
    assert prosumer_run.alerted_at is not None
