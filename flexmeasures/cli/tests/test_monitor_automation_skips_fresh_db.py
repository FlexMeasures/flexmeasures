"""Tests for how `flexmeasures monitor automations` reports runs skipped because an automation in another organisation, or on a public asset, failed.

The runs are skipped by the runner itself, as an upstream job fails on a worker,
so that the monitor reads what a real skip records.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from rq.job import Job
from sqlalchemy import select

from flexmeasures.data.automations import register_automation_handler
from flexmeasures.data.models.automations import Automation, AutomationRun
from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType
from flexmeasures.data.models.time_series import Sensor
from flexmeasures.data.models.user import Account, Role, User
from flexmeasures.data.services.automation_pruning import prune_automation_runs
from flexmeasures.data.services.automations import (
    create_automation,
    delete_automation,
    dispatch_automation_run,
    get_dispatchable_automation_runs,
)
from flexmeasures.data.services.generic_assets import delete_asset
from flexmeasures.data.services.users import create_user
from flexmeasures.data.tests.plugins.mock_ingestion import (
    MockIngestionGenerator,
    __automation_types__,
)
from flexmeasures.utils.job_utils import work_on_rq

RECIPIENT = "ops@example.test"
CREATED_AT = datetime(2026, 8, 5, 0, 0, tzinfo=timezone.utc)
TICK = datetime(2026, 8, 5, 1, 0, 30, tzinfo=timezone.utc)
UPSTREAM_ERROR = "The external system was unreachable."
PROSUMER_ADMIN = "test_prosumer_user_2@seita.nl"
CLIENT_ADMIN = "test_consultant_client@seita.nl"
CONSULTANT = "test_consultant@seita.nl"
TOP_CONSULTANT = "test_top_consultant@seita.nl"


@pytest.fixture
def ingestion_plugin(app, monkeypatch):
    """Register the mock ingestion automation type, whose job fails when its automation asks for a negative value."""
    monkeypatch.setattr(app, "automation_handlers", dict(app.automation_handlers))
    monkeypatch.setattr(
        app,
        "data_generators",
        {key: dict(value) for key, value in app.data_generators.items()},
    )
    register_automation_handler(app, __automation_types__[0])
    compute = MockIngestionGenerator._compute

    def _compute(self, value):
        if value < 0:
            raise ValueError(UPSTREAM_ERROR)
        return compute(self, value)

    monkeypatch.setattr(MockIngestionGenerator, "_compute", _compute)
    app.redis_connection.flushdb()
    yield
    app.redis_connection.flushdb()


@pytest.fixture
def make_automation(fresh_db, setup_roles_users_fresh_db, ingestion_plugin):
    """Create hourly ingestion automations, each due at 01:00, on a site of the prosumer, of the consultancy client, or on a public site.

    The consultancy client gets an account admin, so that both organisations have someone to hear about their automations.
    """
    accounts = {
        account.name: account for account in fresh_db.session.scalars(select(Account))
    }
    account_admin = fresh_db.session.scalars(
        select(Role).filter_by(name="account-admin")
    ).one()
    client_admin = fresh_db.session.scalars(
        select(User).filter_by(email=CLIENT_ADMIN)
    ).one()
    client_admin.roles.append(account_admin)
    asset_type = GenericAssetType(name="site")
    sensors = {}
    for key, owner in (
        ("prosumer", accounts["Test Prosumer Account"]),
        ("client", accounts["Test ConsultancyClient Account"]),
        ("public", None),
    ):
        asset = GenericAsset(
            name=f"{key} site", generic_asset_type=asset_type, owner=owner
        )
        sensors[key] = Sensor(name="measurement", generic_asset=asset, unit="kWh")
        fresh_db.session.add(sensors[key])
    fresh_db.session.commit()

    def _make_automation(
        name: str,
        site: str,
        depends_on: list[Automation] = (),
        value: float = 1.0,
        monitored: bool = True,
        allow_failure_of: list[Automation] = (),
    ) -> Automation:
        sensor = sensors[site]
        automation, _ = create_automation(
            asset=sensor.generic_asset,
            name=name,
            cronstr="0 * * * *",
            timezone="UTC",
            automation_type="mock-ingestion",
            config={"sensor": sensor.id},
            parameters={"value": value},
            dependencies=[
                {"upstream": upstream, "allow_failure": upstream in allow_failure_of}
                for upstream in depends_on
            ],
        )
        automation.created_at = CREATED_AT
        automation.revision_started_at = CREATED_AT
        automation.cursor = CREATED_AT
        automation.monitored = monitored
        fresh_db.session.commit()
        return automation

    return _make_automation


def run_chain(app, db, *failing: Automation) -> None:
    """Have a runner dispatch the runs due at 01:00, dependents first so that they wait, and a worker fail the upstream jobs."""
    claimed_runs = get_dispatchable_automation_runs(TICK)
    claimed_runs.sort(key=lambda claimed: -claimed.run.automation_id)
    for claimed in claimed_runs:
        dispatch_automation_run(claimed)
    for upstream in failing:
        for intent in run_of(db, upstream).job_intents:
            work_on_rq(
                app.queues[intent.queue],
                job=Job.fetch(intent.rq_job_id, connection=app.redis_connection),
            )


def run_of(db, automation: Automation) -> AutomationRun:
    db.session.expire_all()
    return db.session.scalars(
        select(AutomationRun).where(AutomationRun.automation_id == automation.id)
    ).one()


def monitor(app, *args: str):
    """Run the monitor, returning its result, the host's digest (if any) and each user's digest."""
    from flexmeasures.cli.monitor import monitor_automations

    with app.mail.record_messages() as outbox:
        result = app.test_cli_runner().invoke(
            monitor_automations, ["--recipient", RECIPIENT, "--notify-users", *args]
        )
    assert result.exit_code == 0, result.output
    host_digests = [message for message in outbox if message.bcc]
    assert len(host_digests) <= 1
    user_digests = {
        recipient: message.body
        for message in outbox
        if not message.bcc
        for recipient in message.recipients
    }
    return result, host_digests[0] if host_digests else None, user_digests


def skip_section(body: str) -> str:
    """Return the part of a digest about skipped runs, without the closing lines, or an empty string if it has none."""
    marker = "have runs that were skipped"
    if marker not in body:
        return ""
    return body[body.index(marker) :].split("\n\nEach automation's runs are listed")[0]


def entry_of(section: str, automation: Automation) -> str:
    """Return the lines of a digest's skip section about one automation."""
    entry = section[section.index(f"Automation {automation.id} ") :]
    return entry.split("\nAutomation ")[0]


