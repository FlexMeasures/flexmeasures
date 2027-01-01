from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import re

import pytest
import yaml
import pytz
from types import SimpleNamespace

from sqlalchemy import select

from flexmeasures import Sensor
from flexmeasures.data.models.audit_log import AssetAuditLog
from flexmeasures.data.models.automations import Automation, AutomationRun
from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType
from flexmeasures.cli.tests.utils import to_flags
from flexmeasures.data.services.generator_results import (
    GeneratorWritesUncheckedSensor,
)


@pytest.fixture(scope="function")
def clean_redis(app):
    app.redis_connection.flushdb()
    yield
    app.redis_connection.flushdb()


@pytest.fixture()
def automation_scope_assets(fresh_db, setup_dummy_data_fresh_db):
    root_sensor = fresh_db.session.get(Sensor, setup_dummy_data_fresh_db[0])
    root_asset = root_sensor.generic_asset
    asset_type = root_asset.generic_asset_type

    ancestor = GenericAsset(name="automation ancestor", generic_asset_type=asset_type)
    child = GenericAsset(
        name="automation child",
        generic_asset_type=asset_type,
        parent_asset=root_asset,
    )
    grandchild = GenericAsset(
        name="automation grandchild",
        generic_asset_type=asset_type,
        parent_asset=child,
    )
    unrelated = GenericAsset(name="automation unrelated", generic_asset_type=asset_type)
    root_asset.parent_asset = ancestor

    sensors = {"root": root_sensor}
    for name, asset in (
        ("ancestor", ancestor),
        ("child", child),
        ("grandchild", grandchild),
        ("unrelated", unrelated),
    ):
        sensors[name] = Sensor(
            f"{name} output",
            generic_asset=asset,
            event_resolution=root_sensor.event_resolution,
            unit=root_sensor.unit,
        )

    fresh_db.session.add_all(
        [ancestor, child, grandchild, unrelated, *sensors.values()]
    )
    fresh_db.session.commit()
    return {
        "root_asset": root_asset,
        "child_asset": child,
        "unrelated_asset": unrelated,
        "sensors": sensors,
    }


def test_add_automation_refuses_a_source_filtered_target_sensor(
    app, fresh_db, setup_dummy_data_fresh_db
):
    """The sources a forecaster trains on are named in its config, so an automation refuses them on the sensor to forecast.

    Created with them, the automation would be refused on every run instead,
    as its data source records a config that says nothing of them.
    """
    from flexmeasures.cli.data_add import add_automation

    sensor_id = setup_dummy_data_fresh_db[0]
    runner = app.test_cli_runner()

    result = runner.invoke(
        add_automation,
        to_flags(
            {
                "asset": 1,
                "name": "Filtered forecasts",
                "sensor": json.dumps({"sensor": sensor_id, "sources": [1]}),
            }
        ),
    )

    assert "Successfully created" not in result.output, result.output
    assert '"auto"' in result.output, result.output
    automation = fresh_db.session.execute(
        select(Automation).filter_by(name="Filtered forecasts")
    ).scalar_one_or_none()
    assert automation is None


def test_add_edit_delete_automation(app, fresh_db, setup_dummy_data_fresh_db):
    """Roundtrip: create an automation, edit it, then delete it, checking the audit log along the way."""
    from flexmeasures.cli.data_add import add_automation
    from flexmeasures.cli.data_edit import edit_automation
    from flexmeasures.cli.data_delete import delete_automation

    sensor_id = setup_dummy_data_fresh_db[0]
    runner = app.test_cli_runner()

    # add
    cli_input = {
        "asset": 1,
        "name": "Test forecasts",
        "cron": "0 6 * * *",
        "timezone": "Europe/Amsterdam",
        "sensor": sensor_id,
    }
    result = runner.invoke(add_automation, to_flags(cli_input))
    assert "Successfully created" in result.output, result.output
    automation = fresh_db.session.execute(
        select(Automation).filter_by(name="Test forecasts")
    ).scalar_one_or_none()
    assert automation is not None
    assert automation.active is True
    assert automation.type == "forecasting"
    assert automation.cronstr == "0 6 * * *"
    assert automation.timezone == "Europe/Amsterdam"
    # CLI option values are stored as provided (strings); they are coerced by the schema when the automation runs
    assert automation.parameters == {"sensor": str(sensor_id)}
    assert automation.generator is not None
    assert automation.generator.model == "TrainPredictPipeline"
    record = fresh_db.session.execute(
        select(AssetAuditLog).filter(AssetAuditLog.event.like("Created automation%"))
    ).scalar_one_or_none()
    assert record is not None
    assert record.event.endswith("via CLI."), record.event
    assert record.active_user_id is None  # no user acts through the CLI

    # edit
    result = runner.invoke(
        edit_automation,
        [
            "--id",
            automation.id,
            "--name",
            "Renamed",
            "--timezone",
            "UTC",
            "--deactivate",
        ],
    )
    assert "Successfully updated" in result.output, result.output
    assert automation.name == "Renamed"
    assert automation.timezone == "UTC"
    assert automation.active is False
    record = fresh_db.session.execute(
        select(AssetAuditLog).filter(AssetAuditLog.event.like("Updated automation%"))
    ).scalar_one_or_none()
    assert record is not None
    assert record.event.endswith("Via CLI."), record.event
    assert record.active_user_id is None  # no user acts through the CLI

    # delete
    result = runner.invoke(delete_automation, ["--id", automation.id, "--force"])
    assert "Successfully deleted" in result.output, result.output
    assert fresh_db.session.execute(select(Automation)).scalar_one_or_none() is None
    record = fresh_db.session.execute(
        select(AssetAuditLog).filter(AssetAuditLog.event.like("Deleted automation%"))
    ).scalar_one_or_none()
    assert record is not None
    assert record.event.endswith("via CLI."), record.event
    assert record.active_user_id is None  # no user acts through the CLI


def test_add_automation_default_cron(
    app, fresh_db, setup_dummy_data_fresh_db, freeze_server_now
):
    """Without --cron, an automation recurs daily."""
    from flexmeasures.cli.data_add import add_automation
    from flexmeasures.data.services.automations import (
        claim_due_automation_run,
        get_due_automations,
    )

    # create the automation before the midnight we check, as an automation does not replay runs from before it existed.
    # The automation takes its timezone from its asset, whose sensors carry the default UTC.
    midnight = datetime(2026, 7, 11, 0, 0, tzinfo=pytz.utc)
    freeze_server_now(midnight - timedelta(hours=3))

    sensor_id = setup_dummy_data_fresh_db[0]
    runner = app.test_cli_runner()
    result = runner.invoke(
        add_automation,
        to_flags({"asset": 1, "name": "Daily forecasts", "sensor": sensor_id}),
    )
    assert "Successfully created" in result.output, result.output
    automation = fresh_db.session.execute(
        select(Automation).filter_by(name="Daily forecasts")
    ).scalar_one()
    assert automation.cronstr == "0 0 * * *"

    # due at midnight in the automation's timezone
    due = get_due_automations(midnight)
    assert [d.automation.id for d in due] == [automation.id]

    # and, once claimed, not handed out again an hour later
    assert claim_due_automation_run(due[0]) is not None
    assert get_due_automations(midnight + timedelta(hours=1)) == []


def test_add_automation_source_conflicts_with_forecaster(
    app, fresh_db, setup_dummy_data_fresh_db
):
    """--source already determines the forecaster and its config, so combining them fails."""
    from flexmeasures.cli.data_add import add_automation

    sensor_id = setup_dummy_data_fresh_db[0]
    runner = app.test_cli_runner()
    # first create an automation, so that a data source with a forecaster config exists
    result = runner.invoke(
        add_automation,
        to_flags({"asset": 1, "name": "First", "sensor": sensor_id}),
    )
    assert "Successfully created" in result.output, result.output
    source_id = (
        fresh_db.session.execute(select(Automation).filter_by(name="First"))
        .scalar_one()
        .generator_id
    )

    result = runner.invoke(
        add_automation,
        to_flags(
            {
                "asset": 1,
                "name": "Second",
                "sensor": sensor_id,
                "source": source_id,
                "forecaster": "TrainPredictPipeline",
            }
        ),
    )
    assert result.exit_code != 0
    assert "--data-generator cannot be combined with --source" in result.output

    # a configuration option given on the command line conflicts, too
    result = runner.invoke(
        add_automation,
        to_flags(
            {
                "asset": 1,
                "name": "Second",
                "sensor": sensor_id,
                "source": source_id,
                "regressors": sensor_id,
            }
        ),
    )
    assert result.exit_code != 0
    assert "--regressors cannot be combined with --source" in result.output

    # without the conflicting option, the same data source is simply reused
    result = runner.invoke(
        add_automation,
        to_flags(
            {"asset": 1, "name": "Second", "sensor": sensor_id, "source": source_id}
        ),
    )
    assert "Successfully created" in result.output, result.output
    assert (
        fresh_db.session.execute(select(Automation).filter_by(name="Second"))
        .scalar_one()
        .generator_id
        == source_id
    )


def test_automation_sensors(app, fresh_db, setup_dummy_data_fresh_db):
    """An automation knows which sensors it reads from and writes to."""
    from flexmeasures.cli.data_add import add_automation
    from flexmeasures.data.services.automations import get_automations_feeding_sensor

    sensor_id, regressor_id = setup_dummy_data_fresh_db[0], setup_dummy_data_fresh_db[1]
    runner = app.test_cli_runner()
    result = runner.invoke(
        add_automation,
        to_flags(
            {
                "asset": 1,
                "name": "Test forecasts",
                "sensor": sensor_id,
                "regressors": regressor_id,
            }
        ),
    )
    assert "Successfully created" in result.output, result.output
    automation = fresh_db.session.execute(
        select(Automation).filter_by(name="Test forecasts")
    ).scalar_one()
    assert [sensor.id for sensor in automation.output_sensors] == [sensor_id]
    assert sorted(sensor.id for sensor in automation.input_sensors) == sorted(
        [sensor_id, regressor_id]
    )

    sensor = fresh_db.session.get(Sensor, sensor_id)
    assert [a.id for a in get_automations_feeding_sensor(sensor)] == [automation.id]


def test_delete_sensor_warns_about_automations_using_it(
    app, fresh_db, setup_dummy_data_fresh_db
):
    """Deleting a sensor an automation uses is possible, but says which automations will break."""
    from flexmeasures.cli.data_add import add_automation
    from flexmeasures.cli.data_delete import delete_sensor

    sensor_id, regressor_id = setup_dummy_data_fresh_db[0], setup_dummy_data_fresh_db[1]
    runner = app.test_cli_runner()
    result = runner.invoke(
        add_automation,
        to_flags(
            {
                "asset": 1,
                "name": "Test forecasts",
                "sensor": sensor_id,
                "regressors": regressor_id,
            }
        ),
    )
    assert "Successfully created" in result.output, result.output

    # The regressor is only an input, so it is the case that get_automations_feeding_sensor misses.
    result = runner.invoke(delete_sensor, to_flags({"id": regressor_id}), input="n\n")
    assert "is used by automation 'Test forecasts'" in result.output, result.output

    # A sensor no automation refers to is deleted without such a warning.
    unrelated = Sensor(
        name="unrelated",
        generic_asset=fresh_db.session.get(Sensor, sensor_id).generic_asset,
        event_resolution=timedelta(minutes=15),
    )
    fresh_db.session.add(unrelated)
    fresh_db.session.commit()
    result = runner.invoke(delete_sensor, to_flags({"id": unrelated.id}), input="n\n")
    assert "is used by automation" not in result.output, result.output


def test_automation_sensors_with_source_filtered_regressor(
    app, fresh_db, setup_dummy_data_fresh_db
):
    """A regressor that filters on sources still counts as an input sensor.

    The source filters only narrow down which beliefs are read from that sensor,
    so leaving it out would understate which sensors the automation reads from.
    """
    from flexmeasures.cli.data_add import add_automation

    sensor_id, regressor_id = setup_dummy_data_fresh_db[0], setup_dummy_data_fresh_db[1]
    runner = app.test_cli_runner()
    result = runner.invoke(
        add_automation,
        to_flags(
            {
                "asset": 1,
                "name": "Filtered regressor forecasts",
                "sensor": sensor_id,
                "regressors": json.dumps(
                    [{"sensor": regressor_id, "source-types": ["forecaster"]}]
                ),
            }
        ),
    )
    assert "Successfully created" in result.output, result.output
    automation = fresh_db.session.execute(
        select(Automation).filter_by(name="Filtered regressor forecasts")
    ).scalar_one()
    assert sorted(sensor.id for sensor in automation.input_sensors) == sorted(
        [sensor_id, regressor_id]
    )


def test_automation_sensors_are_unknown_rather_than_empty(
    app, fresh_db, setup_dummy_data_fresh_db
):
    """When the sensors cannot be worked out, only the display helper is allowed to report none.

    Reporting no sensors to an access check would let the automation pass every check on the sensors it involves,
    so the strict helper raises instead.
    """
    from flexmeasures.cli.data_add import add_automation
    from flexmeasures.data.services.automations import (
        AutomationSensorsUnknown,
        get_automation_sensors,
        resolve_automation_sensors,
    )

    sensor_id = setup_dummy_data_fresh_db[0]
    runner = app.test_cli_runner()
    result = runner.invoke(
        add_automation,
        to_flags({"asset": 1, "name": "Broken forecasts", "sensor": sensor_id}),
    )
    assert "Successfully created" in result.output, result.output
    automation = fresh_db.session.execute(
        select(Automation).filter_by(name="Broken forecasts")
    ).scalar_one()

    # the parameters no longer load, as happens when a sensor referred to has been deleted
    automation.parameters = {"sensor": "no-such-sensor"}
    fresh_db.session.commit()

    assert get_automation_sensors(automation) == {
        "input_sensors": [],
        "output_sensors": [],
    }
    with pytest.raises(AutomationSensorsUnknown):
        resolve_automation_sensors(automation)


@pytest.mark.parametrize("cronstr", ["not a cron string", "0 0 31 2 *"])
def test_add_automation_invalid_cron(app, setup_dummy_data_fresh_db, cronstr):
    from flexmeasures.cli.data_add import add_automation

    sensor_id = setup_dummy_data_fresh_db[0]
    runner = app.test_cli_runner()
    cli_input = {
        "asset": 1,
        "name": "Test forecasts",
        "cron": cronstr,
        "sensor": sensor_id,
    }
    result = runner.invoke(add_automation, to_flags(cli_input))
    assert result.exit_code != 0
    # NB click reports the offending value; once it reports the validation message
    # instead (see PR #2303), the cron string's own error text shows up here.
    assert "Invalid value" in result.output


def test_add_automation_defaults_to_the_assets_timezone(
    app, fresh_db, setup_dummy_data_fresh_db, monkeypatch
):
    """An automation recurs in the timezone of what it automates, not of where the server stands.

    The asset's timezone is read from its own attribute, or else from one of its sensors,
    and only an asset with neither falls back to the server's setting.
    """
    from flexmeasures.cli.data_add import add_automation

    monkeypatch.setitem(app.config, "FLEXMEASURES_TIMEZONE", "America/New_York")
    asset = fresh_db.session.get(GenericAsset, 1)
    # NB set_attribute only updates an attribute that is already there, so write it directly.
    asset.attributes = {**asset.attributes, "timezone": "Europe/Amsterdam"}
    fresh_db.session.commit()
    result = app.test_cli_runner().invoke(
        add_automation,
        [
            "--asset",
            "1",
            "--name",
            "Configured timezone",
            "--cron",
            "0 6 * * *",
            "--sensor",
            str(setup_dummy_data_fresh_db[0]),
            "--sensor-to-save",
            str(setup_dummy_data_fresh_db[0]),
        ],
    )

    assert result.exit_code == 0, result.output
    automation = fresh_db.session.scalars(select(Automation)).one()
    assert automation.timezone == "Europe/Amsterdam"
    # The success message reports the timezone that was stored, not the option that was left out.
    assert "in timezone 'Europe/Amsterdam'" in result.output


