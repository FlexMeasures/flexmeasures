import pytest

import pandas as pd
import timely_beliefs as tb
from sqlalchemy import select

from flexmeasures.cli.tests.utils import check_command_ran_without_error, to_flags
from flexmeasures.data.models.audit_log import AssetAuditLog, AuditLog
from flexmeasures.data.models.time_series import TimedBelief
from flexmeasures.cli.tests.utils import check_attribute_is_stored, get_click_commands
from flexmeasures.tests.utils import get_test_sensor
from flexmeasures.utils.secrets_utils import get_secret


def test_add_one_sensor_attribute(app, db, setup_markets):
    from flexmeasures.cli.data_edit import edit_attribute

    # Load sensor from database and count attributes
    sensor = get_test_sensor(db)
    n_attributes_before = len(sensor.attributes)

    cli_input = {
        "sensor": sensor.id,
        "attribute": "some new attribute",
        "float": 3,
    }
    runner = app.test_cli_runner()
    result = runner.invoke(edit_attribute, to_flags(cli_input))
    check_command_ran_without_error(result)
    assert "Success" in result.output, result.exception

    event = f"Updated sensor '{sensor.name}': {sensor.id}; Attr 'some new attribute' To 3.0 From None"
    assert db.session.execute(
        select(AssetAuditLog).filter_by(
            affected_asset_id=sensor.generic_asset_id,
            event=event,
            active_user_id=None,
            active_user_name=None,
        )
    ).scalar_one_or_none()

    # Reload sensor from database and count attributes
    sensor = get_test_sensor(db)
    n_attributes_after = len(sensor.attributes)

    assert n_attributes_after == n_attributes_before + 1
    check_attribute_is_stored(sensor, "some new attribute", 3)


def test_update_one_asset_attribute(app, db, setup_generic_assets):
    from flexmeasures.cli.data_edit import edit_attribute

    db.session.flush()
    asset = setup_generic_assets["test_battery"]
    cli_input = {
        "asset": asset.id,
        "attribute": "some-attribute",
        "str": "some-new-value",
    }

    runner = app.test_cli_runner()
    result = runner.invoke(edit_attribute, to_flags(cli_input))
    check_command_ran_without_error(result)
    assert "Success" in result.output, result.exception

    event = f"Updated asset '{asset.name}': {asset.id}; Attr 'some-attribute' To some-new-value From some-value"
    assert db.session.execute(
        select(AssetAuditLog).filter_by(
            affected_asset_id=asset.id,
            event=event,
            active_user_id=None,
            active_user_name=None,
        )
    ).scalar_one_or_none()
    check_attribute_is_stored(asset, "some-attribute", "some-new-value")


def test_update_one_account_attribute(app, db, setup_generic_assets):
    from flexmeasures.cli.data_edit import edit_attribute

    db.session.flush()
    account = setup_generic_assets["test_battery"].owner
    cli_input = {
        "account": account.id,
        "attribute": "some-attribute",
        "str": "some-new-value",
    }

    runner = app.test_cli_runner()
    result = runner.invoke(edit_attribute, to_flags(cli_input))
    check_command_ran_without_error(result)
    assert "Success" in result.output, result.exception

    event = f"Updated account '{account.name}': {account.id}; Attr 'some-attribute' To some-new-value From None"
    assert db.session.execute(
        select(AuditLog).filter_by(
            affected_account_id=account.id,
            event=event,
            active_user_id=None,
            active_user_name=None,
        )
    ).scalar_one_or_none()
    check_attribute_is_stored(account, "some-attribute", "some-new-value")


def test_edit_account_secret(app, db, setup_accounts):
    from flexmeasures.cli.data_edit import edit_secret

    app.config["FLEXMEASURES_SECRETS_ENCRYPTION_KEYS"] = {"1": "test-master-key"}
    account = setup_accounts["Prosumer"]
    cli_input = {
        "account": account.id,
        "secret": "platform.refresh_token",
        "value": "refresh-token-value",
        "metadata": '{"expires_at": "2026-06-11T12:00:00+00:00"}',
    }

    runner = app.test_cli_runner()
    result = runner.invoke(edit_secret, to_flags(cli_input))
    check_command_ran_without_error(result)
    assert "Success" in result.output, result.exception
    assert "refresh-token-value" not in result.output

    db.session.refresh(account)
    envelope = account.secrets["platform"]["refresh_token"]
    assert envelope["ciphertext"] != "refresh-token-value"
    assert envelope["expires_at"] == "2026-06-11T12:00:00+00:00"
    assert get_secret(account.secrets, "platform.refresh_token") == (
        "refresh-token-value"
    )


