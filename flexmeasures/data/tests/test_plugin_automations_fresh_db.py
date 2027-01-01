"""Plugin automation validation, persistence, queueing and execution permissions."""

from dataclasses import replace
from datetime import timedelta

from flask import Flask
from flask_login import login_user, logout_user
from marshmallow import ValidationError
import pytest
from rq.job import Job
from sqlalchemy import select
from werkzeug.exceptions import Forbidden

from flexmeasures.data.automations import (
    AutomationHandler,
    get_automation_handler,
    get_automation_types,
    register_automation_handler,
)
from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType
from flexmeasures.data.models.time_series import Sensor, TimedBelief
from flexmeasures.data.models.user import Account, User
from flexmeasures.data.services.automations import (
    create_automation,
    resolve_automation_sensors,
    run_automation,
)
from flexmeasures.data.tests.plugins.mock_ingestion import (
    MockIngestionGenerator,
    __automation_types__,
)
from flexmeasures.utils.job_utils import work_on_rq
from flexmeasures.utils.plugin_utils import register_plugins


@pytest.fixture
def ingestion_plugin(app, monkeypatch):
    monkeypatch.setattr(app, "automation_handlers", dict(app.automation_handlers))
    monkeypatch.setattr(
        app,
        "data_generators",
        {key: dict(value) for key, value in app.data_generators.items()},
    )
    register_automation_handler(app, __automation_types__[0])
    app.redis_connection.flushdb()
    yield
    app.redis_connection.flushdb()


@pytest.fixture
def ingestion_assets(fresh_db):
    account = Account(name="Ingestion organisation")
    other_account = Account(name="Other ingestion organisation")
    asset_type = GenericAssetType(name="Ingestion asset type")
    root = GenericAsset(
        name="Ingestion site", generic_asset_type=asset_type, owner=account
    )
    child = GenericAsset(
        name="Ingestion meter",
        generic_asset_type=asset_type,
        parent_asset=root,
        owner=account,
    )
    other = GenericAsset(
        name="Other site", generic_asset_type=asset_type, owner=other_account
    )
    sensors = [
        Sensor(
            name="measurement",
            generic_asset=asset,
            unit="kWh",
            event_resolution=timedelta(hours=1),
        )
        for asset in (root, child, other)
    ]
    fresh_db.session.add_all(sensors)
    fresh_db.session.commit()
    return root, sensors


def make_automation(fresh_db, asset, sensor, **kwargs):
    automation, warnings = create_automation(
        asset=asset,
        name="Read external measurements",
        cronstr="0 * * * *",
        automation_type="mock-ingestion",
        config={"sensor": sensor.id},
        **kwargs,
    )
    assert warnings == []
    fresh_db.session.add(automation)
    fresh_db.session.commit()
    return automation


def test_plugin_registration(app, ingestion_plugin):
    assert get_automation_types()["mock-ingestion"].display_name == "Mock ingestion"
    assert (
        get_automation_handler("mock-ingestion").generator_class
        is MockIngestionGenerator
    )
    assert (
        app.data_generators["ingestor"]["MockIngestionGenerator"]
        is MockIngestionGenerator
    )
    with pytest.raises(ValueError):
        register_automation_handler(app, __automation_types__[0])
    with pytest.raises(ValueError):
        register_automation_handler(
            app, AutomationHandler("forecasting", "Collision", MockIngestionGenerator)
        )


def test_plugin_loader_discovers_declared_automation(app):
    plugin_app = Flask("plugin-automation-test")
    plugin_app.config["FLEXMEASURES_PLUGINS"] = [
        "flexmeasures.data.tests.plugins.mock_ingestion"
    ]
    plugin_app.automation_handlers = {}
    plugin_app.data_generators = {"forecaster": {}, "reporter": {}, "scheduler": {}}
    plugin_app.queues = app.queues
    register_plugins(plugin_app)
    with plugin_app.app_context():
        assert get_automation_types()["mock-ingestion"].display_name == "Mock ingestion"
        assert (
            get_automation_handler("mock-ingestion").generator_class
            is MockIngestionGenerator
        )
    assert (
        "flexmeasures.data.tests.plugins.mock_ingestion"
        in plugin_app.config["LOADED_PLUGINS"]
    )