def test_edit_automation_refuses_or_warns_about_and_sets_the_run_user(
    app, fresh_db, setup_dummy_data_fresh_db, setup_roles_users_fresh_db, tmp_path
):
    """The CLI is trusted, so an edit is not checked against anyone's access, but it does check whom the automation runs as.

    An edit of what the automation computes, or of whom it runs as, is refused when that user could not run it, naming `--run-as`;
    other edits warn.
    `--run-as` picks the user to run as instead, which the audit log names, and refuses a user who is missing or inactive.
    """
    from flexmeasures.cli.data_add import add_automation
    from flexmeasures.cli.data_edit import edit_automation
    from flexmeasures.data.models.user import User

    runner = app.test_cli_runner()
    result = runner.invoke(
        add_automation,
        to_flags(
            {
                "asset": 1,
                "name": "Forecasts run as someone",
                "cron": "0 6 * * *",
                "sensor": setup_dummy_data_fresh_db[0],
            }
        ),
    )
    assert "Successfully created" in result.output, result.output
    automation = fresh_db.session.execute(select(Automation)).scalar_one()
    # A user without access to record data under the asset.
    supplier_id = setup_roles_users_fresh_db["Test Supplier User"]
    admin_id = setup_roles_users_fresh_db["Test Admin User"]
    automation.execution_user_id = supplier_id
    fresh_db.session.commit()

    refusal = (
        f"Automation {automation.id} runs as Test Supplier User (user {supplier_id}),"
        f" who does not have 'create-children' permission on sensor {setup_dummy_data_fresh_db[0]}."
    )
    result = runner.invoke(
        edit_automation, ["--id", str(automation.id), "--name", "Renamed"]
    )
    assert "Successfully updated" in result.output, result.output
    output = " ".join(result.output.split())
    assert f"Warning: the runs of this automation will be refused: {refusal}" in output
    # The CLI names its own way to take over, not those of the API or the edit form.
    assert (
        f"`flexmeasures edit automation --id {automation.id} --run-as <user id>`"
        in output
    )
    assert "Run as me" not in output and "run-as-me" not in output

    config_file = tmp_path / "config.json"
    config_file.write_text('{"train-period": "P60D"}')
    generator_id = automation.generator_id
    result = runner.invoke(
        edit_automation, ["--id", str(automation.id), "--config", str(config_file)]
    )
    assert result.exit_code != 0
    output = " ".join(result.output.split())
    assert (
        f"Automation {automation.id} was not changed, as every run would be refused: {refusal}"
        " Pass --run-as <user id> in the same command to run it as someone who may."
    ) in output
    fresh_db.session.expire_all()
    automation = fresh_db.session.get(Automation, automation.id)
    assert automation.generator_id == generator_id

    result = runner.invoke(
        edit_automation,
        [
            "--id",
            str(automation.id),
            "--config",
            str(config_file),
            "--run-as",
            str(admin_id),
        ],
    )
    assert "Successfully updated" in result.output, result.output
    assert "Warning" not in result.output
    fresh_db.session.expire_all()
    automation = fresh_db.session.get(Automation, automation.id)
    assert automation.execution_user_id == admin_id
    assert automation.generator_id != generator_id

    # Handing the runs to a user who could not run it is refused as well.
    result = runner.invoke(
        edit_automation, ["--id", str(automation.id), "--run-as", str(supplier_id)]
    )
    assert result.exit_code != 0
    assert (
        f"Automation {automation.id} was not changed, as the user named with --run-as could not run it:"
        f" Test Supplier User (user {supplier_id}) does not have"
        in " ".join(result.output.split())
    ), result.output
    fresh_db.session.expire_all()
    automation = fresh_db.session.get(Automation, automation.id)
    assert automation.execution_user_id == admin_id
    assert fresh_db.session.execute(
        select(AssetAuditLog).filter(
            AssetAuditLog.event.like(
                f"%runs as: Test Supplier User (user {supplier_id}) → Test Admin User (user {admin_id})%"
            )
        )
    ).scalar_one_or_none()

    inactive_id = setup_roles_users_fresh_db["Test Dummy User"]
    fresh_db.session.get(User, inactive_id).active = False
    fresh_db.session.commit()
    result = runner.invoke(
        edit_automation, ["--id", str(automation.id), "--run-as", str(inactive_id)]
    )
    assert result.exit_code != 0
    assert f"User {inactive_id} is missing or inactive" in result.output
    assert automation.execution_user_id == admin_id


def test_add_and_edit_automation_reject_invalid_timezone(
    app, fresh_db, setup_dummy_data_fresh_db
):
    from flexmeasures.cli.data_add import add_automation
    from flexmeasures.cli.data_edit import edit_automation

    runner = app.test_cli_runner()
    invalid_add = runner.invoke(
        add_automation,
        [
            "--asset",
            "1",
            "--name",
            "Invalid timezone",
            "--cron",
            "0 6 * * *",
            "--timezone",
            "Europe/NotAmsterdam",
            "--sensor",
            str(setup_dummy_data_fresh_db[0]),
        ],
    )
    assert invalid_add.exit_code != 0
    assert fresh_db.session.scalars(select(Automation)).all() == []

    valid_add = runner.invoke(
        add_automation,
        [
            "--asset",
            "1",
            "--name",
            "Valid timezone",
            "--cron",
            "0 6 * * *",
            "--timezone",
            "UTC",
            "--sensor",
            str(setup_dummy_data_fresh_db[0]),
        ],
    )
    assert valid_add.exit_code == 0, valid_add.output
    automation = fresh_db.session.scalars(select(Automation)).one()
    invalid_edit = runner.invoke(
        edit_automation,
        ["--id", str(automation.id), "--timezone", "Europe/NotAmsterdam"],
    )
    assert invalid_edit.exit_code != 0
    assert automation.timezone == "UTC"


@pytest.mark.parametrize(
    "edit_args",
    (
        ["--cron", "15 10 * * *"],
        ["--timezone", "Europe/Amsterdam"],
        ["--activate"],
    ),
)
def test_edit_automation_resets_cursor(
    app,
    fresh_db,
    setup_dummy_data_fresh_db,
    freeze_server_now,
    edit_args,
):
    from flexmeasures.cli.data_add import add_automation
    from flexmeasures.cli.data_edit import edit_automation

    freeze_server_now(datetime(2026, 1, 15, 8, 0, tzinfo=timezone.utc))
    runner = app.test_cli_runner()
    add_result = runner.invoke(
        add_automation,
        [
            "--asset",
            "1",
            "--name",
            "Rebased automation",
            "--cron",
            "0 10 * * *",
            "--timezone",
            "UTC",
            "--inactive",
            "--sensor",
            str(setup_dummy_data_fresh_db[0]),
        ],
    )
    assert add_result.exit_code == 0, add_result.output
    automation = fresh_db.session.scalars(select(Automation)).one()

    freeze_server_now(datetime(2026, 1, 15, 10, 0, tzinfo=timezone.utc))
    edit_result = runner.invoke(
        edit_automation, ["--id", str(automation.id), *edit_args]
    )

    assert edit_result.exit_code == 0, edit_result.output
    assert automation.cursor == datetime(2026, 1, 15, 9, 59, tzinfo=timezone.utc)


def test_add_automation_help_focuses_on_automation_options(app):
    """The forecast schema options are accepted, but kept out of the help text."""
    from flexmeasures.cli.data_add import add_automation

    result = app.test_cli_runner().invoke(add_automation, ["--help"])

    assert result.exit_code == 0, result.output
    for automation_option in (
        "--asset",
        "--name",
        "--cron",
        "--timezone",
        "--config",
        "--parameters",
        "--start-offset",
        "--end-offset",
        "--duration",
    ):
        assert automation_option in result.output
    for forecast_option in ("--sensor ", "--train-start"):
        assert forecast_option not in result.output


def test_add_automation_accepts_required_sensor_from_parameters_file(
    app, fresh_db, setup_dummy_data_fresh_db, tmp_path
):
    """The schema requires a sensor, but it may come from --parameters rather than the command line."""
    from flexmeasures.cli.data_add import add_automation

    parameters_file = tmp_path / "parameters.yml"
    parameters_file.write_text(f"sensor: {setup_dummy_data_fresh_db[0]}\n")

    result = app.test_cli_runner().invoke(
        add_automation,
        to_flags(
            {
                "asset": 1,
                "name": "YAML sensor",
                "parameters": str(parameters_file),
            }
        ),
    )

    assert "Successfully created" in result.output, result.output
    automation = fresh_db.session.execute(
        select(Automation).filter_by(name="YAML sensor")
    ).scalar_one()
    assert automation.parameters == {"sensor": setup_dummy_data_fresh_db[0]}


@pytest.mark.parametrize(
    ("output_sensor_name", "should_succeed"),
    (
        ("root", True),
        ("child", True),
        ("grandchild", True),
        ("unrelated", False),
        ("ancestor", False),
    ),
)
def test_add_automation_constrains_output_to_asset_subtree(
    app,
    fresh_db,
    automation_scope_assets,
    output_sensor_name,
    should_succeed,
):
    from flexmeasures.cli.data_add import add_automation

    root_asset = automation_scope_assets["root_asset"]
    output_sensor = automation_scope_assets["sensors"][output_sensor_name]

    result = app.test_cli_runner().invoke(
        add_automation,
        [
            "--asset",
            str(root_asset.id),
            "--name",
            f"{output_sensor_name} output",
            "--cron",
            "0 6 * * *",
            "--sensor",
            str(output_sensor.id),
        ],
    )

    automations = fresh_db.session.scalars(select(Automation)).all()
    if should_succeed:
        assert result.exit_code == 0, result.output
        assert len(automations) == 1
    else:
        assert result.exit_code != 0
        assert "must belong to asset" in result.output
        assert automations == []


def test_add_automation_constrains_explicit_output_sensor(
    app, fresh_db, automation_scope_assets
):
    from flexmeasures.cli.data_add import add_automation

    root_asset = automation_scope_assets["root_asset"]
    root_sensor = automation_scope_assets["sensors"]["root"]
    unrelated_sensor = automation_scope_assets["sensors"]["unrelated"]

    result = app.test_cli_runner().invoke(
        add_automation,
        [
            "--asset",
            str(root_asset.id),
            "--name",
            "unrelated explicit output",
            "--cron",
            "0 6 * * *",
            "--sensor",
            str(root_sensor.id),
            "--sensor-to-save",
            str(unrelated_sensor.id),
        ],
    )

    assert result.exit_code != 0
    assert "must belong to asset" in result.output
    assert fresh_db.session.scalars(select(Automation)).all() == []


@pytest.mark.parametrize(
    ("yaml_date", "expected_date"),
    (
        ("2026-07-31", "2026-07-31"),
        ("2026-07-31T06:00:00+01:00", "2026-07-31T06:00:00+01:00"),
    ),
)
def test_automation_option_files_normalize_yaml_dates(
    tmp_path, yaml_date, expected_date
):
    """An unquoted date in a YAML option file is kept as the string it was written as, so it can be stored as JSON.

    This is tested on the file loader itself, as an automation's parameters may not fix a moment in time anymore.
    """
    from flexmeasures.cli.data_add import _load_yaml_mapping

    parameters_file = tmp_path / "parameters.yaml"
    parameters_file.write_text(f"some-date: {yaml_date}\n")
    with open(parameters_file) as stream:
        assert _load_yaml_mapping(stream, "--parameters") == {
            "some-date": expected_date
        }


@pytest.mark.parametrize("option_name", ("--config", "--parameters"))
def test_add_automation_accepts_empty_yaml_file(
    app, setup_dummy_data_fresh_db, tmp_path, option_name
):
    from flexmeasures.cli.data_add import add_automation

    empty_file = tmp_path / "empty.yaml"
    empty_file.write_text("")
    result = app.test_cli_runner().invoke(
        add_automation,
        [
            "--asset",
            "1",
            "--name",
            "Empty YAML",
            "--cron",
            "0 6 * * *",
            option_name,
            str(empty_file),
            "--sensor",
            str(setup_dummy_data_fresh_db[0]),
        ],
    )

    assert result.exit_code == 0, result.output


@pytest.mark.parametrize("option_name", ("--config", "--parameters"))
def test_add_automation_rejects_non_object_yaml_file(
    app, setup_dummy_data_fresh_db, tmp_path, option_name
):
    from flexmeasures.cli.data_add import add_automation

    list_file = tmp_path / "list.yaml"
    list_file.write_text("- not\n- an\n- object\n")
    result = app.test_cli_runner().invoke(
        add_automation,
        [
            "--asset",
            "1",
            "--name",
            "Invalid YAML",
            "--cron",
            "0 6 * * *",
            option_name,
            str(list_file),
            "--sensor",
            str(setup_dummy_data_fresh_db[0]),
        ],
    )

    assert result.exit_code == 2, result.output
    assert "must contain a YAML or JSON object at the top level" in result.output
    assert "Traceback" not in result.output


@pytest.mark.parametrize("option_name", ("--config", "--parameters"))
def test_add_automation_rejects_malformed_yaml_file(
    app, setup_dummy_data_fresh_db, tmp_path, option_name
):
    from flexmeasures.cli.data_add import add_automation

    malformed_file = tmp_path / "malformed.yaml"
    malformed_file.write_text("field: [\n")
    result = app.test_cli_runner().invoke(
        add_automation,
        [
            "--asset",
            "1",
            "--name",
            "Malformed YAML",
            "--cron",
            "0 6 * * *",
            option_name,
            str(malformed_file),
            "--sensor",
            str(setup_dummy_data_fresh_db[0]),
        ],
    )

    assert result.exit_code == 2, result.output
    assert f"The {option_name} file is not valid YAML or JSON" in result.output
    assert "Traceback" not in result.output


@pytest.mark.parametrize("automation_type", ("forecasting", "scheduling"))
def test_add_automation_rejects_dry_run(
    app, fresh_db, setup_dummy_data_fresh_db, tmp_path, automation_type
):
    """An automation records what it computes, so asking it not to record is refused.

    The option reaches every automation type, whatever it computes,
    so it is answered before the parameters are read as a forecast or as a schedule trigger.
    """
    from flexmeasures.cli.data_add import add_automation

    parameters_file = tmp_path / "parameters.yml"
    parameters_file.write_text('duration: "PT12H"\n')
    result = app.test_cli_runner().invoke(
        add_automation,
        [
            "--asset", "1",
            "--name", "Dry run",
            "--cron", "0 * * * *",
            "--type", automation_type,
            "--parameters", str(parameters_file),
            "--dry-run",
        ],
    )  # fmt: skip
    assert result.exit_code != 0, result.output
    assert "dry-run option is not supported for automations" in result.output
    assert (
        fresh_db.session.execute(
            select(Automation).filter_by(name="Dry run")
        ).scalar_one_or_none()
        is None
    )


def test_add_schedule_automation_rejects_momentary_flex_fields(
    app, fresh_db, setup_dummy_data_fresh_db, tmp_path
):
    """A flex config field describing one moment cannot configure a recurring schedule automation.

    Such a value is stale on the next run, and it would misdescribe the automation on its data source,
    which records the configuration the scheduler computes under.
    """
    from flexmeasures.cli.data_add import add_automation

    runner = app.test_cli_runner()
    parameters_file = tmp_path / "parameters.yml"

    # a state of charge that held at one moment
    parameters_file.write_text(
        'duration: "PT12H"\n'
        "flex-model:\n"
        "  - sensor: 1\n"
        '    soc-at-start: "5 kWh"\n'
    )
    result = runner.invoke(
        add_automation,
        [
            "--asset", "1",
            "--name", "Momentary state of charge",
            "--cron", "0 * * * *",
            "--type", "scheduling",
            "--parameters", str(parameters_file),
        ],
    )  # fmt: skip
    assert result.exit_code == 2, result.output
    assert "flex-model[0].soc-at-start fixes a moment in time" in result.output
    assert "Traceback" not in result.output

    # a target tied to a datetime
    parameters_file.write_text(
        'duration: "PT12H"\n'
        "flex-model:\n"
        "  - sensor: 1\n"
        "    soc-targets:\n"
        '      - datetime: "2026-01-15T10:00+01:00"\n'
        '        value: "5 kWh"\n'
    )
    result = runner.invoke(
        add_automation,
        [
            "--asset", "1",
            "--name", "Momentary target",
            "--cron", "0 * * * *",
            "--type", "scheduling",
            "--parameters", str(parameters_file),
        ],
    )  # fmt: skip
    assert result.exit_code == 2, result.output
    assert "flex-model[0].soc-targets[0] fixes a moment in time" in result.output

    assert (
        fresh_db.session.execute(
            select(Automation).filter_by(name="Momentary state of charge")
        ).scalar_one_or_none()
        is None
    )


def test_add_schedule_automation(app, fresh_db, setup_dummy_data_fresh_db, tmp_path):
    """Create a schedules automation; parameters are validated as a schedule trigger message."""
    from flexmeasures.cli.data_add import add_automation

    runner = app.test_cli_runner()

    # invalid parameters (unknown field) are rejected
    parameters_file = tmp_path / "parameters.yml"
    parameters_file.write_text("not-a-trigger-field: 1\n")
    result = runner.invoke(
        add_automation,
        [
            "--asset", "1",
            "--name", "Bad schedules",
            "--cron", "0 * * * *",
            "--type", "scheduling",
            "--parameters", str(parameters_file),
        ],
    )  # fmt: skip
    assert result.exit_code != 0
    # The error names the part of the request at fault, which for a schedule automation is always the parameters.
    assert "Invalid schedule automation" in result.output
    assert "- parameters.not-a-trigger-field: Unknown field." in result.output

    # minimal valid parameters (flex config can live on the asset)
    parameters_file.write_text('duration: "PT12H"\n')
    result = runner.invoke(
        add_automation,
        [
            "--asset", "1",
            "--name", "Half-day schedules",
            "--cron", "0 * * * *",
            "--type", "scheduling",
            "--parameters", str(parameters_file),
        ],
    )  # fmt: skip
    assert "Successfully created" in result.output, result.output
    automation = fresh_db.session.execute(
        select(Automation).filter_by(name="Half-day schedules")
    ).scalar_one()
    assert automation.type == "scheduling"
    # The scheduler and the flex config it computes under are the automation's data generator.
    assert automation.generator is not None
    assert automation.generator.type == "scheduler"
    assert (
        automation.generator.attributes["data_generator"]["config"]["asset"]
        == automation.asset_id
    )
    assert automation.parameters == {"duration": "PT12H"}

    # a fixed start is refused, as every run would then schedule the same period.
    parameters_file.write_text(
        'start: "2026-01-01T00:00:00+01:00"\nduration: "PT12H"\n'
    )
    result = runner.invoke(
        add_automation,
        [
            "--asset", "1",
            "--name", "Fixed-start schedules",
            "--cron", "0 * * * *",
            "--type", "scheduling",
            "--parameters", str(parameters_file),
        ],
    )  # fmt: skip
    assert result.exit_code != 0
    assert (
        "'start' fixes a moment in time, so every run of this schedule automation would compute the same period"
        in result.output
    )
    assert (
        fresh_db.session.execute(
            select(Automation).filter_by(name="Fixed-start schedules")
        ).scalar_one_or_none()
        is None
    )

    # so is a fixed belief time, as every run would then ignore the data recorded since then.
    parameters_file.write_text(
        'prior: "2026-01-01T00:00:00+01:00"\nduration: "PT12H"\n'
    )
    result = runner.invoke(
        add_automation,
        [
            "--asset", "1",
            "--name", "Fixed-prior schedules",
            "--cron", "0 * * * *",
            "--type", "scheduling",
            "--parameters", str(parameters_file),
        ],
    )  # fmt: skip
    assert result.exit_code != 0
    assert (
        "'prior' fixes a moment in time, so every run of this schedule automation would ignore the data recorded since then"
        in result.output
    )
    assert (
        fresh_db.session.execute(
            select(Automation).filter_by(name="Fixed-prior schedules")
        ).scalar_one_or_none()
        is None
    )