def test_a_skip_for_a_public_automation_reaches_the_organisation_once(
    app, fresh_db, make_automation
):
    """A battery schedule skipped as a public price check failed is reported to the battery's organisation,
    with the battery report skipped after it listed under it rather than reported on its own,
    and only the first time the monitor runs.
    """
    prices = make_automation("Check prices", "public", value=-1)
    schedule = make_automation("Battery schedule", "prosumer", depends_on=[prices])
    report = make_automation("Battery report", "prosumer", depends_on=[schedule])
    invoice = make_automation("Battery invoice", "prosumer", depends_on=[report])
    run_chain(app, fresh_db, prices)
    schedule_run, report_run = run_of(fresh_db, schedule), run_of(fresh_db, report)
    assert schedule_run.execution_state == report_run.execution_state == "skipped"
    assert run_of(fresh_db, invoice).execution_state == "skipped"

    result, host_digest, user_digests = monitor(app)

    # Nobody but the host hears about the public price check's failure itself.
    assert host_digest.subject == (
        "Failed runs of 1 automation, and skipped runs of 1 automation"
    )
    assert set(user_digests) == {PROSUMER_ADMIN}
    body = user_digests[PROSUMER_ADMIN]
    assert f"Automation {prices.id} " not in body
    section = skip_section(body)
    assert (
        f"Automation {schedule.id} 'Battery schedule' (mock-ingestion) on asset {schedule.asset_id} 'prosumer site'"
        f" of organisation 'Test Prosumer Account' (id {schedule.asset.account_id}):"
        in section
    )
    assert (
        f"skipped once, last at 2026-08-05 01:00 UTC (run {schedule_run.id})" in section
    )
    assert (
        f"because: Check prices (automation {prices.id}, run {run_of(fresh_db, prices).id}) failed."
        in section
    )
    # Every logged-in user may read a public automation, so its error is shown.
    assert (
        f"error of automation {prices.id} 'Check prices' on public asset {prices.asset_id} 'public site':"
        f" ValueError: {UPSTREAM_ERROR}" in section
    )
    assert (
        f"skipped as a result: automation {report.id} 'Battery report' (once),"
        f" automation {invoice.id} 'Battery invoice' (once)" in section
    )
    assert f"Automation {report.id} " not in section
    assert f"Automation {invoice.id} " not in section
    assert skip_section(host_digest.body) == skip_section(body).replace(
        "on assets you look after ", ""
    )
    assert (
        "Reported 1 failed run of 1 automation, and 1 skipped run of 1 automation"
        in result.output
    )
    assert run_of(fresh_db, schedule).alerted_at is not None
    assert run_of(fresh_db, report).alerted_at is not None
    assert run_of(fresh_db, invoice).alerted_at is not None

    result, host_digest, user_digests = monitor(app)

    assert host_digest is None
    assert user_digests == {}