def test_edit_secret_accepts_naive_iso_expires_at_metadata(app, db, setup_accounts):
    from flexmeasures.cli.data_edit import edit_secret

    app.config["FLEXMEASURES_SECRETS_ENCRYPTION_KEYS"] = {"1": "test-master-key"}
    account = setup_accounts["Prosumer"]
    runner = app.test_cli_runner()

    result = runner.invoke(
        edit_secret,
        [
            "--account",
            str(account.id),
            "--secret",
            "platform.refresh_token",
            "--value",
            "refresh-token-value",
            "--metadata",
            '{"expires_at": "2026-06-11T12:00:00"}',
        ],
    )

    check_command_ran_without_error(result)
    db.session.refresh(account)
    assert account.secrets["platform"]["refresh_token"]["expires_at"] == (
        "2026-06-11T12:00:00"
    )


def test_edit_asset_secret(app, db, setup_generic_assets):
    from flexmeasures.cli.data_edit import edit_secret

    app.config["FLEXMEASURES_SECRETS_ENCRYPTION_KEYS"] = {"1": "test-master-key"}
    asset = setup_generic_assets["test_battery"]
    db.session.flush()
    cli_input = {
        "asset": asset.id,
        "secret": "platform.password",
        "value": "password-value",
    }

    runner = app.test_cli_runner()
    result = runner.invoke(edit_secret, to_flags(cli_input))
    check_command_ran_without_error(result)
    assert "Success" in result.output, result.exception
    assert "password-value" not in result.output

    db.session.refresh(asset)
    envelope = asset.secrets["platform"]["password"]
    assert envelope["ciphertext"] != "password-value"
    assert get_secret(asset.secrets, "platform.password") == "password-value"


def test_edit_secret_accepts_secret_path_with_dot_in_leaf(
    app, db, setup_generic_assets
):
    from flexmeasures.cli.data_edit import edit_secret

    app.config["FLEXMEASURES_SECRETS_ENCRYPTION_KEYS"] = {"1": "test-master-key"}
    asset = setup_generic_assets["test_battery"]
    db.session.flush()

    runner = app.test_cli_runner()
    result = runner.invoke(
        edit_secret,
        [
            "--asset",
            str(asset.id),
            "--secret-path",
            "platform",
            "--secret-path",
            "token.v2",
            "--value",
            "password-value",
        ],
    )

    check_command_ran_without_error(result)
    assert "password-value" not in result.output
    db.session.refresh(asset)
    assert get_secret(asset.secrets, ("platform", "token.v2")) == "password-value"


def test_edit_secret_rejects_account_and_asset(
    app, db, setup_accounts, setup_generic_assets
):
    from flexmeasures.cli.data_edit import edit_secret

    app.config["FLEXMEASURES_SECRETS_ENCRYPTION_KEYS"] = {"1": "test-master-key"}
    account = setup_accounts["Prosumer"]
    asset = setup_generic_assets["test_battery"]
    db.session.flush()
    cli_input = {
        "account": account.id,
        "asset": asset.id,
        "secret": "platform.password",
        "value": "password-value",
    }

    runner = app.test_cli_runner()
    with pytest.raises(ValueError, match="Pass exactly one of --account or --asset."):
        runner.invoke(edit_secret, to_flags(cli_input))


def test_edit_secret_rejects_invalid_iso_expires_at_metadata(app, db, setup_accounts):
    from flexmeasures.cli.data_edit import edit_secret

    app.config["FLEXMEASURES_SECRETS_ENCRYPTION_KEYS"] = {"1": "test-master-key"}
    account = setup_accounts["Prosumer"]
    runner = app.test_cli_runner()

    with pytest.raises(
        ValueError,
        match="Secret metadata field 'expires_at' must be a valid ISO datetime.",
    ):
        runner.invoke(
            edit_secret,
            [
                "--account",
                str(account.id),
                "--secret",
                "platform.refresh_token",
                "--value",
                "refresh-token-value",
                "--metadata",
                '{"expires_at": "not-a-datetime"}',
            ],
        )


