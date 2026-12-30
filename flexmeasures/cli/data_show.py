"""
CLI commands for listing database contents and classes
"""

from __future__ import annotations

from datetime import datetime, timedelta

import click
from flask import current_app as app
from flask.cli import with_appcontext
from tabulate import tabulate
from humanize import naturaldelta, naturaltime
import pandas as pd
import uniplot
import vl_convert as vlc
from string import Template
import json
from sqlalchemy import select, func
from sqlalchemy.orm import joinedload, selectinload

from flexmeasures.data import db
from flexmeasures.data.models.user import Account, AccountRole, Plan, User, Role
from flexmeasures.data.models.automations import Automation
from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType
from flexmeasures.data.models.time_series import Sensor, TimedBelief
from flexmeasures.data.schemas.generic_assets import (
    GenericAssetIdField,
    SensorsToShowSchema,
)
from flexmeasures.data.schemas.automations import AutomationIdField
from flexmeasures.data.schemas.sensors import SensorIdField
from flexmeasures.data.schemas.account import AccountIdField
from flexmeasures.data.schemas.sources import DataSourceIdField
from flexmeasures.data.schemas.times import (
    AwareDateTimeField,
    DurationField,
    ResolutionField,
    TimezoneField,
)
from flexmeasures.data.services.automations import (
    AutomationSensorsUnknown,
    describe_cronstr,
    describe_retry_settings,
    get_automations_waiting_for,
    resolve_automation_sensors,
)
from flexmeasures.data.services.time_series import simplify_index
from flexmeasures.utils.time_utils import (
    determine_minimum_resampling_resolution,
    naive_utc_from,
    server_now,
    typical_length,
)
from flexmeasures.cli.utils import (
    LoggedClickExceptionGroup,
    MsgStyle,
    validate_unique,
    tabulate_account_assets,
)
from flexmeasures.utils.coding_utils import delete_key_recursive
from flexmeasures.utils.flexmeasures_inflection import join_words_into_a_list
from flexmeasures.cli.utils import (
    DeprecatedOptionsCommand,
    DeprecatedOption,
    get_sensor_aliases,
)


@click.group("show", cls=LoggedClickExceptionGroup)
def fm_show_data():
    """FlexMeasures: Show data."""


@fm_show_data.command("accounts")
@with_appcontext
def list_accounts():
    """
    List all accounts on this FlexMeasures instance.
    """
    accounts = db.session.scalars(select(Account).order_by(Account.name)).all()
    if not accounts:
        click.secho("No accounts created yet.", **MsgStyle.WARN)
        raise click.Abort()
    click.echo("All accounts on this FlexMeasures instance:\n ")
    account_data = [
        (
            account.id,
            account.name,
            db.session.scalar(
                select(func.count())
                .select_from(GenericAsset)
                .filter_by(account_id=account.id)
            ),
        )
        for account in accounts
    ]
    click.echo(tabulate(account_data, headers=["ID", "Name", "Assets"]))


@fm_show_data.command("plans")
@with_appcontext
def list_plans():
    """
    List all plans on this FlexMeasures instance, with their limits and quotas.
    """
    plans = db.session.scalars(select(Plan).order_by(Plan.name)).all()
    if not plans:
        click.secho("No plans created yet.", **MsgStyle.WARN)
        raise click.Abort()
    click.echo("All plans on this FlexMeasures instance:\n ")
    plan_data = [
        (
            plan.id,
            plan.name,
            plan.default_rate_limit,
            plan.trigger_rate_limit,
            plan.max_users,
            plan.max_assets,
            plan.max_clients,
            "yes" if plan.legacy else "no",
        )
        for plan in plans
    ]
    click.echo(
        tabulate(
            plan_data,
            headers=[
                "ID",
                "Name",
                "Default rate limit",
                "Trigger rate limit",
                "Max active users",
                "Max assets",
                "Max clients",
                "Legacy",
            ],
        )
    )
    click.echo(
        "\nAn empty rate limit uses the server-wide setting; an empty quota means unlimited."
        "\nA legacy plan keeps applying to the accounts already on it, but is no longer offered when assigning a plan."
    )


@fm_show_data.command("roles")
@with_appcontext
def list_roles():
    """
    Show available account and user roles
    """
    account_roles = db.session.scalars(
        select(AccountRole).order_by(AccountRole.name)
    ).all()
    if not account_roles:
        click.secho("No account roles created yet.", **MsgStyle.WARN)
        raise click.Abort()
    click.echo("Account roles:\n")
    click.echo(
        tabulate(
            [(r.id, r.name, r.description) for r in account_roles],
            headers=["ID", "Name", "Description"],
        )
    )
    click.echo()
    user_roles = db.session.scalars(select(Role).order_by(Role.name)).all()
    if not user_roles:
        click.secho("No user roles created yet, not even admin.", **MsgStyle.WARN)
        raise click.Abort()
    click.echo("User roles:\n")
    click.echo(
        tabulate(
            [(r.id, r.name, r.description) for r in user_roles],
            headers=["ID", "Name", "Description"],
        )
    )