@pytest.mark.parametrize("field", ["config", "parameters"])
def test_plugin_rejects_unknown_fields(
    fresh_db, ingestion_plugin, ingestion_assets, field
):
    root, sensors = ingestion_assets
    kwargs = {"config": {"sensor": sensors[0].id}, "parameters": {}}
    kwargs[field]["unrecognized"] = True
    with pytest.raises(ValidationError):
        create_automation(
            root,
            "Invalid ingestion",
            "0 * * * *",
            automation_type="mock-ingestion",
            **kwargs,
        )


@pytest.mark.parametrize("sensor_index", [0, 1])
def test_plugin_queue_and_worker(
    fresh_db, app, ingestion_plugin, ingestion_assets, sensor_index
):
    root, sensors = ingestion_assets
    sensor = sensors[sensor_index]
    automation = make_automation(fresh_db, root, sensor, parameters={"value": 17.5})
    assert automation.generator.model == "MockIngestionGenerator"
    assert automation.generator.type == "ingestor"
    assert resolve_automation_sensors(automation) == {
        "input_sensors": [],
        "output_sensors": [sensor],
    }
    result = run_automation(automation)
    assert result["n_jobs"] == 1
    job = Job.fetch(result["job_id"], connection=app.redis_connection)
    assert job.origin == "ingestion"
    assert job.meta["trigger"] == {
        "origin": "automation",
        "automation_id": automation.id,
    }
    work_on_rq(app.queues["ingestion"], job=job)
    job.refresh()
    assert job.is_finished, job.exc_info
    beliefs = fresh_db.session.query(TimedBelief).filter_by(sensor_id=sensor.id).all()
    assert len(beliefs) == 1
    assert beliefs[0].event_value == 17.5
    assert beliefs[0].source_id == automation.generator_id


@pytest.mark.parametrize(
    "queue, ttl_setting",
    [
        ("ingestion", "FLEXMEASURES_JOB_TTL"),
        ("reporting", "FLEXMEASURES_PLANNING_TTL"),
    ],
)
def test_plugin_job_keeps_its_result_by_its_queue(
    fresh_db, app, ingestion_plugin, ingestion_assets, monkeypatch, queue, ttl_setting
):
    """A plugin job's result is kept as long as results on its own queue are kept."""
    monkeypatch.setitem(app.config, "FLEXMEASURES_JOB_TTL", timedelta(hours=3))
    monkeypatch.setitem(app.config, "FLEXMEASURES_PLANNING_TTL", timedelta(days=5))
    monkeypatch.setitem(
        app.automation_handlers,
        "mock-ingestion",
        replace(app.automation_handlers["mock-ingestion"], queue=queue),
    )
    root, sensors = ingestion_assets
    automation = make_automation(fresh_db, root, sensors[0])
    job = Job.fetch(
        run_automation(automation)["job_id"], connection=app.redis_connection
    )
    assert job.origin == queue
    assert job.result_ttl == app.config[ttl_setting].total_seconds()


def test_plugin_job_reports_rows_saved(
    fresh_db, app, ingestion_plugin, ingestion_assets
):
    """A rerun whose beliefs are unchanged reports that it saved nothing, while it computed as much as the first run."""
    root, sensors = ingestion_assets
    automation = make_automation(fresh_db, root, sensors[0], parameters={"value": 3.0})
    n_rows = []
    for _ in range(2):
        job = Job.fetch(
            run_automation(automation)["job_id"], connection=app.redis_connection
        )
        work_on_rq(app.queues["ingestion"], job=job)
        job.refresh()
        assert job.is_finished, job.exc_info
        n_rows.append(job.return_value())
    assert n_rows == [
        {
            "outputs": [
                {
                    "sensor": sensors[0].id,
                    "num-computed-beliefs": 1,
                    "num-recorded-beliefs": 1,
                }
            ]
        },
        {
            "outputs": [
                {
                    "sensor": sensors[0].id,
                    "num-computed-beliefs": 1,
                    "num-recorded-beliefs": 0,
                }
            ]
        },
    ]


def test_plugin_rejects_outputs_outside_asset_tree(
    fresh_db, ingestion_plugin, ingestion_assets
):
    root, sensors = ingestion_assets
    with pytest.raises(ValueError, match="descendant|subtree|belong"):
        make_automation(fresh_db, root, sensors[2])