@pytest.mark.parametrize(
    "parameters_yaml",
    (
        'resolution: "P1M"\n',
        'resolution: "PT0S"\n',
        'resolution: "-PT15M"\n',
        'duration: "PT0S"\n',
        'duration: "-PT1H"\n',
    ),
)
def test_add_schedule_automation_rejects_unsupported_durations(
    app, setup_dummy_data_fresh_db, tmp_path, parameters_yaml
):
    from flexmeasures.cli.data_add import add_automation

    parameters_file = tmp_path / "parameters.yml"
    parameters_file.write_text(parameters_yaml)
    result = app.test_cli_runner().invoke(
        add_automation,
        [
            "--asset",
            "1",
            "--name",
            "Invalid schedule durations",
            "--cron",
            "0 * * * *",
            "--type",
            "scheduling",
            "--parameters",
            str(parameters_file),
        ],
    )

    assert result.exit_code != 0
    assert "Invalid schedule automation" in result.output
    assert "- parameters" in result.output


def test_add_schedule_automation_rejects_forecast_config(
    app, setup_dummy_data_fresh_db
):
    from flexmeasures.cli.data_add import add_automation

    result = app.test_cli_runner().invoke(
        add_automation,
        [
            "--asset",
            "1",
            "--name",
            "Schedule with ignored forecast config",
            "--cron",
            "0 * * * *",
            "--type",
            "scheduling",
            "--regressors",
            str(setup_dummy_data_fresh_db[0]),
        ],
    )

    assert result.exit_code == 2
    assert "--regressors cannot be combined with --type scheduling" in result.output
    assert "Traceback" not in result.output


def test_add_schedule_automation_rejects_the_default_forecaster_when_given(
    app, fresh_db, setup_dummy_data_fresh_db
):
    """Naming the default forecaster is still naming a forecaster, so it is refused.

    The check asks whether the option was given, rather than comparing its value against the default,
    which would let the default pass silently and leave the user thinking it applied.
    """
    from flexmeasures.cli.data_add import add_automation

    result = app.test_cli_runner().invoke(
        add_automation,
        [
            "--asset",
            "1",
            "--name",
            "Schedule naming the default forecaster",
            "--cron",
            "0 * * * *",
            "--type",
            "scheduling",
            "--forecaster",
            "TrainPredictPipeline",
        ],
    )

    assert result.exit_code == 2
    assert "--data-generator cannot be combined with --type scheduling" in result.output
    assert (
        fresh_db.session.execute(
            select(Automation).filter_by(name="Schedule naming the default forecaster")
        ).scalar_one_or_none()
        is None
    )


def test_add_forecast_automation_still_requires_sensor(app, setup_dummy_data_fresh_db):
    from flexmeasures.cli.data_add import add_automation

    result = app.test_cli_runner().invoke(
        add_automation,
        ["--asset", "1", "--name", "No sensor", "--cron", "0 * * * *"],
    )

    assert result.exit_code != 0
    assert "Invalid forecast automation" in result.output
    assert "- parameters.sensor: Missing data for required field." in result.output


def test_add_forecast_automation_reports_a_config_error_against_the_config(
    app, fresh_db, setup_dummy_data_fresh_db, tmp_path
):
    """A fault in the forecaster's config is reported against the config, rather than against the parameters.

    Both are validated by schemas of the data generator's choosing, so naming the wrong one
    sends the user looking for a mistake in a part of the command that is fine.
    """
    from flexmeasures.cli.data_add import add_automation

    config_file = tmp_path / "config.yml"
    config_file.write_text("not-a-config-field: 1\n")
    result = app.test_cli_runner().invoke(
        add_automation,
        [
            "--asset", "1",
            "--name", "Bad forecaster config",
            "--cron", "0 6 * * *",
            "--sensor", str(setup_dummy_data_fresh_db[0]),
            "--config", str(config_file),
        ],
    )  # fmt: skip

    assert result.exit_code != 0
    assert "Invalid forecast automation" in result.output
    assert "- config.not-a-config-field: Unknown field." in result.output
    assert (
        fresh_db.session.execute(
            select(Automation).filter_by(name="Bad forecaster config")
        ).scalar_one_or_none()
        is None
    )


@pytest.mark.parametrize("is_dst", (True, False))
def test_prepare_schedule_start_floors_both_dst_folds(app, monkeypatch, is_dst):
    from flexmeasures.data.services import automations

    timezone = pytz.timezone("Europe/Amsterdam")
    now = timezone.localize(datetime(2026, 10, 25, 2, 7, 30), is_dst=is_dst)
    monkeypatch.setattr(automations, "server_now", lambda: now)
    parameters = {"duration": "PT1H", "resolution": "PT15M"}

    message = automations.prepare_schedule_trigger_message(parameters, asset_id=1)

    assert datetime.fromisoformat(message["start"]) == now.replace(
        minute=0, second=0, microsecond=0
    )
    assert parameters == {"duration": "PT1H", "resolution": "PT15M"}


def test_run_schedule_automation_dispatch(
    app, fresh_db, setup_dummy_data_fresh_db, monkeypatch
):
    """Running a schedules automation queues a scheduling job with trigger meta data.

    We monkeypatch the job creator to avoid needing a fully schedulable asset here.
    """
    from flexmeasures.data.models.generic_assets import GenericAsset
    from flexmeasures.data.services import scheduling
    from flexmeasures.data.services.automations import (
        resolve_schedule_generator,
        run_automation,
    )
    from flexmeasures.utils.time_utils import server_now

    asset = fresh_db.session.get(GenericAsset, 1)
    parameters = {"duration": "PT12H", "resolution": "PT15M"}
    automation = Automation(
        asset_id=asset.id,
        type="scheduling",
        name="Test schedules",
        cronstr="0 * * * *",
        parameters=parameters,
        generator_id=resolve_schedule_generator(asset.id, parameters).id,
    )
    fresh_db.session.add(automation)
    fresh_db.session.flush()

    calls = {}

    def fake_create_simultaneous_scheduling_job(asset, **kwargs):
        calls["asset"] = asset
        calls["kwargs"] = kwargs

        class FakeJob:
            id = "fake-job-id"

        return FakeJob()

    monkeypatch.setattr(
        scheduling,
        "create_simultaneous_scheduling_job",
        fake_create_simultaneous_scheduling_job,
    )

    returns = run_automation(automation)
    assert returns == {"job_id": "fake-job-id", "n_jobs": 1}
    assert calls["asset"].id == asset.id
    assert calls["kwargs"]["trigger"] == {
        "origin": "automation",
        "automation_id": automation.id,
    }
    # start defaulted to (roughly) now, floored to the 15-minute resolution
    start = calls["kwargs"]["start"]
    assert start.minute % 15 == 0
    assert abs((server_now() - start).total_seconds()) < 16 * 60
    assert calls["kwargs"]["end"] - start == timedelta(hours=12)


def test_prepare_report_parameters(app):
    """Report start/end resolve per run: from Pandas offsets, or defaulting to the last cron period."""
    import pandas as pd

    from flexmeasures.data.services.automations import prepare_report_parameters

    now = pd.Timestamp("2026-07-11T14:00:00+02:00")

    # default: the last cron period (hourly cron -> the previous hour)
    message = prepare_report_parameters({}, "0 * * * *", "Europe/Amsterdam", now=now)
    assert pd.Timestamp(message["start"]) == now - pd.Timedelta(hours=1)
    assert pd.Timestamp(message["end"]) == now

    # The fallback cron period is interpreted in the automation timezone,
    # and ends at the claimed run rather than at a delayed runner's wall time.
    scheduled_at = datetime(2026, 1, 1, 16, 0, tzinfo=timezone.utc)
    message = prepare_report_parameters(
        {},
        "0 1 * * *",
        "Asia/Seoul",
        now=datetime(2026, 1, 2, 0, 30, tzinfo=timezone.utc),
        scheduled_at=scheduled_at,
    )
    assert pd.Timestamp(message["start"]) == pd.Timestamp("2025-12-31T16:00:00+00:00")
    assert pd.Timestamp(message["end"]) == pd.Timestamp(scheduled_at)

    # A cron run in Amsterdam's spring gap is canonicalized to 03:00,
    # while its report starts at the prior day's real 02:30 run.
    spring_run = datetime(2026, 3, 29, 1, 0, tzinfo=timezone.utc)
    message = prepare_report_parameters(
        {},
        "30 2 * * *",
        "Europe/Amsterdam",
        scheduled_at=spring_run,
    )
    assert pd.Timestamp(message["start"]) == pd.Timestamp("2026-03-28T01:30:00+00:00")
    assert pd.Timestamp(message["end"]) == pd.Timestamp(spring_run)

    # with a known actual last run, the window starts there instead
    app.redis_connection.set("automation-last-run:1234", "2026-07-11T09:30:00+02:00")
    try:
        message = prepare_report_parameters(
            {}, "0 * * * *", "Europe/Amsterdam", now=now, automation_id=1234
        )
        assert pd.Timestamp(message["start"]) == pd.Timestamp(
            "2026-07-11T09:30:00+02:00"
        )
        assert pd.Timestamp(message["end"]) == now
        # an unknown automation id still falls back to the last cron period
        message = prepare_report_parameters(
            {}, "0 * * * *", "Europe/Amsterdam", now=now, automation_id=5678
        )
        assert pd.Timestamp(message["start"]) == now - pd.Timedelta(hours=1)
    finally:
        app.redis_connection.delete("automation-last-run:1234")

    # Offsets are applied to the run time on the automation's own clock, so "DB" is midnight in its timezone.
    # 14:00 in Amsterdam is 21:00 in Seoul, where the previous day ran from midnight to midnight Seoul time,
    # which in Amsterdam is 17:00 to 17:00, rather than Amsterdam's own midnight.
    message = prepare_report_parameters(
        {"start-offset": "-1D,DB", "end-offset": "DB"},
        "0 1 * * *",
        "Asia/Seoul",
        now=now,
    )
    assert pd.Timestamp(message["start"]) == pd.Timestamp("2026-07-10T00:00:00+09:00")
    assert pd.Timestamp(message["end"]) == pd.Timestamp("2026-07-11T00:00:00+09:00")
    assert "start-offset" not in message and "end-offset" not in message


def test_report_coverage_cannot_move_backwards(app, clean_redis):
    """An older report finishing later may not reopen already covered periods."""
    from flexmeasures.data.services.automations import (
        get_automation_last_run,
        record_automation_run,
    )

    later_end = datetime(2026, 1, 3, tzinfo=timezone.utc)
    older_end = datetime(2026, 1, 2, tzinfo=timezone.utc)

    assert record_automation_run(42, later_end) is True
    assert record_automation_run(42, older_end) is False
    assert get_automation_last_run(42) == later_end


def _report_automation_cli_input(
    tmp_path,
    sensor1_id,
    sensor2_id,
    report_sensor_id,
    parameters_extra=None,
    asset_id=1,
):
    """CLI input for a report automation using a simple PandasReporter aggregation."""
    reporter_config = dict(
        required_input=[{"name": "sensor_1"}, {"name": "sensor_2"}],
        required_output=[{"name": "df_agg"}],
        transformations=[
            dict(
                df_input="sensor_1",
                method="add",
                args=["@sensor_2"],
                df_output="df_agg",
            ),
            dict(method="resample_events", args=["2h"]),
        ],
    )
    parameters = dict(
        input=[
            dict(name="sensor_1", sensor=sensor1_id),
            dict(name="sensor_2", sensor=sensor2_id),
        ],
        output=[dict(name="df_agg", sensor=report_sensor_id)],
        **(parameters_extra or {}),
    )
    config_file = tmp_path / "reporter_config.yml"
    config_file.write_text(yaml.dump(reporter_config))
    parameters_file = tmp_path / "parameters.yml"
    parameters_file.write_text(yaml.dump(parameters))
    return [
        "--asset", str(asset_id),
        "--name", "Aggregation report",
        "--cron", "0 1 * * *",
        "--type", "reporting",
        "--reporter", "PandasReporter",
        "--config", str(config_file),
        "--parameters", str(parameters_file),
    ]  # fmt: skip


def test_add_report_automation(app, fresh_db, setup_dummy_data_fresh_db, tmp_path):
    """Create a reports automation; the reporter config lands on a data source."""
    from flexmeasures.cli.data_add import add_automation

    sensor1_id, sensor2_id, report_sensor_id, _ = setup_dummy_data_fresh_db
    from flexmeasures.data.models.time_series import Sensor

    report_sensor = fresh_db.session.get(Sensor, report_sensor_id)
    runner = app.test_cli_runner()
    result = runner.invoke(
        add_automation,
        _report_automation_cli_input(
            tmp_path,
            sensor1_id,
            sensor2_id,
            report_sensor_id,
            parameters_extra={"start-offset": "-1D,DB", "end-offset": "DB"},
            asset_id=report_sensor.generic_asset_id,
        ),
    )
    assert "Successfully created" in result.output, result.output
    automation = fresh_db.session.execute(select(Automation)).scalar_one()
    assert automation.type == "reporting"
    assert automation.generator is not None
    assert automation.generator.model == "PandasReporter"
    assert automation.parameters["start-offset"] == "-1D,DB"

    # a reports automation without a reporter is rejected
    result = runner.invoke(
        add_automation,
        [
            "--asset", "1",
            "--name", "No reporter",
            "--cron", "0 1 * * *",
            "--type", "reporting",
        ],
    )  # fmt: skip
    assert result.exit_code != 0
    assert "reporter is required" in result.output

    # invalid time offsets are rejected (they would otherwise be silently skipped at run time)
    result = runner.invoke(
        add_automation,
        _report_automation_cli_input(
            tmp_path,
            sensor1_id,
            sensor2_id,
            report_sensor_id,
            parameters_extra={
                "start-offset": "P1D,DB"
            },  # ISO duration, not a Pandas offset
        ),
    )
    assert result.exit_code != 0
    assert "Invalid start-offset" in result.output


def test_edit_report_automation_config_and_parameters(
    app, fresh_db, setup_dummy_data_fresh_db, tmp_path
):
    """A report automation's config and parameters can be edited from the CLI.

    A new config keeps the reporter, moves the automation onto the data source storing that config,
    and leaves the old data source as it was; the CLI makes no user the one runs execute as.
    """
    from flexmeasures.cli.data_add import add_automation
    from flexmeasures.cli.data_edit import edit_automation
    from flexmeasures.data.models.time_series import Sensor

    sensor1_id, sensor2_id, report_sensor_id, _ = setup_dummy_data_fresh_db
    report_sensor = fresh_db.session.get(Sensor, report_sensor_id)
    runner = app.test_cli_runner()
    result = runner.invoke(
        add_automation,
        _report_automation_cli_input(
            tmp_path,
            sensor1_id,
            sensor2_id,
            report_sensor_id,
            asset_id=report_sensor.generic_asset_id,
        ),
    )
    assert "Successfully created" in result.output, result.output
    automation = fresh_db.session.execute(select(Automation)).scalar_one()
    old_source = automation.generator
    old_config = old_source.attributes["data_generator"]["config"]
    revision = automation.revision

    new_config = deepcopy(old_config)
    new_config["transformations"][1]["args"] = ["4h"]
    config_file = tmp_path / "new_reporter_config.yml"
    config_file.write_text(yaml.dump(new_config))
    parameters = dict(automation.parameters)
    parameters["start-offset"] = "-2D,DB"
    parameters["end-offset"] = "DB"
    parameters_file = tmp_path / "new_parameters.yml"
    parameters_file.write_text(yaml.dump(parameters))

    result = runner.invoke(
        edit_automation,
        [
            "--id", str(automation.id),
            "--config", str(config_file),
            "--parameters", str(parameters_file),
        ],
    )  # fmt: skip
    assert "Successfully updated" in result.output, result.output
    assert automation.generator_id != old_source.id
    assert automation.generator.model == "PandasReporter"
    assert automation.generator.attributes["data_generator"]["config"] == new_config
    assert old_source.attributes["data_generator"]["config"] == old_config
    assert automation.parameters["start-offset"] == "-2D,DB"
    assert automation.revision == revision + 1
    assert automation.execution_user_id is None

    # A config naming the source that stores it, too, is refused.
    result = runner.invoke(
        edit_automation,
        [
            "--id", str(automation.id),
            "--config", str(config_file),
            "--source", str(old_source.id),
        ],
    )  # fmt: skip
    assert result.exit_code != 0
    assert "cannot be combined with" in result.output