@fm_show_data.command("account")
@with_appcontext
@click.option("--id", "account", type=AccountIdField(), required=True)
def show_account(account):
    """
    Show information about an account, including users and assets.
    """
    click.echo(f"========{len(account.name) * '='}========")
    click.echo(f"Account {account.name} (ID: {account.id})")
    click.echo(f"========{len(account.name) * '='}========\n")

    if account.account_roles:
        click.echo(
            f"Account role(s): {','.join([role.name for role in account.account_roles])}"
        )
    else:
        click.secho("Account has no roles.", **MsgStyle.WARN)
    click.echo()

    plan = account.plan
    plan_name = (
        f"{plan.name}{' (legacy)' if plan.legacy else ''}"
        if plan is not None
        else "No plan (server defaults apply)"
    )
    click.echo(f"Plan: {plan_name}")
    click.echo("------")
    click.echo(
        "Default API rate limit: "
        + (
            plan.default_rate_limit
            if plan is not None and plan.default_rate_limit is not None
            else app.config["FLEXMEASURES_API_DEFAULT_RATE_LIMIT"]
        )
    )
    click.echo(
        "Trigger rate limit: "
        + (
            plan.trigger_rate_limit
            if plan is not None and plan.trigger_rate_limit is not None
            else app.config["FLEXMEASURES_API_TRIGGER_RATE_LIMIT"]
        )
    )
    click.echo()

    users = db.session.scalars(
        select(User).filter_by(account_id=account.id).order_by(User.username)
    ).all()
    if not users:
        click.secho("No users in account ...", **MsgStyle.WARN)
    else:
        click.echo("All users:\n ")
        # Logins are stored as naive UTC times, which naturaltime would otherwise compare to the time of the operating system
        now = naive_utc_from(server_now())
        user_data = [
            (
                user.id,
                user.username,
                user.email,
                naturaltime(user.last_login_at, when=now),
                naturaltime(user.last_seen_at, when=now),
                ",".join([role.name for role in user.roles]),
            )
            for user in users
        ]
        click.echo(
            tabulate(
                user_data,
                headers=["ID", "Name", "Email", "Last Login", "Last Seen", "Roles"],
            )
        )

    click.echo()
    assets = db.session.scalars(
        select(GenericAsset)
        .filter_by(account_id=account.id)
        .order_by(GenericAsset.name)
    ).all()
    if not assets:
        click.secho("No assets in account ...", **MsgStyle.WARN)
    else:
        click.echo("All assets:\n ")
        tabulate_account_assets(assets)


@fm_show_data.command("users")
@with_appcontext
@click.option(
    "--role",
    "role_name",
    required=False,
    help="Only list users with this user role, e.g. account-admin. See `flexmeasures show roles` for the roles to choose from.",
)
@click.option(
    "--include-inactive",
    is_flag=True,
    help="Also list users who were deactivated.",
)
@click.option(
    "--to-file",
    "filepath",
    required=False,
    type=str,
    help="Set a filepath to store the list as a CSV file.",
)
def list_users(
    role_name: str | None = None,
    include_inactive: bool = False,
    filepath: str | None = None,
):
    """
    List users with their contact details, and optionally, save the list to a CSV file.

    Saving the account admins regularly gives you a list of contacts for when the platform is down:

        flexmeasures show users --role account-admin --to-file contacts.csv

    If there are no users to list, the command fails and leaves an existing file as it was.
    """
    query = (
        select(User)
        .options(joinedload(User.account), selectinload(User.flexmeasures_roles))
        .order_by(User.username)
    )
    if role_name is not None:
        role = db.session.scalar(select(Role).filter_by(name=role_name))
        if role is None:
            click.secho(f"No user role '{role_name}' exists.", **MsgStyle.ERROR)
            raise click.Abort()
        query = query.where(User.flexmeasures_roles.any(Role.id == role.id))
    if not include_inactive:
        query = query.where(User.active.is_(True))
    users = db.session.scalars(query).all()
    if not users:
        click.secho("No users found.", **MsgStyle.WARN)
        raise click.Abort()

    headers = ["ID", "Name", "Email", "Account", "Roles"]
    user_data = [
        (
            user.id,
            user.username,
            user.email,
            user.account.name,
            ",".join(role.name for role in user.flexmeasures_roles),
        )
        for user in users
    ]
    click.echo(tabulate(user_data, headers=headers))
    if filepath is not None:
        pd.DataFrame(user_data, columns=headers).to_csv(filepath, index=False)
        click.secho("Data saved to file.", **MsgStyle.SUCCESS)


