"""Registering a connector, handing out a new installation code and revoking it, from the command line."""

import re

from flexmeasures.data.models.connector_registrations import ConnectorRegistration
from flexmeasures.data.models.generic_assets import GenericAsset
from flexmeasures.data.models.user import Plan
from flexmeasures.data.services import connector_pairing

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


def test_transferring_an_asset_hands_over_its_connectors(
    app, fresh_db, setup_accounts_fresh_db, setup_generic_asset_types_fresh_db
):
    runner = app.test_cli_runner()
    old, new = (setup_accounts_fresh_db[name] for name in ("Prosumer", "Supplier"))
    asset_type = setup_generic_asset_types_fresh_db["battery"]
    site = GenericAsset(name="Site", owner=old, generic_asset_type=asset_type)
    home = GenericAsset(
        name="Home", owner=old, generic_asset_type=asset_type, parent_asset=site
    )
    device = GenericAsset(
        name="Device", owner=old, generic_asset_type=asset_type, parent_asset=home
    )
    other = GenericAsset(name="Other", owner=new, generic_asset_type=asset_type)
    fresh_db.session.add_all([site, home, device, other])
    fresh_db.session.commit()
    connector, _ = connector_pairing.create_registration("CEM", home)
    connector_pairing.create_registration("cem", other)
    fresh_db.session.commit()

    def transfer(asset, account) -> str:
        result = runner.invoke(
            args=["edit", "transfer-ownership"]
            + ["--asset", str(asset.id), "--new-owner", str(account.id)]
        )
        assert result.exit_code == 0, result.output
        return " ".join(result.output.split())

    assert "Connector" not in transfer(site, old)
    assert connector.installation_key is not None
    # A device which leaves without the connector's asset cannot be reached anymore.
    assert "Connector 'CEM' stays with asset" in transfer(device, new)
    assert connector.account == old
    assert "moves along and keeps running" in transfer(site, new)
    assert connector.account == new
    # The new owner has a connector of that name already.
    assert connector.name == "CEM (2)"
    # The old owner may still have the code.
    assert connector.installation_key is None
    assert connector.installation_lookup is None


def test_no_transfer_if_the_connector_does_not_fit_in_the_plan(
    app, fresh_db, setup_accounts_fresh_db, setup_generic_asset_types_fresh_db
):
    """Rather than leaving the connector behind, which would interrupt what it does."""
    old, new = (setup_accounts_fresh_db[name] for name in ("Prosumer", "Supplier"))
    home = GenericAsset(
        name="Home",
        owner=old,
        generic_asset_type=setup_generic_asset_types_fresh_db["battery"],
    )
    fresh_db.session.add(home)
    fresh_db.session.commit()
    connector, _ = connector_pairing.create_registration("CEM", home)
    connector.user = connector_pairing._create_connector_user(connector)
    new.plan = Plan(name="Tiny", max_users=0)
    fresh_db.session.commit()
    result = app.test_cli_runner().invoke(
        args=["edit", "transfer-ownership"]
        + ["--asset", str(home.id), "--new-owner", str(new.id)]
    )
    assert result.exit_code != 0
    assert "This organisation's plan allows no active users" in result.output
    fresh_db.session.rollback()
    assert home.owner == connector.account == connector.user.account == old