def test_a_skip_is_reported_after_its_upstream_automation_is_deleted(
    app, fresh_db, make_automation
):
    """A battery schedule skipped as a public price check failed is still reported to the battery's organisation,
    after the price check was deleted, along with its runs, before the monitor ran.
    """
    prices = make_automation("Check prices", "public", value=-1)
    schedule = make_automation("Battery schedule", "prosumer", depends_on=[prices])
    run_chain(app, fresh_db, prices)
    schedule_run = run_of(fresh_db, schedule)
    assert schedule_run.execution_state == "skipped"
    delete_automation(prices)
    fresh_db.session.commit()
    assert fresh_db.session.get(Automation, prices.id) is None

    result, host_digest, user_digests = monitor(app)

    assert set(user_digests) == {PROSUMER_ADMIN}
    section = skip_section(user_digests[PROSUMER_ADMIN])
    assert f"Automation {schedule.id} 'Battery schedule'" in section
    assert (
        f"skipped once, last at 2026-08-05 01:00 UTC (run {schedule_run.id})" in section
    )
    # Of a deleted upstream automation, only the host learns the name, as it is stored in the run (see `upstream_runs_for_reader`).
    assert (
        "because: An automation that no longer exists had a run that did not succeed."
        in section
    )
    assert "because: Check prices" in skip_section(host_digest.body)
    assert "error of automation" not in section
    assert run_of(fresh_db, schedule).alerted_at is not None


def test_a_skip_is_reported_after_its_upstream_automations_asset_is_deleted(
    app, fresh_db, make_automation
):
    """A battery schedule skipped as a public price check failed is still reported to the battery's organisation,
    after the price check's asset was deleted, along with its automations and their runs, before the monitor ran.
    """
    prices = make_automation("Check prices", "public", value=-1)
    schedule = make_automation("Battery schedule", "prosumer", depends_on=[prices])
    run_chain(app, fresh_db, prices)
    schedule_run = run_of(fresh_db, schedule)
    assert schedule_run.execution_state == "skipped"
    prices_id, prices_run_id = prices.id, run_of(fresh_db, prices).id
    delete_asset(prices.asset)
    fresh_db.session.commit()
    fresh_db.session.expire_all()
    assert fresh_db.session.get(Automation, prices_id) is None
    assert fresh_db.session.get(AutomationRun, prices_run_id) is None

    result, host_digest, user_digests = monitor(app)

    assert set(user_digests) == {PROSUMER_ADMIN}
    section = skip_section(user_digests[PROSUMER_ADMIN])
    assert f"Automation {schedule.id} 'Battery schedule'" in section
    assert (
        f"skipped once, last at 2026-08-05 01:00 UTC (run {schedule_run.id})" in section
    )
    # Of a deleted upstream automation, only the host learns the name, as it is stored in the run (see `upstream_runs_for_reader`).
    assert (
        "because: An automation that no longer exists had a run that did not succeed."
        in section
    )
    assert "because: Check prices" in skip_section(host_digest.body)
    assert "error of automation" not in section
    assert run_of(fresh_db, schedule).alerted_at is not None