@fm_show_data.command("assets")
@with_appcontext
@click.option("--account", "account", type=AccountIdField(), required=False)
def show_account_assets(account: Account | None = None):
    """
    Show all the assets for a given account if account id is provided
    Show only public assets if account id is not provided
    """

    if account:
        click.echo(f"========{len(account.name) * '='}========")
        click.echo(f"Account {account.name} (ID: {account.id})")
        click.echo(f"========{len(account.name) * '='}========\n")
        assets = db.session.scalars(
            select(GenericAsset)
            .filter_by(account_id=account.id)
            .order_by(GenericAsset.name)
        ).all()
    else:
        click.echo(f"========{18 * '='}========")
        click.echo("Public Assets")
        click.echo(f"========{18 * '='}========\n")
        assets = db.session.scalars(
            select(GenericAsset).filter_by(account_id=None).order_by(GenericAsset.name)
        ).all()
    if not assets:
        click.secho("No assets in account ...", **MsgStyle.WARN)
    else:
        click.echo("All assets:\n ")
        tabulate_account_assets(assets)


@fm_show_data.command("asset-types")
@with_appcontext
def list_asset_types():
    """
    Show available asset types
    """
    asset_types = db.session.scalars(
        select(GenericAssetType).order_by(GenericAssetType.name)
    ).all()
    if not asset_types:
        click.secho("No asset types created yet.", **MsgStyle.WARN)
        raise click.Abort()
    click.echo(
        tabulate(
            [(t.id, t.name, t.description) for t in asset_types],
            headers=["ID", "Name", "Description"],
        )
    )


@fm_show_data.command("asset")
@with_appcontext
@click.option("--id", "asset", type=GenericAssetIdField(), required=True)
def show_generic_asset(asset):
    """
    Show asset info and list sensors
    """
    separator_num = 18 if asset.parent_asset is not None else 8
    click.echo(f"======{len(asset.name) * '='}{separator_num * '='}")
    click.echo(f"Asset {asset.name} (ID: {asset.id})")
    if asset.parent_asset is not None:
        click.echo(
            f"Child of asset {asset.parent_asset.name} (ID: {asset.parent_asset.id})"
        )
    click.echo(f"======{len(asset.name) * '='}{separator_num * '='}\n")

    if asset.sensors_to_show is None:
        formatted_sensors_to_show = "Not set (graphs are suggested)"
    else:
        formatted_sensors_to_show = _format_sensors_to_show(
            SensorsToShowSchema().deserialize(asset.sensors_to_show)
        )
    asset_data = [
        (
            asset.generic_asset_type.name,
            asset.location,
            formatted_sensors_to_show,
            "".join([f"{k}: {v}\n" for k, v in asset.attributes.items()]),
            asset.external_id,
        )
    ]
    click.echo(
        tabulate(
            asset_data,
            headers=[
                "Type",
                "Location",
                "Sensors to show",
                "Attributes",
                "External ID",
            ],
        )
    )

    flex_config = [
        (
            "".join([f"{k}: {v}\n" for k, v in asset.flex_context.items()]),
            "".join([f"{k}: {v}\n" for k, v in asset.flex_model.items()]),
        )
    ]
    click.echo(
        tabulate(
            flex_config,
            headers=[
                "Flex-Context",
                "Flex-Model",
            ],
        )
    )

    child_asset_data = [
        (
            child.id,
            child.name,
            child.generic_asset_type.name,
        )
        for child in asset.child_assets
    ]
    click.echo()
    click.echo(f"======{len(asset.name) * '='}===================")
    click.echo(f"Child assets of {asset.name} (ID: {asset.id})")
    click.echo(f"======{len(asset.name) * '='}===================\n")
    if child_asset_data:
        click.echo(tabulate(child_asset_data, headers=["ID", "Name", "Type"]))
    else:
        click.secho("No child assets ...", **MsgStyle.WARN)

    click.echo()
    sensors = db.session.scalars(
        select(Sensor).filter_by(generic_asset_id=asset.id).order_by(Sensor.name)
    ).all()
    if not sensors:
        click.secho("No sensors in asset ...", **MsgStyle.WARN)
        raise click.Abort()

    click.echo("All sensors in asset:\n ")
    sensor_data = [
        (
            sensor.id,
            sensor.name,
            sensor.unit,
            naturaldelta(typical_length(sensor.event_resolution)),
            sensor.timezone,
            "".join([f"{k}: {v}\n" for k, v in sensor.attributes.items()]),
        )
        for sensor in sensors
    ]
    click.echo(
        tabulate(
            sensor_data,
            headers=["ID", "Name", "Unit", "Resolution", "Timezone", "Attributes"],
        )
    )


def _format_sensors_to_show(standardized_sensors_to_show: list[dict]) -> str:
    formatted_graphs = []
    for graph in standardized_sensors_to_show:
        if not isinstance(graph, dict):
            formatted_graphs.append(f"{graph} \n")
            continue
        title = graph.get("title") or "No Title"
        formatted_plots = [_format_sensor_plot(plot) for plot in graph.get("plots", [])]
        if not formatted_plots:
            formatted_plots = ["[]"]
        formatted_graphs.append(f"{title}: {', '.join(formatted_plots)} \n")
    return "".join(formatted_graphs)