def test_missing_plugin_cannot_run(fresh_db, app, ingestion_plugin, ingestion_assets):
    root, sensors = ingestion_assets
    automation = make_automation(fresh_db, root, sensors[0])
    del app.automation_handlers["mock-ingestion"]
    with pytest.raises(NotImplementedError, match="mock-ingestion"):
        run_automation(automation)


def test_cross_organisation_input_rejected(
    fresh_db, app, ingestion_plugin, ingestion_assets, setup_roles_users_fresh_db
):
    root, sensors = ingestion_assets
    user = fresh_db.session.get(User, setup_roles_users_fresh_db["Test Prosumer User"])
    root.owner = user.account
    sensors[0].generic_asset.owner = user.account
    fresh_db.session.commit()
    with app.test_request_context():
        login_user(user)
        try:
            with pytest.raises(Forbidden):
                create_automation(
                    root,
                    "Forbidden input",
                    "0 * * * *",
                    automation_type="mock-ingestion",
                    config={"sensor": sensors[0].id, "input-sensor": sensors[2].id},
                    check_permissions=True,
                )
        finally:
            logout_user()


@pytest.mark.parametrize("revocation", ["inactive", "organisation", "deleted"])
def test_plugin_execution_rechecks_creator_permissions(
    fresh_db,
    app,
    ingestion_plugin,
    ingestion_assets,
    setup_roles_users_fresh_db,
    revocation,
):
    root, sensors = ingestion_assets
    user = fresh_db.session.get(User, setup_roles_users_fresh_db["Test Prosumer User"])
    root.owner = user.account
    fresh_db.session.commit()
    with app.test_request_context():
        login_user(user)
        try:
            automation = make_automation(
                fresh_db, root, sensors[0], check_permissions=True
            )
        finally:
            logout_user()
    assert automation.execution_user_id == user.id
    if revocation == "inactive":
        user.active = False
    elif revocation == "deleted":
        fresh_db.session.delete(user)
    else:
        root.owner = sensors[2].generic_asset.owner
    fresh_db.session.commit()
    with pytest.raises(Forbidden):
        run_automation(automation)
    assert app.queues["ingestion"].count == 0


def test_worker_rechecks_permissions_after_queueing(
    fresh_db,
    app,
    ingestion_plugin,
    ingestion_assets,
    setup_roles_users_fresh_db,
):
    root, sensors = ingestion_assets
    user = fresh_db.session.get(User, setup_roles_users_fresh_db["Test Prosumer User"])
    root.owner = user.account
    fresh_db.session.commit()
    with app.test_request_context():
        login_user(user)
        try:
            automation = make_automation(
                fresh_db, root, sensors[0], check_permissions=True
            )
        finally:
            logout_user()
    result = run_automation(automation)
    user.active = False
    fresh_db.session.commit()
    job = Job.fetch(result["job_id"], connection=app.redis_connection)
    work_on_rq(app.queues["ingestion"], job=job)
    job.refresh()
    assert job.is_failed
    assert fresh_db.session.query(TimedBelief).count() == 0


def test_worker_rejects_undeclared_output(
    fresh_db, app, ingestion_plugin, ingestion_assets, monkeypatch
):
    root, sensors = ingestion_assets
    automation = make_automation(fresh_db, root, sensors[0])
    original_compute = MockIngestionGenerator._compute

    def compute_with_undeclared_output(generator, value):
        result = original_compute(generator, value)
        result[0]["sensor"] = sensors[1]
        return result

    monkeypatch.setattr(
        MockIngestionGenerator, "_compute", compute_with_undeclared_output
    )
    result = run_automation(automation)
    job = Job.fetch(result["job_id"], connection=app.redis_connection)
    work_on_rq(app.queues["ingestion"], job=job)
    job.refresh()
    assert job.is_failed
    # Refused the same way as any data generator's unchecked output, naming the automation and the sensor.
    failure = job.latest_result().exc_string
    assert "GeneratorWritesUncheckedSensor" in failure, failure
    assert f"automation {automation.id}" in failure
    assert str(sensors[1].id) in failure
    assert fresh_db.session.query(TimedBelief).count() == 0