def test_edit_secret_rejects_secret_and_secret_path_together(app, db, setup_accounts):
    from flexmeasures.cli.data_edit import edit_secret

    app.config["FLEXMEASURES_SECRETS_ENCRYPTION_KEYS"] = {"1": "test-master-key"}
    account = setup_accounts["Prosumer"]
    runner = app.test_cli_runner()

    with pytest.raises(
        ValueError, match="Pass either --secret or --secret-path, not both."
    ):
        runner.invoke(
            edit_secret,
            [
                "--account",
                str(account.id),
                "--secret",
                "platform.password",
                "--secret-path",
                "platform",
                "--value",
                "password-value",
            ],
        )


def test_edit_secret_rejects_more_than_two_secret_path_parts(app, db, setup_accounts):
    from flexmeasures.cli.data_edit import edit_secret

    app.config["FLEXMEASURES_SECRETS_ENCRYPTION_KEYS"] = {"1": "test-master-key"}
    account = setup_accounts["Prosumer"]
    runner = app.test_cli_runner()

    with pytest.raises(ValueError, match="Pass --secret-path at most twice."):
        runner.invoke(
            edit_secret,
            [
                "--account",
                str(account.id),
                "--secret-path",
                "platform",
                "--secret-path",
                "nested",
                "--secret-path",
                "token",
                "--value",
                "password-value",
            ],
        )


def test_edit_secret_rejects_missing_target(app):
    from flexmeasures.cli.data_edit import edit_secret

    app.config["FLEXMEASURES_SECRETS_ENCRYPTION_KEYS"] = {"1": "test-master-key"}
    cli_input = {
        "secret": "platform.password",
        "value": "password-value",
    }

    runner = app.test_cli_runner()
    with pytest.raises(ValueError, match="Pass exactly one of --account or --asset."):
        runner.invoke(edit_secret, to_flags(cli_input))


def test_edit_secret_help_includes_examples(app):
    from flexmeasures.cli.data_edit import edit_secret

    result = app.test_cli_runner().invoke(edit_secret, ["--help"])

    check_command_ran_without_error(result)
    assert "Examples:" in result.output
    assert "flexmeasures edit secret --account" in result.output
    assert "--secret-path platform --secret-path token.v2" in result.output


@pytest.mark.parametrize(
    "event_starts_after, event_ends_before, event_resolution",
    (
        ["", "", "PT30M"],
        # An integer is a number of minutes
        ["2021-03-28 15:00:00+00:00", "2021-03-28 16:00:00+00:00", "30"],
    ),
)
def test_resample_sensor_data(
    app,
    db,
    setup_beliefs,
    event_starts_after: str,
    event_ends_before: str,
    event_resolution: str,
):
    """Check resampling market data from hourly to 30 minute resolution and back."""

    from flexmeasures.cli.data_edit import resample_sensor_data

    sensor = get_test_sensor(db)
    event_starts_after = pd.Timestamp(event_starts_after)
    event_ends_before = pd.Timestamp(event_ends_before)
    beliefs_before = sensor.search_beliefs(
        most_recent_beliefs_only=False,
        event_starts_after=event_starts_after,
        event_ends_before=event_ends_before,
    )

    # Check whether fixtures have flushed
    assert sensor.id is not None

    # Check whether we have all desired beliefs
    query = select(TimedBelief).filter(TimedBelief.sensor_id == sensor.id)
    if not pd.isnull(event_starts_after):
        query = query.filter(TimedBelief.event_start >= event_starts_after)
    if not pd.isnull(event_ends_before):
        query = query.filter(
            TimedBelief.event_start + sensor.event_resolution <= event_ends_before
        )
    all_beliefs_for_given_sensor = db.session.scalars(query).all()
    pd.testing.assert_frame_equal(
        tb.BeliefsDataFrame(all_beliefs_for_given_sensor), beliefs_before
    )

    cli_input = {
        "sensor": sensor.id,
        "event-resolution": event_resolution,
    }
    runner = app.test_cli_runner()
    result = runner.invoke(
        resample_sensor_data, to_flags(cli_input) + ["--skip-integrity-check"]
    )

    # Check result for success
    assert "Successfully resampled" in result.output

    # Check that we now have twice as much data for this sensor
    sensor = get_test_sensor(db)
    beliefs_after = sensor.search_beliefs(
        most_recent_beliefs_only=False,
        event_starts_after=event_starts_after,
        event_ends_before=event_ends_before,
    )
    assert len(beliefs_after) == 2 * len(beliefs_before)

    # Checksum
    assert beliefs_after["event_value"].sum() == 2 * beliefs_before["event_value"].sum()

    assert db.session.scalars(
        select(AssetAuditLog).filter_by(
            affected_asset_id=sensor.generic_asset_id,
            event=f"Resampled sensor data for sensor '{sensor.name}': {sensor.id} to PT30M from PT1H",
            active_user_id=None,
            active_user_name=None,
        )
    ).all()

    # Resample back to original resolution (on behalf of the next test case)
    cli_input["event-resolution"] = "PT1H"
    result = runner.invoke(
        resample_sensor_data, to_flags(cli_input) + ["--skip-integrity-check"]
    )
    assert "Successfully resampled" in result.output