def _format_sensor_plot(plot: dict) -> str:
    if not isinstance(plot, dict):
        return str(plot)
    if "sensor" in plot:
        return str(plot["sensor"])
    if "sensors" in plot:
        return str(plot["sensors"])
    if "asset" in plot:
        asset_text = f"asset={plot['asset']}"
        reference_keys = [
            f"{key}={plot[key]}"
            for key in ("flex-model", "flex-context")
            if key in plot
        ]
        return (
            f"{asset_text} ({', '.join(reference_keys)})"
            if reference_keys
            else asset_text
        )
    return str(plot)


@fm_show_data.command("automations")
@with_appcontext
@click.option(
    "--id",
    "automation",
    required=False,
    type=AutomationIdField(),
    help="ID of a single automation, to show that automation in more detail.",
)
@click.option(
    "--asset", type=GenericAssetIdField(), help="Only show automations on this asset."
)
@click.option(
    "--as-json",
    is_flag=True,
    help="Include stored configuration and parameters as JSON.",
)
def list_automations(
    automation: Automation | None = None,
    asset: GenericAsset | None = None,
    as_json: bool = False,
):
    """
    Show automations, or one automation in detail.

    Without --id, all automations are listed, including inactive ones.
    Their IDs are the ones to pass to `flexmeasures edit automation`, `flexmeasures delete automation` and `flexmeasures jobs run-automation`.
    """
    from flexmeasures.data.automations import get_automation_types
    from flexmeasures.data.schemas.automations import AutomationSchema

    if automation is not None and asset is not None:
        raise click.UsageError("--id and --asset cannot be combined.")
    handlers = get_automation_types()
    if automation is not None and not as_json:
        _show_automation(automation)
        return

    query = (
        select(Automation)
        .options(selectinload(Automation.asset))
        .order_by(Automation.asset_id, Automation.id)
    )
    if automation is not None:
        query = query.filter_by(id=automation.id)
    elif asset is not None:
        query = query.filter_by(asset_id=asset.id)
    automations = db.session.scalars(query).all()
    if as_json:
        records = []
        for item in automations:
            record = AutomationSchema().dump(item)
            record["available"] = item.type in handlers
            record["parameters"] = item.parameters
            generator = item.generator
            record["source"] = (
                {
                    "id": item.generator_id,
                    "model": generator.model,
                    "version": generator.version,
                    "config": generator.attributes.get("data_generator", {}).get(
                        "config", {}
                    ),
                }
                if generator is not None
                else None
            )
            records.append(record)
        click.echo(
            json.dumps(records[0] if automation is not None else records, indent=2)
        )
        return
    if not automations:
        click.secho(
            "No automations created yet. Create one with `flexmeasures add automation`.",
            **MsgStyle.WARN,
        )
        return

    click.echo("All automations:\n")
    click.echo(
        tabulate(
            [
                (
                    automation.id,
                    f"{automation.asset.name} (ID: {automation.asset_id})",
                    automation.name,
                    (
                        automation.type
                        if automation.type in handlers
                        else f"{automation.type} (plugin unavailable)"
                    ),
                    "yes" if automation.active else "no",
                    "yes" if automation.critical else "no",
                    "yes" if automation.monitored else "no",
                    automation.cronstr,
                    automation.timezone,
                    _runs_as(automation),
                    _status(automation),
                )
                for automation in automations
            ],
            headers=[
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
            ],
        )
    )


def _runs_as(automation: Automation) -> str:
    """Name the user whose access every run of the automation checks."""
    from flexmeasures.data.services.automations import describe_run_user

    if automation.execution_user_id is None:
        # Set up through the CLI, which is trusted, so its runs check nobody's access.
        return "nobody (CLI)"
    return describe_run_user(automation.execution_user_id)


def _status(automation: Automation, with_message: bool = False) -> str:
    """Say whether the automation's runs can start and work, as stored on it, and if not, why not."""
    status = automation.status
    if automation.status_reason is not None:
        status += f" ({automation.status_reason})"
    if with_message and automation.status_message is not None:
        status += f": {automation.status_message}"
    return status