@pytest.mark.parametrize("during_worker", [False, True])
def test_plugin_generator_version_must_match(
    fresh_db, app, ingestion_plugin, ingestion_assets, monkeypatch, during_worker
):
    root, sensors = ingestion_assets
    automation = make_automation(fresh_db, root, sensors[0])
    result = run_automation(automation) if during_worker else None
    monkeypatch.setattr(MockIngestionGenerator, "__version__", "2.0")
    if during_worker:
        job = Job.fetch(result["job_id"], connection=app.redis_connection)
        work_on_rq(app.queues["ingestion"], job=job)
        job.refresh()
        assert job.is_failed
        assert "Recreate" in job.latest_result().exc_string
    else:
        with pytest.raises(ValueError, match="Recreate"):
            run_automation(automation)
    assert fresh_db.session.query(TimedBelief).count() == 0


def test_worker_requires_installed_plugin(
    fresh_db, app, ingestion_plugin, ingestion_assets
):
    root, sensors = ingestion_assets
    automation = make_automation(fresh_db, root, sensors[0])
    result = run_automation(automation)
    del app.automation_handlers["mock-ingestion"]
    job = Job.fetch(result["job_id"], connection=app.redis_connection)
    work_on_rq(app.queues["ingestion"], job=job)
    job.refresh()
    assert job.is_failed
    assert "Install or enable" in job.latest_result().exc_string
    assert fresh_db.session.query(TimedBelief).count() == 0


def test_a_source_of_another_version_is_refused_at_creation(
    app, fresh_db, ingestion_plugin, ingestion_assets
):
    """A source recording another version of the plugin is refused when the automation is created.

    Every run checks this too, so accepting it here would make an automation that can only ever fail.
    """
    from flexmeasures.data.automations import get_automation_handler
    from flexmeasures.data.models.data_sources import DataSource

    root, sensors = ingestion_assets
    handler = get_automation_handler("mock-ingestion")
    stale_source = DataSource(
        name="Mock ingestion",
        type=handler.generator_class.__data_generator_base__,
        model=handler.generator_class.__name__,
        version="0.0.1",
        attributes={"data_generator": {"config": {"sensor": sensors[0].id}}},
    )
    fresh_db.session.add(stale_source)
    fresh_db.session.flush()
    assert stale_source.version != handler.installed_generator_version()

    with pytest.raises(ValidationError, match="0.0.1"):
        create_automation(
            asset=root,
            name="Ingestion from a stale source",
            cronstr="0 * * * *",
            automation_type="mock-ingestion",
            source=stale_source,
        )


def test_a_source_that_is_not_the_users_to_work_with_is_refused_for_a_plugin_type(
    app, fresh_db, ingestion_plugin, ingestion_assets, setup_roles_users_fresh_db
):
    """An automation of a plugin type takes its own branch, which used to reach no source check at all.

    Naming a source records the automation's results under it, so a plugin's type is held to the same rule as the built-in ones.
    """
    from flexmeasures.data.automations import get_automation_handler
    from flexmeasures.data.models.data_sources import DataSource

    root, sensors = ingestion_assets
    user = fresh_db.session.get(User, setup_roles_users_fresh_db["Test Prosumer User"])
    root.owner = user.account
    sensors[0].generic_asset.owner = user.account
    someone_else = fresh_db.session.scalars(
        select(Account).filter(Account.id != user.account_id)
    ).first()
    handler = get_automation_handler("mock-ingestion")
    foreign_source = DataSource(
        name="Mock ingestion",
        type=handler.generator_class.__data_generator_base__,
        model=handler.generator_class.__name__,
        version=handler.installed_generator_version(),
        attributes={"data_generator": {"config": {"sensor": sensors[0].id}}},
        account=someone_else,
    )
    fresh_db.session.add(foreign_source)
    fresh_db.session.commit()

    with app.test_request_context():
        login_user(user)
        try:
            with pytest.raises(Forbidden) as refusal:
                create_automation(
                    asset=root,
                    name="Ingestion under someone else's source",
                    cronstr="0 * * * *",
                    automation_type="mock-ingestion",
                    source=foreign_source,
                    check_permissions=True,
                )
            # The message the API reports sits on `api_message`, as it does for the built-in types.
            assert "not yours to work with" in refusal.value.api_message
        finally:
            logout_user()


def _claimed_run(fresh_db, automation):
    """Return the durable run a runner would have claimed for this automation."""
    from datetime import datetime, timezone

    from flexmeasures.data.models.automations import AutomationRun

    run = AutomationRun(
        automation=automation,
        scheduled_at=datetime(2026, 8, 5, 1, 0, tzinfo=timezone.utc),
        revision=automation.revision,
        automation_type=automation.type,
        generator_id=automation.generator_id,
        dispatch_state="claimed",
        execution_state="pending",
        parameters=dict(automation.parameters),
        plan={},
    )
    fresh_db.session.add(run)
    fresh_db.session.commit()
    return run