def test_cli_help(app):
    """Test that showing help does not throw an error."""
    from flexmeasures.cli import data_edit

    runner = app.test_cli_runner()
    for cmd in get_click_commands(data_edit):
        result = runner.invoke(cmd, ["--help"])
        check_command_ran_without_error(result)
        assert "Usage" in result.output


def test_transfer_ownership(app, db, add_asset_with_children, add_alternative_account):
    """
    Test that the parent and its children change their ownership from the old account
    to the new one.
    """

    from flexmeasures.cli.data_edit import transfer_ownership

    parent = add_asset_with_children["Supplier"]["parent"]
    old_account = parent.owner
    new_account = add_alternative_account

    # assert that the children belong to the same account as the parent
    for child in parent.child_assets:
        assert child.owner == old_account

    cli_input_params = {
        "asset": parent.id,
        "new_owner": new_account.id,
    }

    cli_input = to_flags(cli_input_params)

    runner = app.test_cli_runner()
    result = runner.invoke(transfer_ownership, cli_input)
    check_command_ran_without_error(result)

    # assert that the parent and its children now belong to the new account
    assert parent.owner == new_account
    for child in parent.child_assets:
        assert child.owner == new_account

    for child_asset in (parent, *parent.child_assets):
        event = f"Transferred ownership for asset '{child_asset.name}': {child_asset.id} from '{old_account.name}': {old_account.id} to '{new_account.name}': {new_account.id}"
        assert db.session.execute(
            select(AssetAuditLog).filter_by(
                affected_asset_id=child_asset.id,
                event=event,
                active_user_id=None,
                active_user_name=None,
            )
        ).scalar_one_or_none()


def _flat(output: str) -> str:
    """The CLI output with line breaks (from wrapping) turned into spaces."""
    return " ".join(output.split())


@pytest.mark.usefixtures("undo_new_rows")
@pytest.mark.parametrize(
    "child_account, parent_account, warns",
    [
        ("Supplier", "Prosumer", True),
        (None, "Prosumer", True),
        ("Prosumer", "Prosumer", False),
    ],
)
def test_transfer_parenthood_warns_about_a_parent_in_another_organisation(
    app,
    db,
    setup_accounts,
    setup_generic_asset_types,
    child_account,
    parent_account,
    warns,
):
    """Moving an asset under a parent of another organisation works from the CLI, with a warning."""
    from flexmeasures.cli.data_edit import transfer_parenthood
    from flexmeasures.data.models.generic_assets import GenericAsset

    asset_type = setup_generic_asset_types["battery"]
    parent = GenericAsset(
        name="new parent",
        generic_asset_type_id=asset_type.id,
        account_id=setup_accounts[parent_account].id,
    )
    child = GenericAsset(
        name="moving child",
        generic_asset_type_id=asset_type.id,
        account_id=setup_accounts[child_account].id if child_account else None,
    )
    db.session.add_all([parent, child])
    db.session.commit()

    runner = app.test_cli_runner()
    result = runner.invoke(
        transfer_parenthood,
        to_flags({"asset": child.id, "new_parent": parent.id}),
        input="y\n",  # the existing confirmation of a move between accounts
    )
    check_command_ran_without_error(result)
    assert child.parent_asset_id == parent.id
    warning = (
        f"gets parent 'new parent' (id {parent.id})"
        f" from {'another organisation, ' if child_account else 'organisation '}'Test Prosumer Account'"
    )
    assert (warning in _flat(result.output)) is warns
    assert ("Warning:" in result.output) is warns