def _show_automation(automation: Automation):
    """Show one automation in detail, including the automations it waits for and that wait for it, and the sensors it reads and writes."""
    title = f"Automation {automation.id}: {automation.name}"
    click.echo("=" * len(title))
    click.echo(title)
    click.echo("=" * len(title) + "\n")

    generator = automation.generator
    click.echo(
        tabulate(
            [
                ("Asset", f"{automation.asset.name} (ID: {automation.asset_id})"),
                ("Type", automation.type),
                ("Active", "yes" if automation.active else "no"),
                ("Critical", "yes" if automation.critical else "no"),
                ("Monitored", "yes" if automation.monitored else "no"),
                *zip(
                    ("Dispatch retries", "Job retries"),
                    describe_retry_settings(automation),
                ),
                (
                    "Recurrence",
                    f"{automation.cronstr} ({describe_cronstr(automation.cronstr)})",
                ),
                ("Timezone", automation.timezone),
                ("Runs as", _runs_as(automation)),
                ("Status", _status(automation, with_message=True)),
                ("Created at", automation.created_at.isoformat()),
                ("Cursor", automation.cursor.isoformat()),
                (
                    "Generator",
                    (
                        f"{generator.name} (ID: {generator.id}, model: {generator.model})"
                        if generator is not None
                        else "none"
                    ),
                ),
                ("Parameters", json.dumps(automation.parameters, indent=4)),
                (
                    "Waits for",
                    # Their recurrence says which of their runs this automation's runs wait for.
                    "\n".join(
                        f"{dependency.upstream.name} (ID: {dependency.upstream_id}, {dependency.upstream.cronstr} in {dependency.upstream.timezone})"
                        + (", also when it fails" if dependency.allow_failure else "")
                        for dependency in automation.dependencies
                    )
                    or "none",
                ),
                (
                    "Waited for by",
                    "\n".join(
                        f"{waiting.name} (ID: {waiting.id})"
                        for waiting in get_automations_waiting_for(automation)
                    )
                    or "none",
                ),
            ],
            headers=["Field", "Value"],
        )
    )
    click.echo(
        "\nThe cursor is the most recent scheduled run this automation committed to; runs at or before it are never queued again."
    )
    click.echo(
        "It advances just before queueing, so it does not tell you that the run itself succeeded."
    )

    try:
        sensors = resolve_automation_sensors(automation)
    except AutomationSensorsUnknown as e:
        # One automation whose sensors no longer resolve should still show its other details,
        # which are often exactly what is needed to work out why they do not.
        # A schedule automation's message names its asset rather than itself, so name the automation here,
        # as an asset may carry several of them.
        click.secho(
            f"\nAutomation {automation.id} ('{automation.name}'): {e}", **MsgStyle.WARN
        )
        return
    for role, header in (
        ("input_sensors", "Sensors it reads"),
        ("output_sensors", "Sensors it writes"),
    ):
        click.echo(f"\n{header}:\n")
        if not sensors[role]:
            click.echo("  (no sensors)")
            continue
        click.echo(
            tabulate(
                [
                    (
                        sensor.id,
                        sensor.name,
                        sensor.unit,
                        f"{sensor.generic_asset.name} (ID: {sensor.generic_asset.id})",
                    )
                    for sensor in sorted(sensors[role], key=lambda sensor: sensor.id)
                ],
                headers=["ID", "Name", "Unit", "Asset"],
            )
        )


@fm_show_data.command("data-sources")
@with_appcontext
@click.option(
    "--id",
    "source",
    required=False,
    type=DataSourceIdField(),
    help="ID of data source.",
)
@click.option(
    "--show-attributes",
    "show_attributes",
    type=bool,
    help="Whether to show the attributes of the DataSource.",
    is_flag=True,
)
@click.option(
    "--show-sensors",
    "show_sensors",
    type=bool,
    help="Whether to list the sensors which hold data recorded by the DataSource. Requires --id.",
    is_flag=True,
)
def list_data_sources(
    source: DataSource | None = None,
    show_attributes: bool = False,
    show_sensors: bool = False,
):
    """
    Show available data sources
    """
    if show_sensors and source is None:
        # Looking up the sensors of a source queries the (potentially huge) timed_belief table,
        # so we only do it for the single source the user asked about.
        raise click.UsageError("--show-sensors requires --id.")

    if source is None:
        sources = db.session.scalars(
            select(DataSource)
            .order_by(DataSource.type)
            .order_by(DataSource.name)
            .order_by(DataSource.model)
            .order_by(DataSource.version)
        ).all()
    else:
        sources = [source]

    if not sources:
        click.secho("No data sources created yet.", **MsgStyle.WARN)
        raise click.Abort()

    headers = ["ID", "Name", "Account ID", "User ID", "Model", "Version"]

    if show_attributes:
        headers.append("Attributes")

    rows = dict()

    for source in sources:
        row = [
            source.id,
            source.name,
            source.account_id,
            source.user_id,
            source.model,
            source.version,
        ]
        if show_attributes:
            row.append(json.dumps(source.attributes, indent=4))

        if source.type not in rows:
            rows[source.type] = [row]
        else:
            rows[source.type].append(row)

    for ds_type, row in rows.items():
        click.echo(f"type: {ds_type}")
        click.echo("=" * len(ds_type))
        click.echo(tabulate(row, headers=headers))
        click.echo("\n")

    if show_sensors:
        # At this point we know there is exactly one source, as --show-sensors requires --id.
        _list_sensors_of_source(sources[0])


def _list_sensors_of_source(source: DataSource):
    """List the sensors which hold data recorded by the given data source."""
    sensors = sorted(source.sensors, key=lambda sensor: sensor.id)
    if not sensors:
        click.secho(
            f"No sensors hold data recorded by data source {source.id}.",
            **MsgStyle.WARN,
        )
        return

    click.echo(f"Sensors with data from data source {source.id}:\n")
    click.echo(
        tabulate(
            [
                [
                    sensor.id,
                    sensor.name,
                    sensor.unit,
                    f"{sensor.generic_asset.name} (ID: {sensor.generic_asset.id})",
                ]
                for sensor in sensors
            ],
            headers=["ID", "Name", "Unit", "Asset"],
        )
    )