def test_a_skip_is_reported_after_its_upstream_automations_organisation_is_deleted(
    app, fresh_db, make_automation
):
    """A battery schedule skipped as a client's readings failed is still reported to the battery's organisation,
    after the client organisation was deleted, along with its users, assets, automations and their runs, before the monitor ran.
    """
    from flexmeasures.cli.data_delete import delete_account

    readings = make_automation("Snap meter readings", "client", value=-1)
    schedule = make_automation("Battery schedule", "prosumer", depends_on=[readings])
    run_chain(app, fresh_db, readings)
    schedule_run = run_of(fresh_db, schedule)
    assert schedule_run.execution_state == "skipped"
    readings_id, readings_run_id = readings.id, run_of(fresh_db, readings).id
    client_id = readings.asset.account_id
    result = app.test_cli_runner().invoke(
        delete_account, ["--id", str(client_id), "--force"]
    )
    assert result.exit_code == 0, result.output
    fresh_db.session.expire_all()
    assert fresh_db.session.get(Account, client_id) is None
    assert fresh_db.session.get(Automation, readings_id) is None
    assert fresh_db.session.get(AutomationRun, readings_run_id) is None

    result, host_digest, user_digests = monitor(app)

    assert set(user_digests) == {PROSUMER_ADMIN}
    section = skip_section(user_digests[PROSUMER_ADMIN])
    assert f"Automation {schedule.id} 'Battery schedule'" in section
    assert (
        f"skipped once, last at 2026-08-05 01:00 UTC (run {schedule_run.id})" in section
    )
    # Of a deleted upstream automation, only the host learns the name, as it is stored in the run (see `upstream_runs_for_reader`).
    assert (
        "because: An automation that no longer exists had a run that did not succeed."
        in section
    )
    assert "because: Snap meter readings" in skip_section(host_digest.body)
    assert "error of automation" not in section
    assert run_of(fresh_db, schedule).alerted_at is not None


def test_a_skip_for_another_organisations_automation_reaches_the_skipped_runs_organisation(
    app, fresh_db, make_automation
):
    """A client's run skipped as a prosumer's run failed is reported to the client, without the error of the prosumer's run, which its users may not read.

    The prosumer hears about its own failure, and nothing about the client's skip.
    """
    readings = make_automation("Snap meter readings", "prosumer", value=-1)
    flows = make_automation("Compute flows", "client", depends_on=[readings])
    run_chain(app, fresh_db, readings)
    assert run_of(fresh_db, flows).execution_state == "skipped"

    result, host_digest, user_digests = monitor(app)

    assert set(user_digests) == {PROSUMER_ADMIN, CLIENT_ADMIN, CONSULTANT}
    assert f"Automation {readings.id} " in user_digests[PROSUMER_ADMIN]
    assert skip_section(user_digests[PROSUMER_ADMIN]) == ""
    for email in (CLIENT_ADMIN, CONSULTANT):
        section = skip_section(user_digests[email])
        assert f"Automation {flows.id} 'Compute flows'" in section
        assert (
            "because: An automation of another organisation had a run that did not succeed."
            in section
        )
        assert "Snap meter readings" not in user_digests[email]
        assert UPSTREAM_ERROR not in user_digests[email]
        assert user_digests[email].startswith(
            "These automations on assets you look after have runs that were skipped"
        )
    assert (
        f"error of automation {readings.id} 'Snap meter readings' on asset {readings.asset_id} 'prosumer site'"
        f" of organisation 'Test Prosumer Account' (id {readings.asset.account_id}): ValueError: {UPSTREAM_ERROR}"
        in skip_section(host_digest.body)
    )