def test_a_plugin_run_records_how_its_job_ended(
    fresh_db, app, ingestion_plugin, ingestion_assets
):
    """A plugin run names itself on its job, records the job, and succeeds once a worker finished it."""
    from flexmeasures.data.models.automations import AutomationRun

    root, sensors = ingestion_assets
    automation = make_automation(fresh_db, root, sensors[0], parameters={"value": 3})
    run = _claimed_run(fresh_db, automation)
    run_id = run.id

    result = run_automation(automation, automation_run=run)
    job = Job.fetch(result["job_id"], connection=app.redis_connection)
    assert job.meta["trigger"]["automation_run_id"] == run_id
    work_on_rq(app.queues["ingestion"], job=job)

    fresh_db.session.expire_all()
    run = fresh_db.session.get(AutomationRun, run_id)
    assert [(intent.logical_job_key, intent.status) for intent in run.job_intents] == [
        ("job", "succeeded")
    ]
    assert run.execution_state == "succeeded"


def test_a_failed_plugin_run_is_reported_by_monitoring(
    fresh_db, app, ingestion_plugin, ingestion_assets, monkeypatch
):
    """A plugin run whose job failed on the worker shows up in the host's monitoring digest, with the job's error."""
    from flexmeasures.cli.monitor import monitor_automations
    from flexmeasures.data.services.automations import (
        mark_automation_run_dispatch_queued,
    )

    root, sensors = ingestion_assets
    automation = make_automation(fresh_db, root, sensors[0], parameters={"value": 3})
    run = _claimed_run(fresh_db, automation)

    def fail_to_ingest(generator, value):
        raise ConnectionError("The meter portal is down.")

    monkeypatch.setattr(MockIngestionGenerator, "_compute", fail_to_ingest)
    result = run_automation(automation, automation_run=run)
    # Its dispatch went through, as a runner would record, so only its execution can fail.
    mark_automation_run_dispatch_queued(run.id)
    work_on_rq(
        app.queues["ingestion"],
        job=Job.fetch(result["job_id"], connection=app.redis_connection),
    )

    with app.mail.record_messages() as outbox:
        result = app.test_cli_runner().invoke(
            monitor_automations, ["--recipient", "ops@example.test"]
        )

    assert result.exit_code == 0, result.output
    assert len(outbox) == 1
    body = outbox[0].body
    assert f"Automation {automation.id} '{automation.name}' ({automation.type})" in body
    assert "failed once (execution failed: 1)" in body
    assert "last error: ConnectionError: The meter portal is down." in body


def _fail_once(monkeypatch, generator_class) -> list:
    """Make the first computation of a plugin's generator fail, as on a service that is briefly down, and return its calls."""
    compute = generator_class._compute
    calls = []

    def fail_once(generator, **parameters):
        calls.append(parameters)
        if len(calls) == 1:
            raise ConnectionError("The meter portal is down.")
        return compute(generator, **parameters)

    monkeypatch.setattr(generator_class, "_compute", fail_once)
    return calls


def test_a_failed_plugin_job_is_retried_when_its_type_declares_that_safe(
    fresh_db,
    app,
    ingestion_plugin,
    ingestion_assets,
    monkeypatch,
    freeze_server_now,
):
    """The same job is queued again after its delay, so the run succeeds without a second job, and saves its results once."""
    from datetime import datetime, timezone

    from flexmeasures.data.models.automations import AutomationRun
    from flexmeasures.data.services.automations import retry_failed_automation_jobs

    now = datetime(2026, 8, 5, 1, 0, tzinfo=timezone.utc)
    freeze_server_now(now)
    root, sensors = ingestion_assets
    automation = make_automation(
        fresh_db,
        root,
        sensors[0],
        parameters={"value": 3},
        max_job_retries=1,
        job_retry_delay=timedelta(minutes=10),
    )
    run = _claimed_run(fresh_db, automation)
    run_id = run.id
    calls = _fail_once(monkeypatch, MockIngestionGenerator)
    queue = app.queues["ingestion"]

    job_id = run_automation(automation, automation_run=run)["job_id"]
    work_on_rq(queue)

    run = fresh_db.session.get(AutomationRun, run_id)
    assert (run.execution_state, run.job_intents[0].status) == ("running", "failed")

    retry_failed_automation_jobs(now + timedelta(minutes=9))
    assert queue.job_ids == [], "the retry waits for its delay"

    retry_failed_automation_jobs(now + timedelta(minutes=10))
    assert queue.job_ids == [job_id], "the same job is queued again"
    work_on_rq(queue)

    fresh_db.session.expire_all()
    run = fresh_db.session.get(AutomationRun, run_id)
    assert run.execution_state == "succeeded"
    assert [(intent.rq_job_id, intent.retry_count) for intent in run.job_intents] == [
        (job_id, 1)
    ]
    assert calls == [{"value": 3}, {"value": 3}]
    assert len(fresh_db.session.scalars(select(TimedBelief)).all()) == 1