@pytest.mark.parametrize(
    "fixed_timing, consequence",
    [
        (
            {"start": "2023-04-10T00:00:00+00:00"},
            "every run of this report automation would compute the same period",
        ),
        (
            {"end": "2023-04-10T10:00:00+00:00"},
            "every run of this report automation would compute the same period",
        ),
        (
            {"start-offset": "-1D,DB", "end": "2023-04-10T10:00:00+00:00"},
            "every run of this report automation would compute the same period",
        ),
        (
            {"start-offset": "-1D,DB", "prior": "2023-04-10T10:00:00+00:00"},
            "every run of this report automation would ignore the data recorded since then",
        ),
        # "belief_time" is what report parameters called "prior" up to v1.0.
        (
            {"start-offset": "-1D,DB", "belief_time": "2023-04-10T10:00:00+00:00"},
            "every run of this report automation would ignore the data recorded since then",
        ),
    ],
)
def test_report_automation_refuses_a_fixed_period(
    app, fresh_db, setup_dummy_data_fresh_db, tmp_path, fixed_timing, consequence
):
    """A report automation may not fix its window or its belief time, as every run would share that moment."""
    from flexmeasures.cli.data_add import add_automation

    sensor1_id, sensor2_id, report_sensor_id, _ = setup_dummy_data_fresh_db
    result = app.test_cli_runner().invoke(
        add_automation,
        _report_automation_cli_input(
            tmp_path,
            sensor1_id,
            sensor2_id,
            report_sensor_id,
            parameters_extra=fixed_timing,
        ),
    )
    assert result.exit_code != 0
    assert consequence in result.output
    assert fresh_db.session.scalars(select(Automation)).first() is None


@pytest.mark.parametrize(
    "fixed_moment, consequence",
    [
        ({"start": "2026-01-01T00:00:00+01:00"}, "would compute the same period"),
        ({"end": "2026-01-02T00:00:00+01:00"}, "would compute the same period"),
        (
            {"prior": "2026-01-01T00:00:00+01:00"},
            "would ignore the data recorded since then",
        ),
    ],
)
def test_forecast_automation_refuses_a_fixed_moment(
    app, fresh_db, setup_dummy_data_fresh_db, fixed_moment, consequence
):
    """A forecast automation may not fix its start, end or prior, as every run would share that moment."""
    from flexmeasures.cli.data_add import add_automation

    field = next(iter(fixed_moment))
    result = app.test_cli_runner().invoke(
        add_automation,
        to_flags(
            {
                "asset": 1,
                "name": "Fixed forecasts",
                "cron": "0 6 * * *",
                "sensor": setup_dummy_data_fresh_db[0],
                **fixed_moment,
            }
        ),
    )
    assert result.exit_code != 0
    assert (
        f"'{field}' fixes a moment in time, so every run of this forecast automation {consequence}"
        in result.output
    )
    assert fresh_db.session.scalars(select(Automation)).first() is None


def test_run_day_ahead_forecast_automation(
    app, fresh_db, setup_dummy_data_fresh_db, tmp_path, freeze_server_now, mocker
):
    """A forecast automation's offsets set the window the forecaster computes, believed at the time it runs.

    The run is delayed past midnight, so offsets applied to the time it runs, rather than to the time it was due, would forecast a day too late.
    """
    from flexmeasures.cli.data_add import add_automation
    from flexmeasures.data.models.forecasting.pipelines import TrainPredictPipeline
    from flexmeasures.data.services.automations import run_automation

    freeze_server_now(datetime(2026, 3, 27, 23, 30, tzinfo=timezone.utc))
    parameters_file = tmp_path / "parameters.yml"
    parameters_file.write_text('start-offset: "1D,DB"\nduration: "P1D"\n')
    result = app.test_cli_runner().invoke(
        add_automation,
        to_flags(
            {
                "asset": 1,
                "name": "Day-ahead forecasts",
                "cron": "0 12 * * *",
                "timezone": "Europe/Amsterdam",
                "sensor": setup_dummy_data_fresh_db[0],
                "parameters": str(parameters_file),
            }
        ),
    )
    assert "Successfully created" in result.output, result.output
    automation = fresh_db.session.scalars(select(Automation)).one()
    # the automation stores its offsets, and resolves them on each run.
    assert automation.parameters["start-offset"] == "1D,DB"

    compute = mocker.patch.object(
        TrainPredictPipeline, "compute", return_value={"job_id": "x", "n_jobs": 1}
    )
    run_automation(
        automation, scheduled_at=datetime(2026, 3, 27, 11, 0, tzinfo=timezone.utc)
    )
    parameters = compute.call_args.kwargs["parameters"]
    assert parameters["start"] == "2026-03-28T00:00:00+01:00"
    assert parameters["duration"] == "P1D"
    assert "start-offset" not in parameters
    assert parameters["prior"] == "2026-03-27T23:30:00+00:00"


def test_a_report_automation_names_a_source_that_stores_no_reporter(
    app, fresh_db, setup_dummy_data_fresh_db, tmp_path
):
    """Reusing a forecaster's data source for a report automation names that source, rather than a reporter called 'None'."""
    from flexmeasures.cli.data_add import add_automation

    runner = app.test_cli_runner()
    result = runner.invoke(
        add_automation,
        to_flags(
            {
                "asset": 1,
                "name": "Forecasts",
                "cron": "0 6 * * *",
                "sensor": setup_dummy_data_fresh_db[0],
            }
        ),
    )
    assert "Successfully created" in result.output, result.output
    forecaster_source_id = (
        fresh_db.session.scalars(select(Automation)).one().generator_id
    )

    sensor1_id, sensor2_id, report_sensor_id, _ = setup_dummy_data_fresh_db
    cli_input = _report_automation_cli_input(
        tmp_path, sensor1_id, sensor2_id, report_sensor_id
    )
    # reuse the forecaster's data source instead of naming a reporter and its config
    for option in ("--reporter", "--config"):
        i = cli_input.index(option)
        del cli_input[i : i + 2]
    cli_input += ["--source", str(forecaster_source_id)]
    result = runner.invoke(add_automation, cli_input)
    assert result.exit_code != 0
    assert (
        f"Source {forecaster_source_id} is not a reporter, but a forecaster (TrainPredictPipeline)."
        ' To use this source, set the automation type to "forecasting".'
        in result.output
    )
    assert "'None'" not in result.output


@pytest.mark.parametrize(
    "timing_options, expected_parameters",
    [
        (
            ["--start-offset", "1D,DB", "--duration", "P1D"],
            {"start-offset": "1D,DB", "duration": "P1D"},
        ),
        (
            ["--start-offset", "1D,DB", "--end-offset", "2D,DB"],
            {"start-offset": "1D,DB", "end-offset": "2D,DB"},
        ),
    ],
)
def test_add_automation_takes_its_window_as_options(
    app, fresh_db, setup_dummy_data_fresh_db, timing_options, expected_parameters
):
    """A schedule automation's window can be given on the command line, without a parameters file."""
    from flexmeasures.cli.data_add import add_automation

    result = app.test_cli_runner().invoke(
        add_automation,
        [
            "--asset", "1",
            "--name", "Day-ahead schedules",
            "--cron", "0 12 * * *",
            "--timezone", "Europe/Amsterdam",
            "--type", "scheduling",
            *timing_options,
        ],
    )  # fmt: skip
    assert "Successfully created" in result.output, result.output
    automation = fresh_db.session.scalars(select(Automation)).one()
    assert automation.parameters == expected_parameters


def test_add_automation_refuses_a_window_option_it_cannot_resolve(
    app, fresh_db, setup_dummy_data_fresh_db
):
    """The window options are validated like the same fields in a parameters file."""
    from flexmeasures.cli.data_add import add_automation

    result = app.test_cli_runner().invoke(
        add_automation,
        [
            "--asset", "1",
            "--name", "Day-ahead schedules",
            "--cron", "0 12 * * *",
            "--type", "scheduling",
            "--start-offset", "P1D",
        ],
    )  # fmt: skip
    assert result.exit_code != 0
    assert "Invalid start-offset" in result.output
    assert fresh_db.session.scalars(select(Automation)).first() is None


def test_forecast_automation_may_fix_the_start_of_its_training_data(
    app, fresh_db, setup_dummy_data_fresh_db
):
    """A fixed training start is not refused: it belongs to the forecaster's config, and suits a recurring forecast."""
    from flexmeasures.cli.data_add import add_automation

    result = app.test_cli_runner().invoke(
        add_automation,
        to_flags(
            {
                "asset": 1,
                "name": "Forecasts trained since April",
                "cron": "0 6 * * *",
                "sensor": setup_dummy_data_fresh_db[0],
                "train-start": "2023-04-01T00:00:00+02:00",
            }
        ),
    )
    assert "Successfully created" in result.output, result.output
    automation = fresh_db.session.scalars(select(Automation)).one()
    assert automation.generator.attributes["data_generator"]["config"]["train-start"]


def test_run_report_automation(
    app, fresh_db, setup_dummy_data_fresh_db, clean_redis, tmp_path, freeze_server_now
):
    """A due reports automation queues a reporting job; a worker computes and saves the report."""
    from flexmeasures.cli.data_add import add_automation
    from flexmeasures.cli.jobs import run_automations
    from flexmeasures.data.models.time_series import Sensor
    from flexmeasures.utils.job_utils import work_on_rq

    sensor1_id, sensor2_id, report_sensor_id, _ = setup_dummy_data_fresh_db
    report_sensor = fresh_db.session.get(Sensor, report_sensor_id)
    runner = app.test_cli_runner()
    cli_input = _report_automation_cli_input(
        tmp_path,
        sensor1_id,
        sensor2_id,
        report_sensor_id,
        # report on today so far, which, with the clock frozen below, is the dummy data's day
        parameters_extra={"start-offset": "DB"},
        asset_id=report_sensor.generic_asset_id,
    )
    cli_input[cli_input.index("0 1 * * *")] = "* * * * *"  # due every minute
    cli_input += ["--timezone", "UTC"]
    # the dummy data lives in April 2023
    freeze_server_now(datetime(2023, 4, 10, 10, 0, 30, tzinfo=timezone.utc))
    result = runner.invoke(add_automation, cli_input)
    assert "Successfully created" in result.output, result.output
    automation = fresh_db.session.execute(select(Automation)).scalar_one()

    result = runner.invoke(run_automations)
    assert result.exit_code == 0, result.output
    assert "queued 1 reporting job(s)" in result.output, result.output

    # the queued job recorded how it was created, including the durable run it belongs to
    from flexmeasures.data.models.automations import AutomationRun

    run = fresh_db.session.execute(select(AutomationRun)).scalar_one()
    jobs = app.queues["reporting"].jobs
    assert len(jobs) == 1
    assert jobs[0].meta["trigger"] == {
        "origin": "automation",
        "automation_id": automation.id,
        "automation_run_id": run.id,
    }

    # the covered-until anchor is only recorded once the job succeeds
    assert not app.redis_connection.get(f"automation-last-run:{automation.id}")

    # process the job and check the report got saved
    work_on_rq(app.queues["reporting"])
    report_sensor = fresh_db.session.get(Sensor, report_sensor_id)
    stored_report = report_sensor.search_beliefs(
        event_starts_after="2023-04-10T00:00:00+00:00",
        event_ends_before="2023-04-10T10:00:00+00:00",
    )
    assert (stored_report.values.T == [1, 2 + 3, 4 + 5, 6 + 7, 8 + 9]).all()

    # the run followed its job to the end
    fresh_db.session.expire_all()
    run = fresh_db.session.get(AutomationRun, run.id)
    assert [(intent.logical_job_key, intent.status) for intent in run.job_intents] == [
        ("report", "succeeded")
    ]
    assert run.execution_state == "succeeded"

    # the successful job recorded the end of the report window as covered
    import pandas as pd

    covered_until = app.redis_connection.get(f"automation-last-run:{automation.id}")
    assert covered_until is not None
    assert pd.Timestamp(covered_until.decode()) == pd.Timestamp(
        "2023-04-10T10:00:00+00:00"
    )


def test_a_failed_report_job_is_retried(
    app,
    fresh_db,
    setup_dummy_data_fresh_db,
    clean_redis,
    tmp_path,
    freeze_server_now,
    monkeypatch,
):
    """A report that failed on a passing error is computed again by the same job, over the same window, and saved once."""
    from flexmeasures.cli.data_add import add_automation
    from flexmeasures.cli.jobs import run_automations
    from flexmeasures.data.models.automations import AutomationRun
    from flexmeasures.data.models.reporting.pandas_reporter import PandasReporter
    from flexmeasures.data.models.time_series import Sensor
    from flexmeasures.utils.job_utils import work_on_rq

    sensor1_id, sensor2_id, report_sensor_id, _ = setup_dummy_data_fresh_db
    report_sensor = fresh_db.session.get(Sensor, report_sensor_id)
    runner = app.test_cli_runner()
    cli_input = _report_automation_cli_input(
        tmp_path,
        sensor1_id,
        sensor2_id,
        report_sensor_id,
        parameters_extra={"start-offset": "DB"},
        asset_id=report_sensor.generic_asset_id,
    )
    cli_input[cli_input.index("0 1 * * *")] = "0 10 * * *"
    cli_input += ["--timezone", "UTC", "--max-job-retries", "1"]
    cli_input += ["--job-retry-delay", "PT10M"]
    due_at = datetime(2023, 4, 10, 10, 0, tzinfo=timezone.utc)
    freeze_server_now(due_at)
    result = runner.invoke(add_automation, cli_input)
    assert "Successfully created" in result.output, result.output

    compute = PandasReporter._compute_report
    calls = []

    def fail_once(self, **kwargs):
        calls.append((kwargs["start"], kwargs["end"]))
        if len(calls) == 1:
            raise ConnectionError("database connection dropped")
        return compute(self, **kwargs)

    monkeypatch.setattr(PandasReporter, "_compute_report", fail_once)
    runner.invoke(run_automations)
    queue = app.queues["reporting"]
    job_ids = queue.job_ids
    work_on_rq(queue)
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    assert run.execution_state == "running"

    freeze_server_now(due_at + timedelta(minutes=10))
    result = runner.invoke(run_automations)
    assert result.exit_code == 0, result.output
    assert queue.job_ids == job_ids
    work_on_rq(queue)

    fresh_db.session.expire_all()
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    assert run.execution_state == "succeeded"
    assert run.job_intents[0].retry_count == 1
    assert len(calls) == 2 and calls[0] == calls[1]
    report_sensor = fresh_db.session.get(Sensor, report_sensor_id)
    stored_report = report_sensor.search_beliefs(
        event_starts_after="2023-04-10T00:00:00+00:00",
        event_ends_before="2023-04-10T10:00:00+00:00",
        most_recent_beliefs_only=False,
    )
    assert (stored_report.values.T == [1, 2 + 3, 4 + 5, 6 + 7, 8 + 9]).all()


def test_a_report_run_that_failed_to_be_queued_keeps_its_window(
    app,
    fresh_db,
    setup_dummy_data_fresh_db,
    clean_redis,
    tmp_path,
    freeze_server_now,
    monkeypatch,
):
    """A second attempt queues the report the first one planned, also when another report covered part of its window since."""
    from flexmeasures.cli.data_add import add_automation
    from flexmeasures.cli.jobs import run_automations
    from flexmeasures.data.models.automations import AutomationRun
    from flexmeasures.data.models.time_series import Sensor
    from flexmeasures.data.services.automations import record_automation_run

    sensor1_id, sensor2_id, report_sensor_id, _ = setup_dummy_data_fresh_db
    report_sensor = fresh_db.session.get(Sensor, report_sensor_id)
    runner = app.test_cli_runner()
    cli_input = _report_automation_cli_input(
        tmp_path,
        sensor1_id,
        sensor2_id,
        report_sensor_id,
        asset_id=report_sensor.generic_asset_id,
    )
    cli_input[cli_input.index("0 1 * * *")] = "0 10 * * *"
    cli_input += ["--timezone", "UTC"]
    due_at = datetime(2023, 4, 10, 10, 0, tzinfo=timezone.utc)
    freeze_server_now(due_at)
    result = runner.invoke(add_automation, cli_input)
    assert "Successfully created" in result.output, result.output
    automation = fresh_db.session.scalars(select(Automation)).one()
    record_automation_run(automation.id, due_at - timedelta(hours=10))

    def drop_connection(job):
        raise ConnectionError("The connection dropped.")

    queue = app.queues["reporting"]
    with monkeypatch.context() as patch:
        patch.setattr(queue, "enqueue_job", drop_connection)
        runner.invoke(run_automations)
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    assert (run.attempt_count, run.dispatch_state) == (1, "failed")
    assert queue.job_ids == []

    record_automation_run(automation.id, due_at - timedelta(hours=5))
    freeze_server_now(due_at + timedelta(minutes=1))
    result = runner.invoke(run_automations)
    assert result.exit_code == 0, result.output

    [job] = queue.jobs
    assert job.id == f"automation-run-{run.id}-report"
    window = [
        datetime.fromisoformat(job.kwargs["parameters"][field])
        for field in ("start", "end")
    ]
    assert window == [due_at - timedelta(hours=10), due_at]