@fm_show_data.command("chart")
@with_appcontext
@click.option(
    "--sensor",
    "sensors",
    required=False,
    multiple=True,
    type=SensorIdField(),
    help="ID of sensor(s). This argument can be given multiple times.",
)
@click.option(
    "--asset",
    "assets",
    required=False,
    multiple=True,
    type=GenericAssetIdField(),
    help="ID of asset(s). This argument can be given multiple times.",
)
@click.option(
    "--start",
    "start",
    type=AwareDateTimeField(),
    required=True,
    help="Plot starting at this datetime. Follow up with a timezone-aware datetime in ISO 6801 format.",
)
@click.option(
    "--end",
    "end",
    type=AwareDateTimeField(),
    required=True,
    help="Plot ending at this datetime. Follow up with a timezone-aware datetime in ISO 6801 format.",
)
@click.option(
    "--belief-time",
    "belief_time",
    type=AwareDateTimeField(),
    required=False,
    help="Time at which beliefs had been known. Follow up with a timezone-aware datetime in ISO 6801 format.",
)
@click.option(
    "--height",
    "height",
    required=False,
    type=int,
    default=200,
    help="Height of the image in pixels..",
)
@click.option(
    "--width",
    "width",
    required=False,
    type=int,
    default=500,
    help="Width of the image in pixels.",
)
@click.option(
    "--filename",
    "filename_template",
    required=False,
    type=str,
    default="chart-$now.png",
    help="Output filename template. You can use the following placeholders with a dollar sign ($): "
    "$now (current timestamp), $id (sensor or asset ID), and $entity_type ('asset' or 'sensor'). "
    "Example: 'chart_$entity_type_$id_$now.png' → 'chart_asset_1_2023-08-24T14:47:08.png'. "
    "Note: you may need to escape the dollar sign (\\$) in your terminal.",
)
@click.option(
    "--resolution",
    "resolution",
    type=ResolutionField(),
    required=False,
    help="Resolution of the data in ISO 8601 format. If not set, defaults to the minimum resolution of the sensor data. Note: 'P1D' stands for calendar days, and 'PT24H' for fixed periods of 24 hours.",
)
@click.option(
    "--combine-legend",
    "combine_legend",
    type=bool,
    default=False,
    required=False,
    is_flag=True,
    help="If True, then legend will be combined and put in the bottom of all charts, otherwise each chart for an asset can have a separate legend. Default value is False.",
)
def chart(
    sensors: list[Sensor] | None = None,
    assets: list[GenericAsset] | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    belief_time: datetime | None = None,
    height: int | None = None,
    width: int | None = None,
    filename_template: str | None = None,
    resolution: timedelta | None = None,
    combine_legend: bool = False,
):
    """
    Export sensor or asset charts in PNG or SVG formats. For example:

        flexmeasures show chart --start 2023-08-15T00:00:00+02:00 --end 2023-08-16T00:00:00+02:00 --asset 1 --sensor 3 --resolution P1D
    """

    datetime_format = "%Y-%m-%dT%H:%M:%S"

    if sensors is None and assets is None:
        click.secho(
            "No sensor or asset IDs provided. Please, try passing them using the options `--asset` or `--sensor`.",
            **MsgStyle.ERROR,
        )
        raise click.Abort()

    if sensors is None:
        sensors = []
    if assets is None:
        assets = []

    for entity in sensors + assets:
        entity_type = "sensor"

        if isinstance(entity, GenericAsset):
            entity_type = "asset"

        belief_time_str = ""

        if belief_time is not None:
            belief_time_str = belief_time.strftime(datetime_format)

        template = Template(str(filename_template))
        filename = template.safe_substitute(
            id=entity.id,
            entity_type=entity_type,
            now=server_now().strftime(datetime_format),
            start=start.strftime(datetime_format),
            end=end.strftime(datetime_format),
            belief_time=belief_time_str,
        )
        click.echo(f"Generating a chart for `{entity}`...")

        # need to fetch the entities as they get detached
        # and we get the (in)famous detached instance error.
        if entity_type == "asset":
            entity = db.session.get(GenericAsset, entity.id)
        else:
            entity = db.session.get(Sensor, entity.id)

        chart_description = entity.chart(
            event_starts_after=start,
            event_ends_before=end,
            beliefs_before=belief_time,
            include_data=True,
            resolution=resolution,
            combine_legend=combine_legend,
        )

        # remove formatType as it relies on a custom JavaScript function
        chart_description = delete_key_recursive(chart_description, "formatType")

        # set width and height
        chart_description["width"] = width
        chart_description["height"] = height

        png_data = vlc.vegalite_to_png(vl_spec=chart_description, scale=2)

        with open(filename, "wb") as f:
            f.write(png_data)

        click.secho(
            f"Chart for `{entity}` has been saved successfully as `{filename}`.",
            **MsgStyle.SUCCESS,
        )