def test_a_plugin_type_does_not_retry_unless_it_declares_that_safe(
    fresh_db, app, ingestion_plugin, ingestion_assets, monkeypatch
):
    """A job that may do harm when run twice is left failed, and its automation cannot ask for retries.

    That also goes for an automation that set them while an earlier version of its plugin still declared them safe.
    """
    from flexmeasures.data.models.automations import AutomationRun

    root, sensors = ingestion_assets
    automation = make_automation(
        fresh_db, root, sensors[0], parameters={"value": 3}, max_job_retries=1
    )
    app.automation_handlers["mock-ingestion"] = replace(
        app.automation_handlers["mock-ingestion"], safe_to_retry=False
    )

    with pytest.raises(ValidationError) as exc_info:
        make_automation(
            fresh_db, root, sensors[0], parameters={"value": 3}, max_job_retries=1
        )
    assert "does not declare its jobs safe to retry" in str(exc_info.value.messages)
    fresh_db.session.rollback()

    run = _claimed_run(fresh_db, automation)
    run_id = run.id
    _fail_once(monkeypatch, MockIngestionGenerator)
    job_id = run_automation(automation, automation_run=run)["job_id"]
    work_on_rq(
        app.queues["ingestion"], job=Job.fetch(job_id, connection=app.redis_connection)
    )
    run = fresh_db.session.get(AutomationRun, run_id)
    assert run.execution_state == "failed"
    assert run.job_intents[0].retry_due_at is None


@pytest.mark.parametrize("safe_to_retry", [True, False])
def test_a_plugin_job_that_lost_its_worker_is_only_retried_if_its_type_declares_that_safe(
    fresh_db, app, ingestion_plugin, ingestion_assets, freeze_server_now, safe_to_retry
):
    """A worker may disappear halfway through a job, so a type that did not declare its jobs safe to retry is not retried even then."""
    from datetime import datetime, timezone

    from rq.exceptions import AbandonedJobError

    from flexmeasures.data.models.automations import AutomationRun
    from flexmeasures.data.services.automations import record_automation_job_failed

    freeze_server_now(datetime(2026, 8, 5, 1, 0, tzinfo=timezone.utc))
    app.automation_handlers["mock-ingestion"] = replace(
        app.automation_handlers["mock-ingestion"], safe_to_retry=safe_to_retry
    )
    root, sensors = ingestion_assets
    automation = make_automation(fresh_db, root, sensors[0], parameters={"value": 3})
    assert automation.max_job_retries == 0
    run = _claimed_run(fresh_db, automation)
    run_id = run.id
    run_automation(automation, automation_run=run)

    record_automation_job_failed(
        run_id, run.job_intents[0].logical_job_key, AbandonedJobError()
    )

    run = fresh_db.session.get(AutomationRun, run_id)
    assert run.execution_state == ("running" if safe_to_retry else "failed")
    assert (run.job_intents[0].retry_due_at is not None) == safe_to_retry