@pytest.mark.parametrize(
    "upstream_site, may_read_upstream", [("public", True), ("prosumer", False)]
)
def test_a_skip_reaches_a_consultant_two_levels_up(
    app, fresh_db, make_automation, upstream_site, may_read_upstream
):
    """A client's run skipped for another organisation's failed run is also reported to a consultant of the consultancy's own consultancy,
    with the error of the failed run only if that consultant may read its automation:
    a public one, but not one of an organisation outside the consultancy chain.
    """
    consultancy = fresh_db.session.scalars(
        select(Account).filter_by(name="Test Consultancy Account")
    ).one()
    top_consultancy = Account(name="Test Top Consultancy Account")
    fresh_db.session.add(top_consultancy)
    fresh_db.session.flush()
    consultancy.consultancy_account_id = top_consultancy.id
    create_user(
        username="Test Top Consultant User",
        email=TOP_CONSULTANT,
        account_name=top_consultancy.name,
        password="testtest",
        user_roles="consultant",
        check_email_deliverability=False,
    )
    fresh_db.session.commit()
    readings = make_automation("Snap meter readings", upstream_site, value=-1)
    flows = make_automation("Compute flows", "client", depends_on=[readings])
    run_chain(app, fresh_db, readings)
    assert run_of(fresh_db, flows).execution_state == "skipped"

    result, host_digest, user_digests = monitor(app)

    assert set(user_digests) == {CLIENT_ADMIN, CONSULTANT, TOP_CONSULTANT} | (
        set() if may_read_upstream else {PROSUMER_ADMIN}
    )
    body = user_digests[TOP_CONSULTANT]
    assert body.startswith(
        "These automations on assets you look after have runs that were skipped"
    )
    section = skip_section(body)
    assert (
        f"Automation {flows.id} 'Compute flows' (mock-ingestion) on asset {flows.asset_id} 'client site'"
        f" of organisation 'Test ConsultancyClient Account' (id {flows.asset.account_id}):"
        in section
    )
    assert (
        f"because: Snap meter readings (automation {readings.id}, run {run_of(fresh_db, readings).id}) failed."
        in section
    ) is may_read_upstream
    assert (
        "because: An automation of another organisation had a run that did not succeed."
        in section
    ) is not may_read_upstream
    assert ("Snap meter readings" in body) is may_read_upstream
    assert (
        f"error of automation {readings.id} 'Snap meter readings'" in section
    ) is may_read_upstream
    assert (UPSTREAM_ERROR in body) is may_read_upstream
    # The consultant in between reads the same.
    assert user_digests[CONSULTANT] == body


def test_a_chain_crossing_back_into_another_organisation_is_reported_to_each(
    app, fresh_db, make_automation
):
    """Each organisation along a chain hears about its own first skipped run, and its digest lists only its own runs skipped after it."""
    prices = make_automation("Check prices", "public", value=-1)
    schedule = make_automation("Battery schedule", "prosumer", depends_on=[prices])
    report = make_automation("Battery report", "prosumer", depends_on=[schedule])
    invoice = make_automation("Client invoice", "client", depends_on=[schedule])
    run_chain(app, fresh_db, prices)
    assert run_of(fresh_db, invoice).execution_state == "skipped"

    result, host_digest, user_digests = monitor(app)

    prosumer_section = skip_section(user_digests[PROSUMER_ADMIN])
    assert f"Automation {schedule.id} " in prosumer_section
    assert (
        f"skipped as a result: automation {report.id} 'Battery report' (once)"
        in prosumer_section
    )
    assert "'Client invoice'" not in prosumer_section
    client_section = skip_section(user_digests[CLIENT_ADMIN])
    assert f"Automation {invoice.id} 'Client invoice'" in client_section
    assert (
        "because: An automation of another organisation had a run that did not succeed."
        in client_section
    )
    assert "Battery" not in client_section
    # The client's users may not read the prosumer's automation, while the host sees what failed further up.
    assert "was skipped, because" not in client_section
    assert (
        f"automation {schedule.id} 'Battery schedule' on asset {schedule.asset_id} 'prosumer site'"
        f" of organisation 'Test Prosumer Account' (id {schedule.asset.account_id}) was skipped, because: Check prices (automation {prices.id}, run {run_of(fresh_db, prices).id}) failed."
        in skip_section(host_digest.body)
    )
    assert host_digest.subject == (
        "Failed runs of 1 automation, and skipped runs of 2 automations"
    )