@fm_show_data.command("beliefs", cls=DeprecatedOptionsCommand)
@with_appcontext
@click.option(
    "--sensor",
    "--sensor-id",
    "sensors",
    required=True,
    multiple=True,
    callback=validate_unique,
    type=SensorIdField(),
    cls=DeprecatedOption,
    preferred="--sensor",
    deprecated=["--sensor-id"],
    help="ID of sensor(s). This argument can be given multiple times.",
)
@click.option(
    "--start",
    "start",
    type=AwareDateTimeField(),
    required=True,
    help="Plot starting at this datetime. Follow up with a timezone-aware datetime in ISO 6801 format.",
)
@click.option(
    "--duration",
    "duration",
    type=DurationField(),
    required=True,
    help="Duration of the plot, after --start. Follow up with a duration in ISO 6801 format, e.g. PT1H (1 hour) or PT45M (45 minutes).",
)
@click.option(
    "--belief-time-before",
    "belief_time_before",
    type=AwareDateTimeField(),
    required=False,
    help="Time at which beliefs had been known. Follow up with a timezone-aware datetime in ISO 6801 format.",
)
@click.option(
    "--source",
    "--source-id",
    "source",
    required=False,
    type=DataSourceIdField(),
    cls=DeprecatedOption,
    preferred="--source",
    deprecated=["--source-id"],
    help="Source of the beliefs (an existing source id).",
)
@click.option(
    "--source-type",
    "source_types",
    required=False,
    type=str,
    help="Only show beliefs from this type of source, for example, 'user', 'forecaster' or 'scheduler'.",
)
@click.option(
    "--resolution",
    "resolution",
    type=ResolutionField(),
    required=False,
    help="Resolution of the data. If not set, defaults to the minimum resolution of the sensor data.",
)
@click.option(
    "--timezone",
    "timezone",
    type=TimezoneField(),
    required=False,
    help="Timezone of the plot, and of the data exported with --to-file. If not set, defaults to the timezone of the first non-empty sensor.",
)
@click.option(
    "--to-file",
    "filepath",
    required=False,
    type=str,
    help="Set a filepath to store the beliefs as a CSV file.",
)
@click.option(
    "--include-ids/--exclude-ids",
    "include_ids",
    default=False,
    type=bool,
    help="Include sensor IDs in the plot's legend labels and the file's column headers. "
    "NB non-unique sensor names will always show an ID.",
)
@click.option(
    "--reduced-paths/--full-paths",
    "reduce_paths",
    default=True,
    type=bool,
    help="Whether to include the full path to the asset that the sensor belongs to"
    "which shows any parent assets and their account, "
    "or a reduced version of the path, which shows as much detail as is needed to distinguish the sensors.",
)
def plot_beliefs(
    sensors: list[Sensor],
    start: datetime,
    duration: timedelta,
    resolution: timedelta | None,
    timezone: str | None,
    belief_time_before: datetime | None,
    source: DataSource | None,
    filepath: str | None,
    source_types: list[str] = None,
    include_ids: bool = False,
    reduce_paths: bool = True,
):
    """
    Show a simple plot of belief data directly in the terminal, and optionally, save the data to a CSV file.
    """
    sensors = list(sensors)
    if resolution is None:
        resolution = determine_minimum_resampling_resolution(
            [sensor.event_resolution for sensor in sensors]
        )

    # query data
    beliefs_by_sensor = TimedBelief.search(
        sensors=sensors,
        event_starts_after=start,
        event_ends_before=start + duration,
        beliefs_before=belief_time_before,
        source=source,
        source_types=source_types,
        one_deterministic_belief_per_event=True,
        resolution=resolution,
        sum_multiple=False,
    )

    # Only keep non-empty (and abort in case of no data)
    for s in sensors:
        if beliefs_by_sensor[s].empty:
            click.secho(f"No data found for sensor {s.id} ({s.name})", **MsgStyle.WARN)
            beliefs_by_sensor.pop(s)
    if len(beliefs_by_sensor) == 0:
        click.secho("No data found!", **MsgStyle.WARN)
        raise click.Abort()
    sensors = list(beliefs_by_sensor.keys())

    # Concatenate data
    df = pd.concat([simplify_index(df) for df in beliefs_by_sensor.values()], axis=1)

    # Find out whether the Y-axis should show a shared unit
    if all(sensor.unit == sensors[0].unit for sensor in sensors):
        shared_unit = sensors[0].unit
    else:
        shared_unit = ""
        click.secho(
            "The y-axis shows no unit, because the selected sensors do not share the same unit.",
            **MsgStyle.WARN,
        )

    # Decide whether to include sensor IDs
    if include_ids:
        df.columns = [f"{s.name} (ID {s.id})" for s in sensors]
    else:
        # In case of non-unique sensor names, show more of the sensor's ancestry
        duplicates = find_duplicates(sensors, "name")
        if duplicates:
            message = "The following sensor name"
            message += "s are " if len(duplicates) > 1 else " is "
            message += (
                f"duplicated: {join_words_into_a_list(duplicates)}. "
                f"To distinguish the sensors, their plot labels will include more parent assets and their account, as needed. "
                f"To show the full path for each sensor, use the --full-path flag. "
                f"Or to uniquely label them by their ID instead, use the --include-ids flag."
            )
            click.secho(message, **MsgStyle.WARN)
        sensor_aliases = get_sensor_aliases(sensors, reduce_paths=reduce_paths)
        df.columns = [sensor_aliases.get(s.id, s.name) for s in sensors]

    # Convert to the requested or default timezone
    df.index = df.index.tz_convert(timezone or sensors[0].timezone)

    # Build title
    if len(sensors) == 1:
        title = f"Beliefs for Sensor '{sensors[0].name}' (ID {sensors[0].id}).\n"
    else:
        title = f"Beliefs for Sensors {join_words_into_a_list([s.name + ' (ID ' + str(s.id) + ')' for s in sensors])}.\n"
    title += f"Data spans {naturaldelta(duration)} and starts at {start}.\n"
    title += (
        f"The time resolution (x-axis) is {naturaldelta(typical_length(resolution))}.\n"
    )
    if belief_time_before:
        title += f"\nOnly beliefs made before: {belief_time_before}."
    if source:
        title += f"\nSource: {source.description}"

    uniplot.plot(
        ys=[df[col] for col in df.columns],
        # uniplot labels the axis in the timezone of the index.
        xs=[df.index for _ in df.columns],
        title=title,
        color=True,
        lines=True,
        y_unit=shared_unit,
        legend_labels=(
            df.columns if shared_unit else [f"{col} in {s.unit}" for col in df.columns]
        ),
    )
    if filepath is not None:
        df.columns = pd.MultiIndex.from_arrays(
            [df.columns, [df.sensor.unit for df in beliefs_by_sensor.values()]]
        )
        df.to_csv(filepath)
        click.secho("Data saved to file.", **MsgStyle.SUCCESS)