@pytest.mark.usefixtures("undo_new_rows")
@pytest.mark.parametrize(
    "option, moving, new_parent",
    [
        ("asset", "site", "device"),
        ("asset", "site", "site"),
        ("old_parent", "site", "device"),  # moves the building below its own device
    ],
)
def test_transfer_parenthood_refuses_a_cycle(
    app, db, setup_generic_asset_types, option, moving, new_parent
):
    """An asset cannot get itself or one of its descendants as its parent, as the API refuses, too."""
    from flexmeasures.cli.data_edit import transfer_parenthood
    from flexmeasures.data.models.generic_assets import GenericAsset

    assets: dict[str, GenericAsset] = {}
    parent = None
    for name in ("site", "building", "device"):
        assets[name] = GenericAsset(
            name=f"cycle {name}",
            generic_asset_type_id=setup_generic_asset_types["battery"].id,
            parent_asset=parent,
        )
        db.session.add(assets[name])
        parent = assets[name]
    db.session.commit()

    result = app.test_cli_runner().invoke(
        transfer_parenthood,
        to_flags({option: assets[moving].id, "new_parent": assets[new_parent].id}),
        input="y\n",
    )
    assert result.exit_code == 1
    assert "itself or one of its descendants" in _flat(result.output)
    assert [a.parent_asset for a in assets.values()] == [
        None,
        assets["site"],
        assets["building"],
    ]


@pytest.mark.usefixtures("undo_new_rows")
@pytest.mark.parametrize(
    "parent_account, new_owner, warns",
    [("Prosumer", "Supplier", True), ("Prosumer", "Prosumer", False)],
)
def test_transfer_ownership_warns_about_a_parent_left_in_another_organisation(
    app, db, setup_accounts, setup_generic_asset_types, parent_account, new_owner, warns
):
    """Transferring an asset (and its children) away from its parent's organisation warns about the parent left behind."""
    from flexmeasures.cli.data_edit import transfer_ownership
    from flexmeasures.data.models.generic_assets import GenericAsset

    asset_type = setup_generic_asset_types["battery"]
    parent = GenericAsset(
        name="staying parent",
        generic_asset_type_id=asset_type.id,
        account_id=setup_accounts[parent_account].id,
    )
    db.session.add(parent)
    db.session.flush()
    child = GenericAsset(
        name="moving child",
        generic_asset_type_id=asset_type.id,
        account_id=setup_accounts["Dummy"].id,
        parent_asset_id=parent.id,
    )
    db.session.add(child)
    db.session.flush()
    grandchild = GenericAsset(
        name="moving grandchild",
        generic_asset_type_id=asset_type.id,
        account_id=setup_accounts["Dummy"].id,
        parent_asset_id=child.id,
    )
    db.session.add(grandchild)
    db.session.commit()

    runner = app.test_cli_runner()
    result = runner.invoke(
        transfer_ownership,
        to_flags({"asset": child.id, "new_owner": setup_accounts[new_owner].id}),
    )
    check_command_ran_without_error(result)
    assert child.account_id == grandchild.account_id == setup_accounts[new_owner].id
    warning = (
        f"Warning: asset 'moving child' (id {child.id}) of organisation 'Test Supplier Account'"
        f" (id {setup_accounts['Supplier'].id}) gets parent 'staying parent' (id {parent.id})"
        f" from another organisation, 'Test Prosumer Account' (id {setup_accounts['Prosumer'].id})."
    )
    assert (warning in _flat(result.output)) is warns
    # only the asset itself gets a warning, not the grandchild, whose parent moves along
    assert result.output.count("Warning:") == (1 if warns else 0)