def test_a_skip_within_one_organisation_stays_out_of_the_digest(
    app, fresh_db, make_automation
):
    """The failed run is reported to the same people, so the run skipped because of it is not, and stays unreported."""
    readings = make_automation("Snap meter readings", "prosumer", value=-1)
    flows = make_automation("Compute flows", "prosumer", depends_on=[readings])
    run_chain(app, fresh_db, readings)
    assert run_of(fresh_db, flows).execution_state == "skipped"

    result, host_digest, user_digests = monitor(app)

    assert host_digest.subject == "Failed runs of 1 automation"
    assert skip_section(host_digest.body) == ""
    assert skip_section(user_digests[PROSUMER_ADMIN]) == ""
    assert run_of(fresh_db, flows).alerted_at is None


def test_an_unmonitored_automation_is_not_reported_as_skipped(
    app, fresh_db, make_automation
):
    """An automation that opted out of monitoring is left out of the digest when skipped, as it is when it fails."""
    prices = make_automation("Check prices", "public", value=-1)
    make_automation(
        "Battery schedule", "prosumer", depends_on=[prices], monitored=False
    )
    run_chain(app, fresh_db, prices)

    result, host_digest, user_digests = monitor(app)

    assert skip_section(host_digest.body) == ""
    assert user_digests == {}


def test_a_skip_is_reported_even_when_nothing_failed_since_the_last_check(
    app, fresh_db, make_automation
):
    """The upstream failure may have been reported by an earlier check, before the runs waiting for it were skipped."""
    prices = make_automation("Check prices", "public", value=-1)
    schedule = make_automation("Battery schedule", "prosumer", depends_on=[prices])
    run_chain(app, fresh_db, prices)
    prices_run = run_of(fresh_db, prices)
    prices_run.alerted_at = TICK
    fresh_db.session.commit()

    result, host_digest, user_digests = monitor(app)

    assert host_digest.subject == "Skipped runs of 1 automation"
    assert host_digest.body.startswith("These automations have runs that were skipped")
    assert f"Automation {schedule.id} " in user_digests[PROSUMER_ADMIN]


def test_a_run_waiting_for_a_reported_skip_of_its_organisation_is_listed_under_it(
    app, fresh_db, make_automation
):
    """A battery report waiting for the public price check as well as for the skipped battery schedule is listed under the schedule only."""
    prices = make_automation("Check prices", "public", value=-1)
    schedule = make_automation("Battery schedule", "prosumer", depends_on=[prices])
    report = make_automation(
        "Battery report", "prosumer", depends_on=[prices, schedule]
    )
    run_chain(app, fresh_db, prices)
    assert run_of(fresh_db, report).execution_state == "skipped"

    result, host_digest, user_digests = monitor(app)

    section = skip_section(user_digests[PROSUMER_ADMIN])
    assert f"Automation {schedule.id} " in section
    assert (
        f"skipped as a result: automation {report.id} 'Battery report' (once)"
        in section
    )
    assert f"Automation {report.id} " not in section
    assert host_digest.subject.endswith("skipped runs of 1 automation")
    assert run_of(fresh_db, report).alerted_at is not None


def test_a_run_waiting_for_reported_skips_of_two_organisations_is_listed_under_its_own_organisations(
    app, fresh_db, make_automation
):
    """A battery report waiting for the prosumer's skipped battery schedule and for the client's skipped flows is listed under the schedule only,
    as the client is not told about the prosumer's runs.
    """
    prices = make_automation("Check prices", "public", value=-1)
    schedule = make_automation("Battery schedule", "prosumer", depends_on=[prices])
    flows = make_automation("Compute flows", "client", depends_on=[prices])
    report = make_automation("Battery report", "prosumer", depends_on=[schedule, flows])
    run_chain(app, fresh_db, prices)
    assert run_of(fresh_db, report).execution_state == "skipped"

    result, host_digest, user_digests = monitor(app)

    section = skip_section(host_digest.body)
    schedule_entry = entry_of(section, schedule)
    flows_entry = entry_of(section, flows)
    assert (
        f"skipped as a result: automation {report.id} 'Battery report' (once)"
        in schedule_entry
    )
    assert "skipped as a result" not in flows_entry
    assert f"Automation {report.id} " not in section