def test_a_report_job_queued_by_a_failed_attempt_is_indexed_by_the_next(
    app,
    fresh_db,
    setup_dummy_data_fresh_db,
    clean_redis,
    tmp_path,
    freeze_server_now,
    monkeypatch,
):
    """An attempt that queued the report job but failed to index it leaves the indexing to the next attempt, which finds the job queued.

    Otherwise, the job would run without ever showing in the job listings of the sensor it records on.
    """
    from flexmeasures.cli.data_add import add_automation
    from flexmeasures.cli.jobs import run_automations
    from flexmeasures.data.models.automations import AutomationRun
    from flexmeasures.data.models.time_series import Sensor

    sensor1_id, sensor2_id, report_sensor_id, _ = setup_dummy_data_fresh_db
    report_sensor = fresh_db.session.get(Sensor, report_sensor_id)
    runner = app.test_cli_runner()
    cli_input = _report_automation_cli_input(
        tmp_path,
        sensor1_id,
        sensor2_id,
        report_sensor_id,
        asset_id=report_sensor.generic_asset_id,
    )
    cli_input[cli_input.index("0 1 * * *")] = "0 10 * * *"
    cli_input += ["--timezone", "UTC"]
    due_at = datetime(2023, 4, 10, 10, 0, tzinfo=timezone.utc)
    freeze_server_now(due_at)
    result = runner.invoke(add_automation, cli_input)
    assert "Successfully created" in result.output, result.output

    def drop_connection(*args, **kwargs):
        raise ConnectionError("The connection dropped.")

    queue = app.queues["reporting"]
    with monkeypatch.context() as patch:
        patch.setattr(app.job_map, "add", drop_connection)
        runner.invoke(run_automations)
    run = fresh_db.session.scalars(select(AutomationRun)).one()
    job_id = f"automation-run-{run.id}-report"
    assert run.dispatch_completed_at is None
    assert queue.job_ids == [job_id]
    assert app.job_map.get(report_sensor_id, "reporting", "sensor") == []

    freeze_server_now(due_at + timedelta(minutes=1))
    result = runner.invoke(run_automations)
    assert result.exit_code == 0, result.output

    fresh_db.session.expire_all()
    run = fresh_db.session.get(AutomationRun, run.id)
    assert (run.attempt_count, run.dispatch_state) == (2, "queued")
    assert queue.job_ids == [job_id]
    assert [
        job.id for job in app.job_map.get(report_sensor_id, "reporting", "sensor")
    ] == [job_id]