def find_duplicates(_list: list, attr: str | None = None) -> list:
    """Find duplicates in a list, optionally based on a specified attribute.

    :param _list:   The input list to search for duplicates.
    :param attr:    The attribute name to consider when identifying duplicates.
                    If None, the function will check for duplicates based on the elements themselves.
    :returns:       A list containing the duplicate elements found in the input list.
    """
    if attr:
        _list = [getattr(item, attr) for item in _list]
    return [item for item in set(_list) if _list.count(item) > 1]


def list_data_generators(generator_type: str):
    """
    Show available data generators of a specific type.
    """

    click.echo(f"{generator_type.capitalize()}:\n")
    click.echo(
        tabulate(
            [
                (
                    item_name,
                    item_class.__version__,
                    item_class.__author__,
                    item_class.__module__,
                )
                for item_name, item_class in app.data_generators[generator_type].items()
            ],
            headers=["name", "version", "author", "module"],
        )
    )


@fm_show_data.command("forecasters")
@with_appcontext
def list_forecasters():
    """
    Show available forecasters.
    """

    with app.app_context():
        list_data_generators("forecaster")


@fm_show_data.command("reporters")
@with_appcontext
def list_reporters():
    """
    Show available reporters.
    """

    with app.app_context():
        list_data_generators("reporter")


@fm_show_data.command("report-templates")
@with_appcontext
@click.option(
    "--name",
    "name",
    required=False,
    type=click.STRING,
    help="Print the full YAML of the template with this name (e.g. to pipe it to a file).",
)
def show_report_templates(name: str | None = None):
    """
    Show prepared report templates: ready-made report definitions to start from.

    Fill in your own sensors (replacing the FILL_IN placeholders) and pass a template
    to `flexmeasures add report` or `flexmeasures add automation --type reporting`
    using the --template option.
    """
    from flexmeasures.data.services.report_templates import (
        get_report_template_text,
        list_report_templates,
    )

    if name is not None:
        template_text = get_report_template_text(name)
        if template_text is None:
            click.secho(
                f"Unknown report template '{name}'."
                " Use `flexmeasures show report-templates` to list the available templates.",
                **MsgStyle.ERROR,
            )
            raise click.Abort()
        click.echo(template_text)
        return

    click.echo("Prepared report templates:\n")
    click.echo(
        tabulate(
            [
                (template["name"], template["reporter"], template["description"])
                for template in list_report_templates()
            ],
            headers=["Name", "Reporter", "Description"],
        )
    )
    click.echo(
        "\nUse `flexmeasures show report-templates --name <name>` to print a template in full,"
        "\nor pass `--template <name>` to `flexmeasures add report` or `flexmeasures add automation --type reporting`."
    )


@fm_show_data.command("schedulers")
@with_appcontext
def list_schedulers():
    """
    Show available schedulers.
    """

    with app.app_context():
        list_data_generators("scheduler")


app.cli.add_command(fm_show_data)
