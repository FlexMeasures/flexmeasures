"""Registering a connector, handing out a new installation code and revoking it, from the command line."""

import re

from flexmeasures.data.models.connector_registrations import ConnectorRegistration
from flexmeasures.data.models.generic_assets import GenericAsset

CODE = re.compile(r"Installation code: (FMC-[0-9A-Z-]+)")


def test_register_recode_and_revoke_a_connector(
    app, fresh_db, setup_accounts_fresh_db, setup_generic_asset_types_fresh_db
):
    runner = app.test_cli_runner()
    account = setup_accounts_fresh_db["Prosumer"]
    asset = GenericAsset(
        name="Home",
        owner=account,
        generic_asset_type=setup_generic_asset_types_fresh_db["battery"],
    )
    fresh_db.session.add(asset)
    fresh_db.session.commit()
    result = runner.invoke(
        args=["add", "connector", "--name", "Home CEM", "--asset", str(asset.id)]
    )
    assert result.exit_code == 0, result.output
    first = CODE.search(result.output).group(1)
    registration = fresh_db.session.execute(
        fresh_db.select(ConnectorRegistration).filter_by(name="Home CEM")
    ).scalar_one()
    assert registration.account == account
    assert registration.asset == asset
    slug = registration.slug
    assert slug in result.output
    assert first not in str(registration.installation_key)

    result = runner.invoke(
        args=["add", "connector", "--name", "home cem", "--asset", str(asset.id)]
    )
    assert result.exit_code != 0
    assert "already has a connector" in result.output

    result = runner.invoke(
        args=[
            "add",
            "connector-installation-code",
            "--connector",
            slug,
            "--code-ttl",
            "5",
        ]
    )
    assert result.exit_code == 0, result.output
    assert CODE.search(result.output).group(1) != first

    result = runner.invoke(args=["delete", "connector", "--connector", slug])
    assert result.exit_code == 0, result.output
    fresh_db.session.refresh(registration)
    assert registration.status == "revoked"
    assert registration.installation_key is None
    assert (
        runner.invoke(args=["delete", "connector", "--connector", slug]).exit_code != 0
    )