@pytest.mark.parametrize("edited", ["after queueing", "before dispatching"])
def test_report_run_planned_before_an_edit_reports_what_it_was_planned_with(
    app,
    fresh_db,
    setup_dummy_data_fresh_db,
    clean_redis,
    tmp_path,
    freeze_server_now,
    edited,
):
    """A report run, and its job, report with the data source and the parameters the run was planned with, also when the automation was edited since.

    The edit points the report at another output sensor,
    so a job held to the edited definition would be refused for recording on the one it was planned with.
    """
    from flexmeasures.cli.data_add import add_automation
    from flexmeasures.data.models.automations import AutomationRun
    from flexmeasures.data.models.time_series import Sensor
    from flexmeasures.data.services.automations import (
        run_automation,
        update_automation,
    )
    from flexmeasures.utils.job_utils import work_on_rq

    sensor1_id, sensor2_id, report_sensor_id, other_report_sensor_id = (
        setup_dummy_data_fresh_db
    )
    report_sensor = fresh_db.session.get(Sensor, report_sensor_id)
    cli_input = _report_automation_cli_input(
        tmp_path,
        sensor1_id,
        sensor2_id,
        report_sensor_id,
        parameters_extra={"start-offset": "DB"},
        asset_id=report_sensor.generic_asset_id,
    )
    cli_input += ["--timezone", "UTC"]
    freeze_server_now(datetime(2023, 4, 10, 10, 0, 30, tzinfo=timezone.utc))
    result = app.test_cli_runner().invoke(add_automation, cli_input)
    assert "Successfully created" in result.output, result.output
    automation = fresh_db.session.execute(select(Automation)).scalar_one()
    planned_source_id = automation.generator_id
    run = AutomationRun(
        automation=automation,
        scheduled_at=datetime(2023, 4, 10, 10, 0, tzinfo=timezone.utc),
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
    run_id = run.id

    def edit():
        parameters = deepcopy(dict(automation.parameters))
        parameters["output"][0]["sensor"] = other_report_sensor_id
        config = deepcopy(automation.generator.attributes["data_generator"]["config"])
        config["transformations"][1]["args"] = ["4h"]
        update_automation(automation, parameters=parameters, config=config)
        fresh_db.session.commit()
        assert automation.generator_id != planned_source_id

    if edited == "before dispatching":
        edit()
    run_automation(automation, automation_run=run)
    if edited == "after queueing":
        edit()
    work_on_rq(app.queues["reporting"])

    report_sensor = fresh_db.session.get(Sensor, report_sensor_id)
    stored_report = report_sensor.search_beliefs(
        event_starts_after="2023-04-10T00:00:00+00:00",
        event_ends_before="2023-04-10T10:00:00+00:00",
    )
    assert (stored_report.values.T == [1, 2 + 3, 4 + 5, 6 + 7, 8 + 9]).all()
    assert set(stored_report.sources.map(lambda source: source.id)) == {
        planned_source_id
    }
    other_report_sensor = fresh_db.session.get(Sensor, other_report_sensor_id)
    assert other_report_sensor.search_beliefs().empty
    fresh_db.session.expire_all()
    assert fresh_db.session.get(AutomationRun, run_id).execution_state == "succeeded"


def test_report_automation_with_nothing_new_to_report_queues_no_job(
    app, fresh_db, setup_dummy_data_fresh_db, clean_redis, tmp_path, freeze_server_now
):
    """A report whose window its last successful report already covers queues no job, as not every reporter can report on an empty window.

    An hourly automation reporting up to midnight has nothing new to report on after its first run of the day.
    """
    from flexmeasures.cli.data_add import add_automation
    from flexmeasures.cli.jobs import run_automations, run_one_automation
    from flexmeasures.data.models.time_series import Sensor

    sensor1_id, sensor2_id, report_sensor_id, _ = setup_dummy_data_fresh_db
    report_sensor = fresh_db.session.get(Sensor, report_sensor_id)
    runner = app.test_cli_runner()
    cli_input = _report_automation_cli_input(
        tmp_path,
        sensor1_id,
        sensor2_id,
        report_sensor_id,
        parameters_extra={"end-offset": "DB"},
        asset_id=report_sensor.generic_asset_id,
    )
    cli_input[cli_input.index("0 1 * * *")] = "0 * * * *"
    cli_input += ["--timezone", "UTC"]
    freeze_server_now(datetime(2023, 4, 10, 10, 0, 30, tzinfo=timezone.utc))
    result = runner.invoke(add_automation, cli_input)
    assert "Successfully created" in result.output, result.output
    automation = fresh_db.session.execute(select(Automation)).scalar_one()
    app.redis_connection.set(
        f"automation-last-run:{automation.id}", "2023-04-10T00:00:00+00:00"
    )

    result = runner.invoke(run_automations)
    assert result.exit_code == 0, result.output
    assert "queued 0 reporting job(s)" in result.output, result.output
    assert len(app.queues["reporting"].jobs) == 0
    # A run with nothing to do is done.
    from flexmeasures.data.models.automations import AutomationRun

    run = fresh_db.session.execute(select(AutomationRun)).scalar_one()
    assert run.job_intents == []
    assert run.execution_state == "succeeded"

    # Run on demand, it says why it queued nothing.
    result = runner.invoke(run_one_automation, ["--automation", str(automation.id)])
    assert result.exit_code != 0
    assert "nothing new to report on" in result.output, result.output
    assert len(app.queues["reporting"].jobs) == 0


def test_report_automation_refuses_a_sensor_nobody_checked(
    app,
    fresh_db,
    setup_dummy_data_fresh_db,
    clean_redis,
    tmp_path,
    freeze_server_now,
    mocker,
):
    """A reporter returning results for a sensor its automation did not declare is refused, before anything is recorded.

    The automation's output sensors were checked against its creator's permissions when it was created,
    but the reporter decides at run time which sensors it returns results for.
    Here it returns results for one of its input sensors, which was only ever checked for read access.
    """
    import pandas as pd

    from flexmeasures.cli.data_add import add_automation
    from flexmeasures.cli.jobs import run_automations
    from flexmeasures.data.models.reporting.pandas_reporter import PandasReporter
    from flexmeasures.data.models.time_series import Sensor
    from flexmeasures.data.services.reporting import (
        run_report_job,
    )

    sensor1_id, sensor2_id, report_sensor_id, _ = setup_dummy_data_fresh_db
    report_sensor = fresh_db.session.get(Sensor, report_sensor_id)
    cli_input = _report_automation_cli_input(
        tmp_path,
        sensor1_id,
        sensor2_id,
        report_sensor_id,
        parameters_extra={"start-offset": "DB"},
        asset_id=report_sensor.generic_asset_id,
    )
    cli_input[cli_input.index("0 1 * * *")] = "* * * * *"  # due every minute
    cli_input += ["--timezone", "UTC"]
    freeze_server_now(datetime(2023, 4, 10, 10, 0, 30, tzinfo=timezone.utc))
    runner = app.test_cli_runner()
    result = runner.invoke(add_automation, cli_input)
    assert "Successfully created" in result.output, result.output
    automation = fresh_db.session.execute(select(Automation)).scalar_one()
    result = runner.invoke(run_automations)
    assert "queued 1 reporting job(s)" in result.output, result.output
    job = app.queues["reporting"].jobs[0]

    input_sensor = fresh_db.session.get(Sensor, sensor1_id)
    mocker.patch.object(
        PandasReporter,
        "compute",
        return_value=[
            {"name": "df_agg", "sensor": input_sensor, "data": pd.DataFrame()}
        ],
    )
    mocker.patch(
        "flexmeasures.data.services.reporting.get_current_job", return_value=job
    )
    mocker.patch(
        "flexmeasures.data.services.automations.get_current_job", return_value=job
    )
    with pytest.raises(GeneratorWritesUncheckedSensor, match=str(sensor1_id)):
        run_report_job(**job.kwargs)

    # the refusal failed the run, saying why
    from flexmeasures.data.models.automations import AutomationRun

    run = fresh_db.session.execute(select(AutomationRun)).scalar_one()
    assert run.execution_state == "failed"
    assert run.last_error_type == "GeneratorWritesUncheckedSensor"

    # a refused report covers nothing, so the next run still starts where the last successful one ended
    assert not app.redis_connection.get(f"automation-last-run:{automation.id}")


def test_a_failed_report_run_is_reported_by_monitoring(
    app,
    fresh_db,
    setup_dummy_data_fresh_db,
    clean_redis,
    tmp_path,
    freeze_server_now,
    mocker,
):
    """A report run whose job failed on the worker shows up in the host's monitoring digest, with the job's error."""
    from flexmeasures.cli.data_add import add_automation
    from flexmeasures.cli.jobs import run_automations
    from flexmeasures.cli.monitor import monitor_automations
    from flexmeasures.data.models.reporting.pandas_reporter import PandasReporter
    from flexmeasures.utils.job_utils import work_on_rq

    sensor1_id, sensor2_id, report_sensor_id, _ = setup_dummy_data_fresh_db
    report_sensor = fresh_db.session.get(Sensor, report_sensor_id)
    cli_input = _report_automation_cli_input(
        tmp_path,
        sensor1_id,
        sensor2_id,
        report_sensor_id,
        parameters_extra={"start-offset": "DB"},
        asset_id=report_sensor.generic_asset_id,
    )
    cli_input[cli_input.index("0 1 * * *")] = "* * * * *"  # due every minute
    cli_input += ["--timezone", "UTC"]
    freeze_server_now(datetime(2023, 4, 10, 10, 0, 30, tzinfo=timezone.utc))
    runner = app.test_cli_runner()
    result = runner.invoke(add_automation, cli_input)
    assert "Successfully created" in result.output, result.output
    automation = fresh_db.session.execute(select(Automation)).scalar_one()
    result = runner.invoke(run_automations)
    assert "queued 1 reporting job(s)" in result.output, result.output

    mocker.patch.object(
        PandasReporter, "compute", side_effect=KeyError("df_agg is missing")
    )
    work_on_rq(app.queues["reporting"])

    with app.mail.record_messages() as outbox:
        result = runner.invoke(monitor_automations, ["--recipient", "ops@example.test"])

    assert result.exit_code == 0, result.output
    assert len(outbox) == 1
    body = outbox[0].body
    assert f"Automation {automation.id} '{automation.name}' (reporting)" in body
    assert "failed once (execution failed: 1)" in body
    assert "last error: KeyError: 'df_agg is missing'" in body


def _two_output_report_automation_cli_input(
    tmp_path,
    sensor1_id,
    sensor2_id,
    report_sensor_id,
    report_sensor_2_id,
    parameters_extra=None,
    asset_id=1,
):
    """CLI input for a report automation aggregating into two output sensors."""
    reporter_config = dict(
        required_input=[{"name": "sensor_1"}, {"name": "sensor_2"}],
        required_output=[{"name": "df_agg"}, {"name": "df_sub"}],
        transformations=[
            dict(
                df_input="sensor_1",
                method="add",
                args=["@sensor_2"],
                df_output="df_agg",
            ),
            dict(method="resample_events", args=["2h"]),
            dict(
                df_input="sensor_1",
                method="subtract",
                args=["@sensor_2"],
                df_output="df_sub",
            ),
            dict(method="resample_events", args=["2h"]),
        ],
    )
    parameters = dict(
        input=[
            dict(name="sensor_1", sensor=sensor1_id),
            dict(name="sensor_2", sensor=sensor2_id),
        ],
        output=[
            dict(name="df_agg", sensor=report_sensor_id),
            dict(name="df_sub", sensor=report_sensor_2_id),
        ],
        **(parameters_extra or {}),
    )
    config_file = tmp_path / "reporter_config.yml"
    config_file.write_text(yaml.dump(reporter_config))
    parameters_file = tmp_path / "parameters.yml"
    parameters_file.write_text(yaml.dump(parameters))
    return [
        "--asset", str(asset_id),
        "--name", "Aggregation report",
        "--cron", "0 1 * * *",
        "--type", "reporting",
        "--reporter", "PandasReporter",
        "--config", str(config_file),
        "--parameters", str(parameters_file),
    ]  # fmt: skip


def _queue_two_output_report_automation(
    app, fresh_db, runner, tmp_path, sensor_ids, report_asset_id
):
    """Create a due two-output reporting automation and queue its job; return (automation, job)."""
    from flexmeasures.cli.data_add import add_automation
    from flexmeasures.cli.jobs import run_automations

    sensor1_id, sensor2_id, report_sensor_id, report_sensor_2_id = sensor_ids
    cli_input = _two_output_report_automation_cli_input(
        tmp_path,
        sensor1_id,
        sensor2_id,
        report_sensor_id,
        report_sensor_2_id,
        parameters_extra={"start-offset": "DB"},
        asset_id=report_asset_id,
    )
    cli_input[cli_input.index("0 1 * * *")] = "* * * * *"  # due every minute
    cli_input += ["--timezone", "UTC"]
    result = runner.invoke(add_automation, cli_input)
    assert "Successfully created" in result.output, result.output
    automation = fresh_db.session.execute(select(Automation)).scalar_one()
    result = runner.invoke(run_automations)
    assert "queued 1 reporting job(s)" in result.output, result.output
    return automation, app.queues["reporting"].jobs[0]


def test_run_report_automation_with_two_outputs_saves_both(
    app, fresh_db, setup_dummy_data_fresh_db, clean_redis, tmp_path, freeze_server_now
):
    """A reporting automation with two outputs persists both, with per-sensor counts."""
    from flexmeasures.data.models.time_series import Sensor
    from flexmeasures.utils.job_utils import work_on_rq

    sensor1_id, sensor2_id, report_sensor_id, report_sensor_2_id = (
        setup_dummy_data_fresh_db
    )
    report_sensor = fresh_db.session.get(Sensor, report_sensor_id)
    runner = app.test_cli_runner()
    # the dummy data lives in April 2023
    freeze_server_now(datetime(2023, 4, 10, 10, 0, 30, tzinfo=timezone.utc))
    automation, job = _queue_two_output_report_automation(
        app,
        fresh_db,
        runner,
        tmp_path,
        setup_dummy_data_fresh_db,
        report_sensor.generic_asset_id,
    )

    assert not app.redis_connection.get(f"automation-last-run:{automation.id}")
    work_on_rq(app.queues["reporting"])

    report_sensor = fresh_db.session.get(Sensor, report_sensor_id)
    stored_agg = report_sensor.search_beliefs(
        event_starts_after="2023-04-10T00:00:00+00:00",
        event_ends_before="2023-04-10T10:00:00+00:00",
    )
    assert (stored_agg.values.T == [1, 2 + 3, 4 + 5, 6 + 7, 8 + 9]).all()
    report_sensor_2 = fresh_db.session.get(Sensor, report_sensor_2_id)
    stored_sub = report_sensor_2.search_beliefs(
        event_starts_after="2023-04-10T00:00:00+00:00",
        event_ends_before="2023-04-10T10:00:00+00:00",
    )
    assert (stored_sub.values.T == [0, 0, 0, 0, 0]).all()

    assert job.return_value() == {
        "outputs": [
            {
                "sensor": report_sensor_id,
                "num-computed-beliefs": 5,
                "num-recorded-beliefs": 5,
            },
            {
                "sensor": report_sensor_2_id,
                "num-computed-beliefs": 5,
                "num-recorded-beliefs": 5,
            },
        ]
    }

    import pandas as pd

    covered_until = app.redis_connection.get(f"automation-last-run:{automation.id}")
    assert covered_until is not None
    assert pd.Timestamp(covered_until.decode()) == pd.Timestamp(
        "2023-04-10T10:00:00+00:00"
    )


def test_report_automation_refusal_leaves_all_outputs_unchanged(
    app,
    fresh_db,
    setup_dummy_data_fresh_db,
    clean_redis,
    tmp_path,
    freeze_server_now,
    mocker,
):
    """A reporter returning an unchecked sensor alongside valid outputs records nothing anywhere.

    The whole set of outputs is judged before any of it is written,
    so the permitted outputs stay exactly as they were, too.
    """
    from flexmeasures.data.models.reporting.pandas_reporter import PandasReporter
    from flexmeasures.data.models.time_series import Sensor
    from flexmeasures.data.services.reporting import (
        run_report_job,
    )

    sensor1_id, sensor2_id, report_sensor_id, report_sensor_2_id = (
        setup_dummy_data_fresh_db
    )
    report_sensor = fresh_db.session.get(Sensor, report_sensor_id)
    runner = app.test_cli_runner()
    freeze_server_now(datetime(2023, 4, 10, 10, 0, 30, tzinfo=timezone.utc))
    automation, job = _queue_two_output_report_automation(
        app,
        fresh_db,
        runner,
        tmp_path,
        setup_dummy_data_fresh_db,
        report_sensor.generic_asset_id,
    )

    input_sensor = fresh_db.session.get(Sensor, sensor1_id)
    real_compute = PandasReporter.compute

    def compute_with_rogue(self, *args, **kwargs):
        computed = real_compute(self, *args, **kwargs)
        return computed + [
            {"name": "rogue", "sensor": input_sensor, "data": computed[0]["data"]}
        ]

    mocker.patch.object(
        PandasReporter, "compute", autospec=True, side_effect=compute_with_rogue
    )
    mocker.patch(
        "flexmeasures.data.services.reporting.get_current_job", return_value=job
    )
    with pytest.raises(GeneratorWritesUncheckedSensor, match=str(sensor1_id)):
        run_report_job(**job.kwargs)

    for sensor_id in (report_sensor_id, report_sensor_2_id):
        sensor = fresh_db.session.get(Sensor, sensor_id)
        assert (
            len(
                sensor.search_beliefs(
                    event_starts_after="2023-04-10T00:00:00+00:00",
                    event_ends_before="2023-04-10T10:00:00+00:00",
                )
            )
            == 0
        )
    assert not app.redis_connection.get(f"automation-last-run:{automation.id}")


def test_empty_permitted_output_set_rejects_everything_before_any_save(
    app, fresh_db, setup_dummy_data_fresh_db, mocker
):
    """An empty permitted-output set refuses every result before anything is saved."""
    import timely_beliefs as tb

    from flexmeasures.data.models.time_series import Sensor
    from flexmeasures.data.services import (
        generator_results as generator_results_service,
    )
    from flexmeasures.data.services.reporting import (
        compute_and_save_report,
    )

    sensor1_id, *_ = setup_dummy_data_fresh_db
    sensor = fresh_db.session.get(Sensor, sensor1_id)

    class StubReporter:
        def compute(self, parameters=None):
            return [{"sensor": sensor, "data": tb.BeliefsDataFrame(sensor=sensor)}]

    save = mocker.patch.object(generator_results_service, "save_to_db_and_count")
    with pytest.raises(GeneratorWritesUncheckedSensor, match=str(sensor1_id)):
        compute_and_save_report(
            StubReporter(),
            {},
            permitted_output_sensor_ids=set(),
            automation_id=7,
        )
    save.assert_not_called()


def test_a_dry_run_refuses_unchecked_outputs_too(
    app, fresh_db, setup_dummy_data_fresh_db
):
    """A dry run with a permitted-output set refuses results for other sensors, rather than handing them back.

    Nothing is saved on a dry run, but a preview on the automation or API path would otherwise show results for unchecked sensors.
    """
    import timely_beliefs as tb

    from flexmeasures.data.models.time_series import Sensor
    from flexmeasures.data.services.reporting import (
        compute_report,
    )

    sensor1_id, *_ = setup_dummy_data_fresh_db
    sensor = fresh_db.session.get(Sensor, sensor1_id)

    class StubReporter:
        def compute(self, parameters=None):
            return [{"sensor": sensor, "data": tb.BeliefsDataFrame(sensor=sensor)}]

    with pytest.raises(GeneratorWritesUncheckedSensor, match=str(sensor1_id)):
        compute_report(
            StubReporter(),
            {},
            permitted_output_sensor_ids=set(),
            automation_id=7,
        )


def test_none_permitted_output_set_disables_output_guard(
    app, fresh_db, setup_dummy_data_fresh_db, mocker
):
    """Without a permitted-output set, results for any sensor proceed to saving (e.g. the trusted CLI path)."""
    import timely_beliefs as tb

    from flexmeasures.data.models.time_series import Sensor
    from flexmeasures.data.services import (
        generator_results as generator_results_service,
    )
    from flexmeasures.data.services.reporting import compute_and_save_report

    sensor1_id, *_ = setup_dummy_data_fresh_db
    sensor = fresh_db.session.get(Sensor, sensor1_id)

    class StubReporter:
        def compute(self, parameters=None):
            return [{"sensor": sensor, "data": tb.BeliefsDataFrame(sensor=sensor)}]

    save = mocker.patch.object(
        generator_results_service, "save_to_db_and_count", return_value=("mocked", 0)
    )
    _, saved = compute_and_save_report(
        StubReporter(), {}, permitted_output_sensor_ids=None
    )
    save.assert_called_once()
    assert saved == [{"sensor_id": sensor1_id, "n_computed": 0, "n_rows": 0}]


def test_report_job_persistence_failure_rolls_back_all_outputs(
    app,
    fresh_db,
    setup_dummy_data_fresh_db,
    clean_redis,
    tmp_path,
    freeze_server_now,
    mocker,
):
    """If saving fails midway, the job records nothing (single transaction) and the automation cursor does not move."""
    from flexmeasures.data.models.time_series import Sensor
    from flexmeasures.data.services import (
        generator_results as generator_results_service,
    )
    from flexmeasures.data.services.reporting import run_report_job

    sensor1_id, sensor2_id, report_sensor_id, report_sensor_2_id = (
        setup_dummy_data_fresh_db
    )
    report_sensor = fresh_db.session.get(Sensor, report_sensor_id)
    runner = app.test_cli_runner()
    freeze_server_now(datetime(2023, 4, 10, 10, 0, 30, tzinfo=timezone.utc))
    automation, job = _queue_two_output_report_automation(
        app,
        fresh_db,
        runner,
        tmp_path,
        setup_dummy_data_fresh_db,
        report_sensor.generic_asset_id,
    )

    mocker.patch(
        "flexmeasures.data.services.reporting.get_current_job", return_value=job
    )
    real_save = generator_results_service.save_to_db_and_count
    saves_attempted = []

    def fail_on_second_save(data, **kwargs):
        saves_attempted.append(data)
        if len(saves_attempted) > 1:
            raise RuntimeError("database gone")
        return real_save(data, **kwargs)

    mocker.patch.object(
        generator_results_service,
        "save_to_db_and_count",
        side_effect=fail_on_second_save,
    )
    with pytest.raises(RuntimeError, match="database gone"):
        run_report_job(**job.kwargs)

    # The first output really was saved before the failure,
    # so the unchanged counts below prove the failed run rolled everything back, leaving neither output pending nor committed.
    assert len(saves_attempted) == 2
    for sensor_id in (report_sensor_id, report_sensor_2_id):
        sensor = fresh_db.session.get(Sensor, sensor_id)
        assert (
            len(
                sensor.search_beliefs(
                    event_starts_after="2023-04-10T00:00:00+00:00",
                    event_ends_before="2023-04-10T10:00:00+00:00",
                )
            )
            == 0
        )
    assert not app.redis_connection.get(f"automation-last-run:{automation.id}")


def test_a_rerun_report_job_counts_what_it_saved_and_says_why_it_saved_nothing(
    app,
    fresh_db,
    setup_dummy_data_fresh_db,
    clean_redis,
    tmp_path,
    freeze_server_now,
    mocker,
):
    """A report job reports the beliefs it saved, not the ones it computed, and an unchanged rerun is not blamed on its inputs.

    Running the same job twice computes the same values, which the second run finds already on record.
    It has to count none of them as saved, and has to say so,
    rather than warn that its inputs do not align, which is what a report that computed nothing would be told.
    """
    from sqlalchemy import func

    from flexmeasures.data.models.time_series import Sensor, TimedBelief
    from flexmeasures.data.services.reporting import run_report_job

    *_, report_sensor_id, report_sensor_2_id = setup_dummy_data_fresh_db
    report_sensor = fresh_db.session.get(Sensor, report_sensor_id)
    runner = app.test_cli_runner()
    freeze_server_now(datetime(2023, 4, 10, 10, 0, 30, tzinfo=timezone.utc))
    _, job = _queue_two_output_report_automation(
        app,
        fresh_db,
        runner,
        tmp_path,
        setup_dummy_data_fresh_db,
        report_sensor.generic_asset_id,
    )
    mocker.patch(
        "flexmeasures.data.services.reporting.get_current_job", return_value=job
    )

    def count_reported_beliefs() -> int:
        return fresh_db.session.scalar(
            select(func.count())
            .select_from(TimedBelief)
            .filter(TimedBelief.sensor_id.in_((report_sensor_id, report_sensor_2_id)))
        )

    beliefs_before = count_reported_beliefs()
    first = run_report_job(**job.kwargs)
    assert first == {
        "outputs": [
            {"sensor": sensor_id, "num-computed-beliefs": 5, "num-recorded-beliefs": 5}
            for sensor_id in (report_sensor_id, report_sensor_2_id)
        ]
    }
    assert count_reported_beliefs() == beliefs_before + 10

    info = mocker.spy(app.logger, "info")
    warning = mocker.spy(app.logger, "warning")
    second = run_report_job(**job.kwargs)

    # The rerun computed as much as the first run did, which tells it apart from a run that computed nothing.
    assert second == {
        "outputs": [
            {"sensor": sensor_id, "num-computed-beliefs": 5, "num-recorded-beliefs": 0}
            for sensor_id in (report_sensor_id, report_sensor_2_id)
        ]
    }
    assert count_reported_beliefs() == beliefs_before + 10
    assert any(
        "already on record" in call.args[0] for call in info.call_args_list
    ), info.call_args_list
    assert not any(
        "no persistable values" in call.args[0] for call in warning.call_args_list
    ), warning.call_args_list


@pytest.mark.parametrize("persist", [False, True])
def test_a_report_can_skip_saving_and_leaves_commit_to_its_caller(
    app, fresh_db, setup_dummy_data_fresh_db, persist
):
    """A report can be computed without saving, or staged for its caller to commit."""
    import pandas as pd
    import timely_beliefs as tb
    from sqlalchemy import func

    from flexmeasures.data.models.time_series import Sensor, TimedBelief
    from flexmeasures.data.services.data_sources import get_or_create_source
    from flexmeasures.data.services.reporting import compute_and_save_report

    sensor = fresh_db.session.get(Sensor, setup_dummy_data_fresh_db[2])
    source = get_or_create_source("stub reporter", source_type="reporter")
    fresh_db.session.commit()

    def count_beliefs() -> int:
        return fresh_db.session.scalar(
            select(func.count()).select_from(TimedBelief).filter_by(sensor_id=sensor.id)
        )

    class StubReporter:
        def compute(self, parameters=None):
            beliefs = [
                tb.TimedBelief(
                    sensor=sensor,
                    source=source,
                    event_start=pd.Timestamp("2023-05-01T00:00:00+00:00")
                    + index * sensor.event_resolution,
                    belief_time=pd.Timestamp("2023-04-30T00:00:00+00:00"),
                    event_value=float(index),
                )
                for index in range(3)
            ]
            return [{"sensor": sensor, "data": tb.BeliefsDataFrame(beliefs)}]

    beliefs_before = count_beliefs()
    results, saved = compute_and_save_report(StubReporter(), {}, persist=persist)
    assert len(results[0]["data"]) == 3
    if persist:
        assert saved == [{"sensor_id": sensor.id, "n_computed": 3, "n_rows": 3}]
        assert count_beliefs() == beliefs_before + 3, "the results are staged"
    else:
        assert saved == []
        assert count_beliefs() == beliefs_before

    # A caller that decides against its transaction leaves no report behind.
    fresh_db.session.rollback()
    assert count_beliefs() == beliefs_before


def test_run_automations(
    app, fresh_db, setup_dummy_data_fresh_db, clean_redis, freeze_server_now
):
    """Active automations due this minute queue forecasting jobs (with trigger meta data); inactive ones do not.

    We use two automations with the same forecaster config (thus sharing a generator data source),
    to make sure one automation's run does not pollute the other's.
    """
    from flexmeasures.cli.data_add import add_automation
    from flexmeasures.cli.jobs import run_automations

    # Freeze the clock, as this test runs the runner twice and asserts that the second
    # run finds nothing due. Without freezing, a slow first run can cross a minute
    # boundary, after which an every-minute automation is legitimately due again.
    freeze_server_now(datetime(2026, 1, 15, 8, 58, 30, tzinfo=timezone.utc))
    sensor1_id, sensor2_id = setup_dummy_data_fresh_db[0], setup_dummy_data_fresh_db[1]
    runner = app.test_cli_runner()
    for name, sensor_id in [
        ("Every minute", sensor1_id),
        ("Also every minute", sensor2_id),
    ]:
        cli_input = {
            "asset": 1,
            "name": name,
            "cron": "* * * * *",  # due every minute
            "sensor": sensor_id,
        }
        result = runner.invoke(add_automation, to_flags(cli_input))
        assert "Successfully created" in result.output, result.output
    automations = fresh_db.session.scalars(select(Automation)).all()
    assert automations[0].generator_id == automations[1].generator_id

    result = runner.invoke(run_automations)
    assert result.exit_code == 0, result.output
    assert result.output.count("queued") == 2, result.output

    # check the queued jobs recorded how they were created
    jobs = app.queues["forecasting"].jobs
    assert len(jobs) > 0
    automation_ids = {automation.id for automation in automations}
    assert all(
        job.meta["trigger"]["origin"] == "automation"
        and job.meta["trigger"]["automation_id"] in automation_ids
        for job in jobs
    )
    # running again within the same minute does not queue jobs twice
    n_jobs = len(jobs)
    result = runner.invoke(run_automations)
    assert "No automations due" in result.output, result.output
    assert len(app.queues["forecasting"].jobs) == n_jobs

    # inactive automations are not due, while the jobs of their runs that left Redis without saying how they ended are noticed, and reported
    for automation in automations:
        automation.active = False
    fresh_db.session.commit()
    app.redis_connection.flushdb()
    result = runner.invoke(run_automations)
    assert "queued" not in result.output, result.output
    assert (
        result.output.count("is failed, as its job ended without saying so") == 2
    ), result.output
    result = runner.invoke(run_automations)
    assert "No automations due" in result.output, result.output


def test_run_automations_catches_up_once_after_downtime(
    app,
    fresh_db,
    setup_dummy_data_fresh_db,
    clean_redis,
    freeze_server_now,
):
    from flexmeasures.cli.data_add import add_automation
    from flexmeasures.cli.jobs import run_automations

    freeze_server_now(datetime(2026, 1, 15, 8, 58, 30, tzinfo=timezone.utc))
    runner = app.test_cli_runner()
    add_result = runner.invoke(
        add_automation,
        [
            "--asset",
            "1",
            "--name",
            "Amsterdam catch-up",
            "--cron",
            "0 10 * * *",
            "--timezone",
            "Europe/Amsterdam",
            "--sensor",
            str(setup_dummy_data_fresh_db[0]),
        ],
    )
    assert add_result.exit_code == 0, add_result.output

    freeze_server_now(datetime(2026, 1, 15, 9, 5, tzinfo=timezone.utc))
    first_result = runner.invoke(run_automations)
    assert first_result.exit_code == 0, first_result.output
    assert first_result.output.count("queued") == 1
    n_jobs = app.queues["forecasting"].count
    assert n_jobs > 0

    fresh_db.session.remove()
    second_result = runner.invoke(run_automations)
    assert second_result.exit_code == 0, second_result.output
    assert "No automations due" in second_result.output
    assert app.queues["forecasting"].count == n_jobs

    automation = fresh_db.session.scalars(select(Automation)).one()
    assert automation.timezone == "Europe/Amsterdam"
    assert automation.cursor == datetime(2026, 1, 15, 9, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    ("max_catchup", "expected_queued"),
    (
        # At 09:05 UTC, the missed 10:00 Amsterdam run is 5 minutes old.
        ("10", True),
        ("5", True),
        ("4", False),
        ("0", False),
    ),
)
def test_run_automations_bounds_catch_up(
    app,
    fresh_db,
    setup_dummy_asset_fresh_db,
    setup_dummy_data_fresh_db,
    clean_redis,
    freeze_server_now,
    max_catchup,
    expected_queued,
):
    from flexmeasures.cli.data_add import add_automation
    from flexmeasures.cli.jobs import run_automations

    freeze_server_now(datetime(2026, 1, 15, 8, 58, 30, tzinfo=timezone.utc))
    runner = app.test_cli_runner()
    add_result = runner.invoke(
        add_automation,
        [
            "--asset",
            str(setup_dummy_asset_fresh_db),
            "--name",
            "Amsterdam catch-up",
            "--cron",
            "0 10 * * *",
            "--timezone",
            "Europe/Amsterdam",
            "--sensor",
            str(setup_dummy_data_fresh_db[0]),
        ],
    )
    assert add_result.exit_code == 0, add_result.output

    freeze_server_now(datetime(2026, 1, 15, 9, 5, tzinfo=timezone.utc))
    result = runner.invoke(run_automations, ["--max-catchup", max_catchup])
    assert result.exit_code == 0, result.output
    if expected_queued:
        assert result.output.count("queued") == 1, result.output
        assert app.queues["forecasting"].count > 0
    else:
        assert "is skipped, as it is more than" in result.output, result.output
        assert "No automations due" in result.output, result.output
        assert app.queues["forecasting"].count == 0
    # the run is named by its time on the automation's own clock
    assert "scheduled for 2026-01-15 10:00 CET" in result.output, result.output

    # either way, the missed run is handled, so a later tick without a bound does not catch it up
    fresh_db.session.remove()
    n_jobs = app.queues["forecasting"].count
    second_result = runner.invoke(run_automations)
    assert "No automations due" in second_result.output, second_result.output
    assert app.queues["forecasting"].count == n_jobs
    automation = fresh_db.session.scalars(select(Automation)).one()
    assert automation.cursor == datetime(2026, 1, 15, 9, 0, tzinfo=timezone.utc)


def test_run_automations_refuses_a_bound_beyond_a_year(app):
    """A bound of more than a year is refused, rather than overflowing the datetime it is subtracted from."""
    from flexmeasures.cli.jobs import run_automations

    result = app.test_cli_runner().invoke(
        run_automations, ["--max-catchup", "2000000000"]
    )

    assert result.exit_code == 2, result.output
    assert "--max-catchup" in result.output


def test_run_automations_reports_durable_run_status(app, clean_redis, mocker):
    """The automation runner reports durable run and retry-attempt identifiers."""
    from flexmeasures.cli.jobs import run_automations

    automation = SimpleNamespace(
        id=42, name="Partial run", asset_id=1, type="scheduling", timezone="UTC"
    )
    run = SimpleNamespace(
        id=7,
        automation=automation,
        scheduled_at=datetime(2026, 8, 5, 1, 0, tzinfo=timezone.utc),
    )
    attempt = SimpleNamespace(attempt_no=2)
    claimed_run = SimpleNamespace(run=run, attempt=attempt)
    mocker.patch(
        "flexmeasures.cli.jobs.get_dispatchable_automation_runs",
        return_value=[claimed_run],
    )
    mocker.patch(
        "flexmeasures.cli.jobs.dispatch_automation_run",
        return_value={"run_id": 7, "job_id": "job-1", "n_jobs": 3},
    )
    runner = app.test_cli_runner()

    result = runner.invoke(run_automations)

    assert result.exit_code == 0, result.output
    assert "run 7 queued 3 scheduling job(s) for asset 1" in result.output
    assert "scheduled for 2026-08-05 01:00 UTC" in result.output


def test_run_automation_revalidates_output_scope(
    app, fresh_db, automation_scope_assets, clean_redis
):
    from flexmeasures.cli.data_add import add_automation
    from flexmeasures.cli.jobs import run_automations

    root_asset = automation_scope_assets["root_asset"]
    child_asset = automation_scope_assets["child_asset"]
    unrelated_asset = automation_scope_assets["unrelated_asset"]
    child_sensor = automation_scope_assets["sensors"]["child"]
    runner = app.test_cli_runner()

    add_result = runner.invoke(
        add_automation,
        [
            "--asset",
            str(root_asset.id),
            "--name",
            "moved output",
            "--cron",
            "* * * * *",
            "--sensor",
            str(child_sensor.id),
        ],
    )
    assert add_result.exit_code == 0, add_result.output

    child_asset.parent_asset = unrelated_asset
    fresh_db.session.commit()
    fresh_db.session.expire_all()

    run_result = runner.invoke(run_automations)

    assert run_result.exit_code == 1
    assert "must belong to asset" in run_result.output
    assert app.queues["forecasting"].count == 0


def test_run_one_automation_on_demand(
    app, fresh_db, setup_dummy_data_fresh_db, clean_redis, freeze_server_now
):
    """An on-demand run queues the automation's jobs without claiming its next scheduled run."""
    from flexmeasures.cli.data_add import add_automation
    from flexmeasures.cli.jobs import run_automations, run_one_automation

    freeze_server_now(datetime(2026, 1, 15, 8, 58, 30, tzinfo=timezone.utc))
    runner = app.test_cli_runner()
    cli_input = {
        "asset": 1,
        "name": "Daily forecasts",
        "cron": "0 10 * * *",  # not due at the time we trigger it by hand
        "timezone": "UTC",
        "sensor": setup_dummy_data_fresh_db[0],
    }
    add_result = runner.invoke(add_automation, to_flags(cli_input))
    assert add_result.exit_code == 0, add_result.output
    automation = fresh_db.session.scalars(select(Automation)).one()
    cursor_before = automation.cursor

    run_result = runner.invoke(run_one_automation, ["--automation", str(automation.id)])

    assert run_result.exit_code == 0, run_result.output
    assert "queued" in run_result.output
    n_jobs = app.queues["forecasting"].count
    assert n_jobs > 0
    # the jobs are recorded as this automation's jobs, just like those of a recurring run.
    assert all(
        job.meta["trigger"]["origin"] == "automation"
        and job.meta["trigger"]["automation_id"] == automation.id
        for job in app.queues["forecasting"].jobs
    )
    assert fresh_db.session.execute(
        select(AssetAuditLog).filter(
            AssetAuditLog.event.like("Triggered a run of automation%")
        )
    ).scalar_one_or_none()

    # the cursor stayed put, so the scheduled run still happens.
    fresh_db.session.expire_all()
    assert automation.cursor == cursor_before
    freeze_server_now(datetime(2026, 1, 15, 10, 0, tzinfo=timezone.utc))
    scheduled_result = runner.invoke(run_automations)
    assert scheduled_result.exit_code == 0, scheduled_result.output
    assert scheduled_result.output.count("queued") == 1, scheduled_result.output
    assert app.queues["forecasting"].count > n_jobs


def test_a_refused_run_points_at_the_cli_and_records_no_hint(
    app,
    fresh_db,
    setup_dummy_data_fresh_db,
    setup_roles_users_fresh_db,
    clean_redis,
    freeze_server_now,
):
    """When the user an automation runs as may not run it, the CLI names its own way to take over, while the run records only the refusal."""
    from flexmeasures.cli.data_add import add_automation
    from flexmeasures.cli.jobs import run_automations, run_one_automation
    from flexmeasures.data.models.automations import AutomationRun

    freeze_server_now(datetime(2026, 1, 15, 8, 58, 30, tzinfo=timezone.utc))
    runner = app.test_cli_runner()
    cli_input = {
        "asset": 1,
        "name": "Forecasts run as someone without access",
        "cron": "0 10 * * *",
        "timezone": "UTC",
        "sensor": setup_dummy_data_fresh_db[0],
    }
    assert runner.invoke(add_automation, to_flags(cli_input)).exit_code == 0
    automation = fresh_db.session.scalars(select(Automation)).one()
    supplier_id = setup_roles_users_fresh_db["Test Supplier User"]
    automation.execution_user_id = supplier_id
    fresh_db.session.commit()
    hint = f"Run it as someone who may with `flexmeasures edit automation --id {automation.id} --run-as <user id>`."

    # On its own, and along with what waits for it, which goes through the same refusal.
    for extra_args in ([], ["--with-downstream"]):
        result = runner.invoke(
            run_one_automation, ["--automation", str(automation.id), *extra_args]
        )
        assert result.exit_code != 0
        output = " ".join(result.output.split())
        assert (
            f"runs as Test Supplier User (user {supplier_id}), who does not have"
            in output
        )
        assert output.endswith(hint) or f"{hint} Aborted!" in output, output
        assert "Run as me" not in output and "run-as-me" not in output

    freeze_server_now(datetime(2026, 1, 15, 10, 0, tzinfo=timezone.utc))
    result = runner.invoke(run_automations)
    assert hint in " ".join(result.output.split()), result.output
    # The runs on demand are recorded too, and none of the runs says how to take over.
    runs = fresh_db.session.scalars(
        select(AutomationRun).order_by(AutomationRun.id)
    ).all()
    assert [run.trigger for run in runs] == ["on-demand", "on-demand", "schedule"]
    for run in runs:
        assert f"Test Supplier User (user {supplier_id}), who does not have" in (
            run.last_error_message
        )
        assert "--run-as" not in run.last_error_message
        assert "run-as-me" not in run.last_error_message


def test_run_one_automation_runs_inactive_automation(
    app, fresh_db, setup_dummy_data_fresh_db, clean_redis
):
    """An inactive automation can be tried out on demand, while it stays out of the recurring runs."""
    from flexmeasures.cli.data_add import add_automation
    from flexmeasures.cli.jobs import run_automations, run_one_automation

    runner = app.test_cli_runner()
    add_result = runner.invoke(
        add_automation,
        to_flags(
            {
                "asset": 1,
                "name": "Not active yet",
                "cron": "* * * * *",
                "sensor": setup_dummy_data_fresh_db[0],
            }
        )
        + ["--inactive"],
    )
    assert add_result.exit_code == 0, add_result.output
    automation = fresh_db.session.scalars(select(Automation)).one()

    scheduled_result = runner.invoke(run_automations)
    assert "No automations due" in scheduled_result.output, scheduled_result.output

    run_result = runner.invoke(run_one_automation, ["--automation", str(automation.id)])

    assert run_result.exit_code == 0, run_result.output
    assert "queued" in run_result.output
    assert app.queues["forecasting"].count > 0


def test_run_one_automation_without_queued_job_is_an_error(
    app, fresh_db, setup_dummy_data_fresh_db, clean_redis, mocker
):
    """A run which reports no job is an error, rather than a success which recorded nothing."""
    from flexmeasures.cli.data_add import add_automation
    from flexmeasures.cli.jobs import run_one_automation

    runner = app.test_cli_runner()
    add_result = runner.invoke(
        add_automation,
        to_flags(
            {
                "asset": 1,
                "name": "Reports no job",
                "cron": "0 6 * * *",
                "sensor": setup_dummy_data_fresh_db[0],
            }
        ),
    )
    assert add_result.exit_code == 0, add_result.output
    automation = fresh_db.session.scalars(select(Automation)).one()
    mocker.patch(
        "flexmeasures.data.services.automations.run_automation", return_value=None
    )

    result = runner.invoke(run_one_automation, ["--automation", str(automation.id)])

    assert result.exit_code == 1, result.output
    assert "did not queue any job" in result.output
    assert not fresh_db.session.execute(
        select(AssetAuditLog).filter(
            AssetAuditLog.event.like("Triggered a run of automation%")
        )
    ).scalar_one_or_none()


def test_run_one_automation_reports_unknown_automation(app, fresh_db, clean_redis):
    from flexmeasures.cli.jobs import run_one_automation

    result = app.test_cli_runner().invoke(run_one_automation, ["--automation", "9999"])

    assert result.exit_code == 2, result.output
    assert "No automation found with id 9999" in result.output
    assert app.queues["forecasting"].count == 0


def test_the_configured_timezone_is_what_an_asset_without_one_falls_back_to(
    app, fresh_db, setup_dummy_data_fresh_db, monkeypatch
):
    """Only an asset with neither a timezone attribute nor a sensor leaves the server's setting to decide.

    A sensor carries a timezone of its own, defaulting to UTC, so an asset with sensors always has one to offer.
    """
    from flexmeasures.data.models.automations import get_default_automation_timezone

    monkeypatch.setitem(app.config, "FLEXMEASURES_TIMEZONE", "America/New_York")
    asset_type = fresh_db.session.scalars(select(GenericAssetType)).first()
    bare_asset = GenericAsset(name="no timezone here", generic_asset_type=asset_type)
    fresh_db.session.add(bare_asset)
    fresh_db.session.flush()
    assert not bare_asset.sensors

    assert get_default_automation_timezone(bare_asset) == "America/New_York"

    with_sensors = fresh_db.session.get(GenericAsset, 1)
    assert with_sensors.sensors
    assert get_default_automation_timezone(with_sensors) == "UTC"

    with_sensors.attributes = {**with_sensors.attributes, "timezone": "Europe/Lisbon"}
    assert get_default_automation_timezone(with_sensors) == "Europe/Lisbon"


@pytest.mark.parametrize(
    "option", ["--data-generator", "--forecaster", "--scheduler", "--reporter"]
)
def test_the_data_generator_can_be_named_by_what_it_is(
    app, fresh_db, setup_dummy_data_fresh_db, option
):
    """All four spellings set the same thing, so a caller can name the generator by its kind.

    The class a forecast automation runs is a data generator; `--forecaster` says which kind it is.
    """
    from flexmeasures.cli.data_add import add_automation

    result = app.test_cli_runner().invoke(
        add_automation,
        [
            "--asset",
            "1",
            "--name",
            f"Named by {option}",
            "--cron",
            "0 6 * * *",
            "--sensor",
            str(setup_dummy_data_fresh_db[0]),
            option,
            "TrainPredictPipeline",
        ],
    )

    assert result.exit_code == 0, result.output
    automation = fresh_db.session.scalars(
        select(Automation).filter_by(name=f"Named by {option}")
    ).one()
    assert automation.generator.model == "TrainPredictPipeline"


def automation_row_cell(output: str, name: str, header: str) -> str:
    """Read one cell of the `show automations` table, by the column position of its header.

    Substring checks on a whole row are not enough here, as a cell's value may also occur in the automation's own name.
    """
    headers = [
        "ID",
        "Asset",
        "Name",
        "Type",
        "Active",
        "Critical",
        "Monitored",
        "Cron",
        "Timezone",
        "Runs as",
        "Status",
    ]
    lines = output.splitlines()
    header_line = next(line for line in lines if all(h in line for h in headers))
    starts = [header_line.index(h) for h in headers]
    row = next(line for line in lines if name in line and line != header_line)
    column = headers.index(header)
    end = starts[column + 1] if column + 1 < len(starts) else len(row)
    return row[starts[column] : end].strip()


def test_show_automations_lists_all_and_shows_one(
    app, fresh_db, setup_dummy_data_fresh_db
):
    """`show automations` lists automations with their IDs, and shows one in detail with --id."""
    from flexmeasures.cli.data_add import add_automation
    from flexmeasures.cli.data_show import list_automations

    sensor_id, regressor_id = setup_dummy_data_fresh_db[0], setup_dummy_data_fresh_db[1]
    runner = app.test_cli_runner()
    result = runner.invoke(
        add_automation,
        to_flags(
            {
                "asset": 1,
                "name": "Day-ahead PV forecasts",
                "cron": "0 6 * * *",
                "timezone": "Europe/Amsterdam",
                "sensor": sensor_id,
                "regressors": regressor_id,
            }
        ),
    )
    assert "Successfully created" in result.output, result.output
    automation = fresh_db.session.execute(
        select(Automation).filter_by(name="Day-ahead PV forecasts")
    ).scalar_one()
    cursor_before = automation.cursor

    # the list view holds the ID to pass to the edit, delete and run commands
    result = runner.invoke(list_automations, [])
    assert result.exit_code == 0, result.output
    name = "Day-ahead PV forecasts"
    assert automation_row_cell(result.output, name, "ID") == str(automation.id)
    assert automation_row_cell(result.output, name, "Type") == "forecasting"
    assert automation_row_cell(result.output, name, "Cron") == "0 6 * * *"
    assert automation_row_cell(result.output, name, "Timezone") == "Europe/Amsterdam"
    # Set up through the CLI, which is trusted, so its runs check nobody's access.
    assert automation_row_cell(result.output, name, "Runs as") == "nobody (CLI)"
    assert (
        automation_row_cell(result.output, name, "Asset") == "DummyGenericAsset (ID: 1)"
    )

    # the detail view adds the recurrence in words, the cursor, the parameters and the sensors
    result = runner.invoke(list_automations, ["--id", automation.id])
    assert result.exit_code == 0, result.output
    assert f"Automation {automation.id}: Day-ahead PV forecasts" in result.output
    assert "At 06:00" in result.output
    assert automation.cursor.isoformat() in result.output
    assert str(regressor_id) in result.output
    assert (
        f"{automation.generator.name} (ID: {automation.generator.id}, model: {automation.generator.model})"
        in result.output
    )
    assert "Sensors it reads" in result.output
    assert "Sensors it writes" in result.output
    reads_from, writes_to = result.output.split("Sensors it reads:")[1].split(
        "Sensors it writes:"
    )
    assert "sensor 1" in writes_to
    assert "sensor 1" in reads_from and "sensor 2" in reads_from

    # showing an automation is not running it, so the next recurring run still happens as scheduled
    fresh_db.session.refresh(automation)
    assert automation.cursor == cursor_before


def test_show_automations_are_listed_by_asset_and_id(
    app, fresh_db, automation_scope_assets
):
    """The listing is ordered by asset and then by ID, whatever order the automations were created in."""
    from flexmeasures.cli.data_add import add_automation
    from flexmeasures.cli.data_show import list_automations

    root_asset = automation_scope_assets["root_asset"]
    child_asset = automation_scope_assets["child_asset"]
    sensors = automation_scope_assets["sensors"]
    assert root_asset.id < child_asset.id

    runner = app.test_cli_runner()
    # created out of order, so that insertion order cannot pass for the promised order
    for asset, sensor_name, name in (
        (child_asset, "child", "Second"),
        (root_asset, "root", "First"),
        (child_asset, "child", "Third"),
    ):
        result = runner.invoke(
            add_automation,
            to_flags(
                {"asset": asset.id, "name": name, "sensor": sensors[sensor_name].id}
            ),
        )
        assert "Successfully created" in result.output, result.output

    automations = {
        automation.name: automation
        for automation in fresh_db.session.scalars(select(Automation)).all()
    }
    # the root asset's automation comes first, and the child asset's two follow in ID order
    expected_ids = [
        automations["First"].id,
        automations["Second"].id,
        automations["Third"].id,
    ]
    result = runner.invoke(list_automations, [])
    assert result.exit_code == 0, result.output
    printed_ids = [
        int(line.split()[0])
        for line in result.output.splitlines()
        if line.strip() and line.strip()[0].isdigit()
    ]
    assert printed_ids == expected_ids


def test_show_automations_includes_inactive_ones(app, setup_dummy_data_fresh_db):
    """An automation which is not running is exactly the one an operator is looking for, so it is listed, too."""
    from flexmeasures.cli.data_add import add_automation
    from flexmeasures.cli.data_show import list_automations

    sensor_id = setup_dummy_data_fresh_db[0]
    runner = app.test_cli_runner()
    result = runner.invoke(
        add_automation,
        to_flags(
            {
                "asset": 1,
                "name": "Paused forecasts",
                "sensor": sensor_id,
            }
        )
        + ["--inactive"],
    )
    assert "Successfully created" in result.output, result.output

    result = runner.invoke(list_automations, [])
    assert result.exit_code == 0, result.output
    assert automation_row_cell(result.output, "Paused forecasts", "Active") == "no"


def test_show_automations_says_which_are_critical(
    app, fresh_db, setup_dummy_data_fresh_db
):
    """A host that flags automations from the CLI can check from the CLI which of them page."""
    from flexmeasures.cli.data_add import add_automation
    from flexmeasures.cli.data_show import list_automations

    sensor_id = setup_dummy_data_fresh_db[0]
    runner = app.test_cli_runner()
    for name, flags in (("Paging forecasts", ["--critical"]), ("Quiet forecasts", [])):
        result = runner.invoke(
            add_automation,
            to_flags({"asset": 1, "name": name, "sensor": sensor_id}) + flags,
        )
        assert "Successfully created" in result.output, result.output

    result = runner.invoke(list_automations, [])
    assert result.exit_code == 0, result.output
    assert automation_row_cell(result.output, "Paging forecasts", "Critical") == "yes"
    assert automation_row_cell(result.output, "Quiet forecasts", "Critical") == "no"

    automation = fresh_db.session.scalars(
        select(Automation).filter_by(name="Paging forecasts")
    ).one()
    result = runner.invoke(list_automations, ["--id", str(automation.id)])
    assert result.exit_code == 0, result.output
    assert any(
        line.split() == ["Critical", "yes"] for line in result.output.splitlines()
    ), result.output


def test_add_edit_and_show_an_unmonitored_automation(
    app, fresh_db, setup_dummy_data_fresh_db
):
    """An automation can be created without monitoring and edited to be monitored, and both views say which it is."""
    from flexmeasures.cli.data_add import add_automation
    from flexmeasures.cli.data_edit import edit_automation
    from flexmeasures.cli.data_show import list_automations

    runner = app.test_cli_runner()
    result = runner.invoke(
        add_automation,
        to_flags(
            {
                "asset": 1,
                "name": "Experimental forecasts",
                "sensor": setup_dummy_data_fresh_db[0],
            }
        )
        + ["--unmonitored"],
    )
    assert "Successfully created" in result.output, result.output
    automation = fresh_db.session.scalars(select(Automation)).one()
    assert automation.monitored is False

    result = runner.invoke(list_automations, [])
    assert result.exit_code == 0, result.output
    assert (
        automation_row_cell(result.output, "Experimental forecasts", "Monitored")
        == "no"
    )
    result = runner.invoke(list_automations, ["--id", automation.id])
    assert result.exit_code == 0, result.output
    assert re.search(r"^Monitored\s+no$", result.output, re.MULTILINE)
    result = runner.invoke(list_automations, ["--id", automation.id, "--as-json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["monitored"] is False

    result = runner.invoke(edit_automation, ["--id", automation.id, "--monitored"])
    assert result.exit_code == 0, result.output
    assert "monitoring switched on" in result.output
    fresh_db.session.refresh(automation)
    assert automation.monitored is True


def test_show_automations_without_any_automations(app, setup_dummy_data_fresh_db):
    """Without automations, the command says so rather than printing an empty table."""
    from flexmeasures.cli.data_show import list_automations

    result = app.test_cli_runner().invoke(list_automations, [])

    assert result.exit_code == 0, result.output
    assert "No automations created yet" in result.output


def test_show_automations_reports_unknown_automation(app, setup_dummy_data_fresh_db):
    """An ID which does not exist is reported as such."""
    from flexmeasures.cli.data_show import list_automations

    result = app.test_cli_runner().invoke(list_automations, ["--id", "9999"])

    assert result.exit_code == 2, result.output
    assert "No automation found with id 9999" in result.output


def test_show_automations_handles_unresolved_sensors(
    app, fresh_db, setup_dummy_data_fresh_db
):
    """When the sensors cannot be worked out, the rest of the automation is still shown.

    Those other details are often what is needed to work out why the sensors do not resolve.
    """
    from flexmeasures.cli.data_add import add_automation
    from flexmeasures.cli.data_show import list_automations

    sensor_id = setup_dummy_data_fresh_db[0]
    runner = app.test_cli_runner()
    result = runner.invoke(
        add_automation,
        to_flags({"asset": 1, "name": "Broken forecasts", "sensor": sensor_id}),
    )
    assert "Successfully created" in result.output, result.output
    automation = fresh_db.session.execute(
        select(Automation).filter_by(name="Broken forecasts")
    ).scalar_one()

    # the parameters no longer load, as happens when a sensor referred to has been deleted
    automation.parameters = {"sensor": "no-such-sensor"}
    fresh_db.session.commit()

    result = runner.invoke(list_automations, ["--id", automation.id])
    assert result.exit_code == 0, result.output
    assert f"Automation {automation.id}: Broken forecasts" in result.output
    assert automation.cronstr in result.output
    assert f"Automation {automation.id} ('Broken forecasts')" in result.output
    assert (
        f"Could not determine the sensors of automation {automation.id}"
        in result.output
    )
    assert "Sensors it reads" not in result.output


def test_show_automations_names_the_automation_when_schedule_sensors_are_unknown(
    app, fresh_db, setup_dummy_data_fresh_db, tmp_path
):
    """A schedule automation's own message names its asset, which does not say which automation broke.

    An asset may carry several of them, so the command names the automation itself.
    """
    from flexmeasures.cli.data_add import add_automation
    from flexmeasures.cli.data_show import list_automations

    parameters_file = tmp_path / "parameters.yml"
    parameters_file.write_text('duration: "PT12H"\n')
    runner = app.test_cli_runner()
    result = runner.invoke(
        add_automation,
        [
            "--asset", "1",
            "--name", "Broken schedules",
            "--cron", "0 * * * *",
            "--type", "scheduling",
            "--parameters", str(parameters_file),
        ],
    )  # fmt: skip
    assert "Successfully created" in result.output, result.output
    automation = fresh_db.session.execute(
        select(Automation).filter_by(name="Broken schedules")
    ).scalar_one()

    # the parameters no longer load, as happens when a flex-model sensor has been deleted
    automation.parameters = {"duration": "not a duration"}
    fresh_db.session.commit()

    result = runner.invoke(list_automations, ["--id", automation.id])
    assert result.exit_code == 0, result.output
    assert f"Automation {automation.id} ('Broken schedules')" in result.output
    assert "Could not determine the sensors of schedule automation" in result.output
    assert "Sensors it reads" not in result.output


def test_show_automations_shows_a_schedule_automation(
    app, fresh_db, setup_dummy_data_fresh_db, tmp_path
):
    """A schedule automation lists and shows like a forecast one, as nothing here is specific to forecasts."""
    from flexmeasures.cli.data_add import add_automation
    from flexmeasures.cli.data_show import list_automations

    parameters_file = tmp_path / "parameters.yml"
    parameters_file.write_text('duration: "PT12H"\n')
    runner = app.test_cli_runner()
    result = runner.invoke(
        add_automation,
        [
            "--asset", "1",
            # a name which does not itself contain the type, so that the Type cell is really checked
            "--name", "Nightly run",
            "--cron", "0 * * * *",
            "--type", "scheduling",
            "--parameters", str(parameters_file),
        ],
    )  # fmt: skip
    assert "Successfully created" in result.output, result.output
    automation = fresh_db.session.execute(
        select(Automation).filter_by(name="Nightly run")
    ).scalar_one()
    assert automation.type == "scheduling"

    result = runner.invoke(list_automations, [])
    assert result.exit_code == 0, result.output
    assert automation_row_cell(result.output, "Nightly run", "Type") == "scheduling"

    result = runner.invoke(list_automations, ["--id", automation.id])
    assert result.exit_code == 0, result.output
    assert re.search(r"^Type\s+scheduling$", result.output, re.MULTILINE)
    assert automation.parameters["duration"] in result.output


def _add_hourly_automation(runner, sensor_id: int, name: str, *extra_args):
    from flexmeasures.cli.data_add import add_automation

    return runner.invoke(
        add_automation,
        [
            "--asset",
            "1",
            "--name",
            name,
            "--cron",
            "0 * * * *",
            "--timezone",
            "UTC",
            "--sensor",
            str(sensor_id),
            *extra_args,
        ],
    )


def test_add_edit_and_show_automation_dependencies(
    app, fresh_db, setup_dummy_data_fresh_db
):
    """An automation can be told to wait for another with --depends-on, which edit replaces or clears, and show lists."""
    from flexmeasures.cli.data_edit import edit_automation
    from flexmeasures.cli.data_show import list_automations

    runner = app.test_cli_runner()
    sensor_id = setup_dummy_data_fresh_db[0]
    assert _add_hourly_automation(runner, sensor_id, "Upstream").exit_code == 0
    upstream = fresh_db.session.scalars(
        select(Automation).filter_by(name="Upstream")
    ).one()

    result = _add_hourly_automation(
        runner,
        sensor_id,
        "Downstream",
        "--depends-on",
        str(upstream.id),
        "--allow-failure-of",
        str(upstream.id),
    )
    assert result.exit_code == 0, result.output
    downstream = fresh_db.session.scalars(
        select(Automation).filter_by(name="Downstream")
    ).one()
    assert [
        (dependency.upstream_id, dependency.allow_failure)
        for dependency in downstream.dependencies
    ] == [(upstream.id, True)]

    shown = runner.invoke(list_automations, ["--id", downstream.id])
    assert shown.exit_code == 0, shown.output
    assert (
        f"Upstream (ID: {upstream.id}, {upstream.cronstr} in {upstream.timezone}), also when it fails"
        in shown.output
    )
    shown_upstream = runner.invoke(list_automations, ["--id", upstream.id])
    assert shown_upstream.exit_code == 0, shown_upstream.output
    assert "Waited for by" in shown_upstream.output
    assert f"Downstream (ID: {downstream.id})" in shown_upstream.output

    # The upstream automation can move to another schedule while another one waits for it.
    moved = runner.invoke(
        edit_automation, ["--id", str(upstream.id), "--cron", "*/15 * * * *"]
    )
    assert moved.exit_code == 0, moved.output

    cleared = runner.invoke(
        edit_automation, ["--id", str(downstream.id), "--no-dependencies"]
    )
    assert cleared.exit_code == 0, cleared.output
    fresh_db.session.expire_all()
    assert fresh_db.session.get(Automation, downstream.id).dependencies == []


def test_run_automations_reports_what_it_reconciled(
    app, fresh_db, setup_dummy_data_fresh_db, monkeypatch
):
    """A tick that fails a killed job's run and skips what waits for it says so, rather than that no automations were due."""
    from flexmeasures.cli import jobs
    from flexmeasures.cli.jobs import run_automations

    runner = app.test_cli_runner()
    sensor_id = setup_dummy_data_fresh_db[0]
    assert _add_hourly_automation(runner, sensor_id, "Upstream").exit_code == 0
    automation = fresh_db.session.scalars(
        select(Automation).filter_by(name="Upstream")
    ).one()
    run = AutomationRun(
        automation=automation,
        scheduled_at=automation.cursor,
        revision=automation.revision,
        automation_type=automation.type,
        generator_id=automation.generator_id,
        dispatch_state="queued",
        execution_state="failed",
        attempt_count=1,
        parameters={},
        plan={},
        last_error_message="The job left the queue without saying how it ended.",
    )
    fresh_db.session.add(run)
    fresh_db.session.commit()

    def tick(now, report):
        report.append(
            {"run": run, "event": "reconciled", "message": run.last_error_message}
        )
        return []

    monkeypatch.setattr(jobs, "get_dispatchable_automation_runs", tick)
    result = runner.invoke(run_automations)

    assert result.exit_code == 0, result.output
    assert "No automations due" not in result.output
    assert (
        f"Automation {automation.id} ('Upstream') run {run.id}" in result.output
        and "is failed, as its job ended without saying so. The job left the queue without saying how it ended."
        in result.output
    )


def test_run_automation_with_downstream(
    app, fresh_db, setup_dummy_data_fresh_db, clean_redis
):
    """--with-downstream runs the automations waiting for this one, too, each holding back until the run it waits for ended."""
    from flexmeasures.cli.jobs import run_one_automation

    runner = app.test_cli_runner()
    sensor_id = setup_dummy_data_fresh_db[0]
    assert _add_hourly_automation(runner, sensor_id, "Upstream").exit_code == 0
    upstream = fresh_db.session.scalars(
        select(Automation).filter_by(name="Upstream")
    ).one()
    added = _add_hourly_automation(
        runner, sensor_id, "Downstream", "--depends-on", str(upstream.id)
    )
    assert added.exit_code == 0, added.output

    result = runner.invoke(
        run_one_automation, ["--automation", str(upstream.id), "--with-downstream"]
    )

    assert result.exit_code == 0, result.output
    assert "('Downstream') run" in result.output and "is waiting" in result.output
    fresh_db.session.expire_all()
    runs = fresh_db.session.scalars(
        select(AutomationRun).order_by(AutomationRun.id)
    ).all()
    assert [(run.automation.name, run.trigger, run.dispatch_state) for run in runs] == [
        ("Upstream", "on-demand", "queued"),
        ("Downstream", "on-demand", "waiting"),
    ]


def test_deleting_an_automation_warns_about_what_waits_for_it(
    app, fresh_db, setup_dummy_data_fresh_db
):
    """Without --force, the prompt names the automations that lose what they wait for."""
    from flexmeasures.cli.data_delete import delete_automation

    runner = app.test_cli_runner()
    sensor_id = setup_dummy_data_fresh_db[0]
    assert _add_hourly_automation(runner, sensor_id, "Upstream").exit_code == 0
    upstream = fresh_db.session.scalars(
        select(Automation).filter_by(name="Upstream")
    ).one()
    added = _add_hourly_automation(
        runner, sensor_id, "Downstream", "--depends-on", str(upstream.id)
    )
    assert added.exit_code == 0, added.output

    result = runner.invoke(delete_automation, ["--id", str(upstream.id)], input="n\n")

    assert "'Downstream'" in result.output
    assert "will run without it" in result.output
    assert fresh_db.session.get(Automation, upstream.id) is not None


def test_run_automation_with_upstream(
    app, fresh_db, setup_dummy_data_fresh_db, clean_redis
):
    """--with-upstream runs what this automation waits for first, and --exclude keeps one of those from running."""
    from flexmeasures.cli.jobs import run_one_automation

    runner = app.test_cli_runner()
    sensor_id = setup_dummy_data_fresh_db[0]
    assert _add_hourly_automation(runner, sensor_id, "Upstream").exit_code == 0
    upstream = fresh_db.session.scalars(
        select(Automation).filter_by(name="Upstream")
    ).one()
    added = _add_hourly_automation(
        runner, sensor_id, "Downstream", "--depends-on", str(upstream.id)
    )
    assert added.exit_code == 0, added.output
    downstream = fresh_db.session.scalars(
        select(Automation).filter_by(name="Downstream")
    ).one()

    result = runner.invoke(
        run_one_automation,
        ["--automation", str(downstream.id), "--with-upstream"],
    )
    assert result.exit_code == 0, result.output
    assert f"Automation {upstream.id} ('Upstream')" in result.output
    assert f"Automation {downstream.id} ('Downstream')" in result.output
    assert "is waiting" in result.output

    excluded = runner.invoke(
        run_one_automation,
        [
            "--automation",
            str(downstream.id),
            "--with-upstream",
            "--exclude",
            str(upstream.id),
        ],
    )
    assert excluded.exit_code == 0, excluded.output
    assert (
        f"Automation {upstream.id} ('Upstream') does not run. You left it out."
        in excluded.output
    )
    assert f"Automation {upstream.id} ('Upstream') run" not in excluded.output

    both = runner.invoke(
        run_one_automation,
        ["--automation", str(upstream.id), "--with-upstream", "--with-downstream"],
    )
    assert both.exit_code != 0
    assert "either" in both.output

    alone = runner.invoke(
        run_one_automation, ["--automation", str(upstream.id), "--exclude", "1"]
    )
    assert alone.exit_code != 0


def test_add_automation_allow_failure_of_needs_depends_on(
    app, fresh_db, setup_dummy_data_fresh_db
):
    runner = app.test_cli_runner()
    sensor_id = setup_dummy_data_fresh_db[0]
    assert _add_hourly_automation(runner, sensor_id, "Upstream").exit_code == 0
    upstream = fresh_db.session.scalars(
        select(Automation).filter_by(name="Upstream")
    ).one()

    result = _add_hourly_automation(
        runner, sensor_id, "Downstream", "--allow-failure-of", str(upstream.id)
    )

    assert result.exit_code == 2, result.output
    assert "which --depends-on does not" in result.output
    assert (
        fresh_db.session.scalars(
            select(Automation).filter_by(name="Downstream")
        ).one_or_none()
        is None
    )


@pytest.mark.parametrize(
    "messages, lines",
    [
        ("Not a report.", ["Not a report."]),
        ({"parameters": ["Missing input."]}, ["parameters: Missing input."]),
        (
            {"parameters": {"input": {0: {"sensor": ["Unknown field."]}}}},
            ["parameters.input[0].sensor: Unknown field."],
        ),
        (
            {"config": {"_schema": ["Pick one."]}, "cron": ["Bad.", "Worse."]},
            ["config: Pick one.", "cron: Bad.", "cron: Worse."],
        ),
    ],
)
def test_list_validation_messages(messages, lines):
    """Each message of a validation error gets a line of its own, after the part of the definition it is about."""
    from flexmeasures.cli.utils import list_validation_messages

    assert list_validation_messages(messages) == lines