def test_a_failure_allowed_for_across_organisations_does_not_count(
    app, fresh_db, make_automation
):
    """A battery schedule that allows the public price check to fail, and was skipped for its own organisation's readings, is a skip within one organisation."""
    prices = make_automation("Check prices", "public", value=-1)
    readings = make_automation("Snap meter readings", "prosumer", value=-1)
    schedule = make_automation(
        "Battery schedule",
        "prosumer",
        depends_on=[prices, readings],
        allow_failure_of=[prices],
    )
    run_chain(app, fresh_db, prices, readings)
    assert run_of(fresh_db, schedule).execution_state == "skipped"

    result, host_digest, user_digests = monitor(app)

    assert skip_section(host_digest.body) == ""
    assert skip_section(user_digests[PROSUMER_ADMIN]) == ""
    assert run_of(fresh_db, schedule).alerted_at is None


def test_a_monitored_run_skipped_behind_an_unmonitored_one_is_reported(
    app, fresh_db, make_automation
):
    """A battery report skipped after an unmonitored battery schedule, which a public price check had skipped, is reported on its own,
    saying why the battery schedule was skipped, while the battery schedule itself is left out.
    """
    prices = make_automation("Check prices", "public", value=-1)
    schedule = make_automation(
        "Battery schedule", "prosumer", depends_on=[prices], monitored=False
    )
    report = make_automation("Battery report", "prosumer", depends_on=[schedule])
    run_chain(app, fresh_db, prices)
    assert run_of(fresh_db, report).execution_state == "skipped"

    result, host_digest, user_digests = monitor(app)

    section = skip_section(user_digests[PROSUMER_ADMIN])
    assert f"Automation {report.id} 'Battery report'" in section
    assert f"Automation {schedule.id} " not in section
    assert (
        f"because: Battery schedule (automation {schedule.id}, run {run_of(fresh_db, schedule).id}) was skipped."
        in section
    )
    assert (
        f"automation {schedule.id} 'Battery schedule' on asset {schedule.asset_id} 'prosumer site'"
        f" of organisation 'Test Prosumer Account' (id {schedule.asset.account_id}) was skipped,"
        f" because: Check prices (automation {prices.id}, run {run_of(fresh_db, prices).id}) failed."
        in section
    )
    assert f"Automation {report.id} 'Battery report'" in skip_section(host_digest.body)
    assert run_of(fresh_db, report).alerted_at is not None
    assert run_of(fresh_db, schedule).alerted_at is None

    result, host_digest, user_digests = monitor(app)

    assert host_digest is None
    assert user_digests == {}


def test_pruning_keeps_a_skip_until_it_is_reported(app, fresh_db, make_automation):
    """A cross-organisation skip, and the run of its organisation skipped after it, outlive their time-to-live until the monitor reported them, as a failure does."""
    prices = make_automation("Check prices", "public", value=-1)
    schedule = make_automation("Battery schedule", "prosumer", depends_on=[prices])
    report = make_automation("Battery report", "prosumer", depends_on=[schedule])
    run_chain(app, fresh_db, prices)
    skipped_run_ids = [run_of(fresh_db, schedule).id, run_of(fresh_db, report).id]
    # The next hour's runs, so that the skipped runs are no longer their automations' latest.
    for claimed in get_dispatchable_automation_runs(TICK + timedelta(hours=1)):
        dispatch_automation_run(claimed)

    def prune():
        prune_automation_runs(
            now=TICK + timedelta(days=30),
            ttl_setting=timedelta(days=14),
            stuck_after=timedelta(hours=6),
        )
        fresh_db.session.expire_all()

    prune()
    for run_id in skipped_run_ids:
        assert fresh_db.session.get(AutomationRun, run_id) is not None

    result, host_digest, user_digests = monitor(app)

    section = skip_section(user_digests[PROSUMER_ADMIN])
    assert f"Automation {schedule.id} " in section
    assert (
        f"skipped as a result: automation {report.id} 'Battery report' (once)"
        in section
    )
    prune()
    for run_id in skipped_run_ids:
        assert fresh_db.session.get(AutomationRun, run_id) is None