@pytest.mark.parametrize("outcome", ["succeeded", "failed"])
def test_a_job_that_ended_before_it_was_recorded_as_queued_keeps_its_outcome(
    fresh_db, app, ingestion_plugin, ingestion_assets, monkeypatch, outcome
):
    """A worker may finish a job before the runner gets to record that it was queued, which must not undo what the worker recorded."""
    from flexmeasures.data.models.automations import AutomationRun

    def fail(self, value):
        raise ValueError("no readings to ingest")

    if outcome == "failed":
        monkeypatch.setattr(MockIngestionGenerator, "_compute", fail)
    root, sensors = ingestion_assets
    automation = make_automation(fresh_db, root, sensors[0], parameters={"value": 3})
    run = _claimed_run(fresh_db, automation)
    run_id = run.id
    queue = app.queues["ingestion"]
    enqueue_job = queue.enqueue_job

    def enqueue_and_work(job):
        monkeypatch.setattr(queue, "enqueue_job", enqueue_job)
        enqueue_job(job)
        work_on_rq(queue)

    monkeypatch.setattr(queue, "enqueue_job", enqueue_and_work)
    run_automation(automation, automation_run=run)

    fresh_db.session.expire_all()
    run = fresh_db.session.get(AutomationRun, run_id)
    assert (run.execution_state, run.job_intents[0].status) == (outcome, outcome)
    assert run.dispatch_state == "queued"
    if outcome == "failed":
        assert (run.last_error_type, run.last_error_message) == (
            "ValueError",
            "no readings to ingest",
        )


@pytest.mark.parametrize("failing_step", ["before queueing", "after queueing"])
def test_a_plugin_run_that_failed_to_be_queued_is_queued_once(
    fresh_db,
    app,
    ingestion_plugin,
    ingestion_assets,
    monkeypatch,
    freeze_server_now,
    failing_step,
):
    """A second attempt queues the run's job only if the first one did not, whether or not the type declares its jobs safe to retry."""
    from datetime import datetime, timezone

    from flexmeasures.cli.jobs import run_automations
    from flexmeasures.data.models.automations import AutomationRun

    app.automation_handlers["mock-ingestion"] = replace(
        app.automation_handlers["mock-ingestion"], safe_to_retry=False
    )
    due_at = datetime(2026, 8, 5, 1, 0, tzinfo=timezone.utc)
    freeze_server_now(due_at)
    root, sensors = ingestion_assets
    make_automation(fresh_db, root, sensors[0], parameters={"value": 3}, timezone="UTC")
    queue = app.queues["ingestion"]
    broken, method = (
        (queue, "enqueue_job")
        if failing_step == "before queueing"
        else (app.job_map, "add")
    )

    def drop_connection(*args, **kwargs):
        raise ConnectionError("The connection dropped.")

    runner = app.test_cli_runner()
    with monkeypatch.context() as patch:
        patch.setattr(broken, method, drop_connection)
        runner.invoke(run_automations)
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    job_id = f"automation-run-{run.id}-job"
    assert run.attempt_count == 1
    assert run.dispatch_completed_at is None
    assert queue.job_ids == ([] if failing_step == "before queueing" else [job_id])

    freeze_server_now(due_at + timedelta(minutes=1))
    result = runner.invoke(run_automations)
    assert result.exit_code == 0, result.output
    assert (
        "queued 1 mock-ingestion job(s) for asset"
        if failing_step == "before queueing"
        else "queued 0 mock-ingestion job(s) for asset"
    ) in result.output
    assert ("(an earlier attempt already queued 1)" in result.output) == (
        failing_step == "after queueing"
    )
    assert queue.job_ids == [job_id]
    # The first attempt may have queued the job without indexing it, which the second one makes up for.
    assert [job.id for job in app.job_map.get(root.id, "ingestion", "asset")] == [
        job_id
    ]
    work_on_rq(queue)

    fresh_db.session.expire_all()
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    assert (run.attempt_count, run.dispatch_state, run.execution_state) == (
        2,
        "queued",
        "succeeded",
    )
    assert len(fresh_db.session.scalars(select(TimedBelief)).all()) == 1


def test_only_a_type_declared_safe_to_requeue_is_dispatched_again(
    app, ingestion_plugin
):
    """A handler may queue its jobs in a way of its own, which FlexMeasures cannot tell apart from its own, so a plugin's type says whether a second attempt is safe.

    So a handler overriding ``run``, to log, say, keeps dispatch retries as long as it declares them safe.
    """
    from flexmeasures.data.services.automations import types_retrying_dispatch

    class LoggingHandler(AutomationHandler):
        def run(self, automation, automation_run=None, scheduled_at=None):
            return super().run(automation, automation_run, scheduled_at)

    assert {"forecasting", "scheduling", "reporting", "mock-ingestion"} <= set(
        types_retrying_dispatch()
    )
    handler = app.automation_handlers["mock-ingestion"]
    app.automation_handlers["mock-ingestion"] = replace(handler, safe_to_requeue=False)
    assert "mock-ingestion" not in types_retrying_dispatch()
    app.automation_handlers["mock-ingestion"] = LoggingHandler(
        "mock-ingestion",
        "Logging",
        generator_class=MockIngestionGenerator,
        safe_to_requeue=True,
    )
    assert "mock-ingestion" in types_retrying_dispatch()


@pytest.mark.parametrize("edited", ["after queueing", "before dispatching"])
def test_a_run_planned_before_an_edit_computes_what_it_was_planned_with(
    fresh_db, app, ingestion_plugin, ingestion_assets, edited
):
    """A run, and the job it queues, compute with the data source and the parameters the run was planned with, also when the automation was edited since.

    The edit moves the automation onto another data source writing to another sensor,
    so a job computing the edited definition would record on that sensor, and one held to it would be refused.
    """
    from flexmeasures.data.models.automations import AutomationRun
    from flexmeasures.data.services.automations import update_automation

    root, sensors = ingestion_assets
    automation = make_automation(fresh_db, root, sensors[0], parameters={"value": 3})
    planned_source_id = automation.generator_id
    run = _claimed_run(fresh_db, automation)
    run_id = run.id

    def edit():
        update_automation(
            automation, config={"sensor": sensors[1].id}, parameters={"value": 9}
        )
        fresh_db.session.commit()
        assert automation.generator_id != planned_source_id

    if edited == "before dispatching":
        edit()
    result = run_automation(automation, automation_run=run)
    if edited == "after queueing":
        edit()
    job = Job.fetch(result["job_id"], connection=app.redis_connection)
    work_on_rq(app.queues["ingestion"], job=job)
    job.refresh()
    assert job.is_finished, job.exc_info

    beliefs = fresh_db.session.scalars(select(TimedBelief)).all()
    assert [(b.sensor_id, b.event_value, b.source_id) for b in beliefs] == [
        (sensors[0].id, 3, planned_source_id)
    ]
    fresh_db.session.expire_all()
    assert fresh_db.session.get(AutomationRun, run_id).execution_state == "succeeded"


@pytest.mark.parametrize(
    "asset_is_public, meter_is_public, plugin_names_provider, expected_account",
    [
        (False, False, True, "Ingestion organisation"),
        (False, True, True, "Ingestion organisation"),
        (True, False, True, "Ingestion organisation"),
        (True, True, True, "Market data provider"),
        (True, True, False, None),
    ],
)
def test_the_provider_a_plugin_names_owns_the_source_only_on_public_assets(
    fresh_db,
    monkeypatch,
    ingestion_plugin,
    ingestion_assets,
    asset_is_public,
    meter_is_public,
    plugin_names_provider,
    expected_account,
):
    """The source goes to the organisation owning the asset, then to the one owning the sensor's asset, and only then to the provider."""
    root, sensors = ingestion_assets
    meter = sensors[1]
    if asset_is_public:
        root.owner = None
    if meter_is_public:
        meter.generic_asset.owner = None
    provider = Account(name="Market data provider")
    fresh_db.session.add(provider)
    fresh_db.session.commit()
    if plugin_names_provider:
        monkeypatch.setattr(
            MockIngestionGenerator, "get_provider_account", lambda self: provider
        )

    automation = make_automation(fresh_db, root, meter)

    account = automation.generator.account
    assert (account.name if account else None) == expected_account
    # The same configuration finds the same source again.
    assert make_automation(fresh_db, root, meter).generator is automation.generator


def test_a_generator_run_outside_an_automation_records_under_the_provider_too(
    fresh_db, monkeypatch, ingestion_plugin, ingestion_assets
):
    """A generator that looks up its own source follows the same order as an automation does."""
    _, sensors = ingestion_assets
    provider = Account(name="Market data provider")
    fresh_db.session.add(provider)
    fresh_db.session.commit()
    monkeypatch.setattr(
        MockIngestionGenerator, "get_provider_account", lambda self: provider
    )
    generator = MockIngestionGenerator(config={"sensor": sensors[0].id})
    assert generator.source_account.name == "Ingestion organisation"

    sensors[0].generic_asset.owner = None
    assert generator.source_account == provider
