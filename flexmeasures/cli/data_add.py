"""
CLI commands for populating the database
"""

from __future__ import annotations

from contextlib import nullcontext, redirect_stdout
from datetime import date, datetime, timedelta
from typing import Dict, Any
from flexmeasures.data.schemas.forecasting.pipeline import (
    TrainPredictPipelineConfigSchema,
    ForecasterParametersSchema,
)
import json
import yaml
from pathlib import Path
from io import TextIOBase
from io import StringIO
from string import Template

from marshmallow import Schema, validate, ValidationError
import pandas as pd
import pytz
from flask import current_app as app
from flask.cli import with_appcontext
import click

# NB the type: ignore comments here and on ctx.get_parameter_source below are needed because types-Flask pins types-click 7.1,
# whose stubs shadow the inline types that click ships itself, and predate both of these (added in click 8.0).
from click.core import ParameterSource  # type: ignore[attr-defined]
import getpass

from flask_security.utils import password_length_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy import func, select
from timely_beliefs.sensors.func_store.knowledge_horizons import x_days_ago_at_y_oclock
import timely_beliefs as tb
from workalendar.registry import registry as workalendar_registry
import holidays as hpkg

from flexmeasures import Forecaster, Reporter
from flexmeasures.cli.utils import (
    JSONOrFile,
    MsgStyle,
    DeprecatedOption,
    DeprecatedOptionsCommand,
    LoggedClickExceptionGroup,
    abort_on_invalid_definition,
    warn_plan_quota_restrictions,
    add_cli_options_from_schema,
    assemble_automation_dependencies,
    split_commas,
)
from flexmeasures.data import db
from flexmeasures.data.automations import get_automation_handler, get_automation_types
from flexmeasures.data.models.automations import Automation
from flexmeasures.data.scripts.data_gen import (
    add_transmission_zone_asset,
    populate_initial_structure,
    add_default_asset_types,
)
from flexmeasures.data.services.automations import (
    AutomationSensorsUnknown,
    create_automation,
    RecurringAutomationFixesAMoment,
    _source_refusal,
)
from flexmeasures.data.services.report_templates import (
    get_report_template,
    list_report_templates,
    merge_template_parameters,
    refuse_unfilled_placeholders,
    without_fields_given_in_another_spelling,
)
from flexmeasures.data.services.data_sources import (
    get_or_create_source,
    get_data_generator,
)
from flexmeasures.data.services.generator_results import (
    save_results_not_yet_saved,
)
from flexmeasures.data.services.reporting import (
    compute_and_save_report,
    count_persistable_values,
)
from flexmeasures.data.services.scheduling import make_schedule, create_scheduling_job
from flexmeasures.data.services.accounts import create_account
from flexmeasures.data.services.users import create_user
from flexmeasures.data.services.generic_assets import cross_account_parent_warning
from flexmeasures.data.models.user import (
    Account,
    AccountRole,
    Plan,
    RolesAccounts,
)
from flexmeasures.data.models.time_series import (
    Sensor,
    TimedBelief,
)
from flexmeasures.data.models.data_sources import DataSource, DEFAULT_DATASOURCE_TYPES
from flexmeasures.data.models.annotations import Annotation, get_or_create_annotation
from flexmeasures.data.schemas.automations import (
    MAX_DISPATCH_ATTEMPTS,
    MAX_JOB_RETRIES,
    AutomationIdField,
    CronField,
    RetryDelayField,
)
from flexmeasures.data.schemas import (
    AccountIdField,
    AwareDateTimeField,
    DurationField,
    EventResolutionField,
    LatitudeField,
    LongitudeField,
    ResolutionField,
    SensorIdField,
    AssetIdField,
)
from flexmeasures.data.schemas.times import TimezoneField
from flexmeasures.data.schemas.scheduling import AssetTriggerSchema
from flexmeasures.data.schemas.sources import DataSourceIdField
from flexmeasures.data.schemas.sensors import SensorSchema
from flexmeasures.data.schemas.io import Output
from flexmeasures.data.schemas.units import QuantityField
from flexmeasures.data.schemas.generic_assets import (
    GenericAssetSchema,
    GenericAssetTypeSchema,
)
from flexmeasures.data.schemas.utils import snake_to_kebab
from flexmeasures.data.schemas.generic_assets import GenericAssetIdField
from flexmeasures.data.models.generic_assets import GenericAsset, GenericAssetType
from flexmeasures.data.models.audit_log import AssetAuditLog
from flexmeasures.data.models.user import User
from flexmeasures.data.services.data_sources import (
    get_source_or_none,
)
from flexmeasures.data.services.utils import get_or_create_model
from flexmeasures.utils import flexmeasures_inflection
from flexmeasures.utils.flexmeasures_inflection import pluralize
from flexmeasures.utils.time_utils import (
    apply_offset_chain,
    duration_isoformat,
    server_now,
)
from flexmeasures.utils.unit_utils import convert_units, ur
from flexmeasures.cli.utils import (
    validate_color_cli,
    validate_rate_limit_cli,
    validate_url_cli,
)
from flexmeasures.data.services.utils import get_asset_or_sensor_ref
from flexmeasures.data.models.reporting.profit import ProfitOrLossReporter


def _parse_regressor_cli_values(values: tuple | list) -> list:
    """Parse repeated IDs or JSON arrays/objects passed to a regressor option."""
    parsed_values = []
    for value in values:
        if not isinstance(value, str):
            parsed_values.append(value)
            continue
        try:
            parsed_value = json.loads(value)
        except json.JSONDecodeError:
            parsed_values.append(value)
            continue
        if isinstance(parsed_value, list):
            parsed_values.extend(parsed_value)
        else:
            parsed_values.append(parsed_value)
    return parsed_values


def _parse_target_sensor_cli_value(value):
    """Parse the target sensor option: a bare sensor ID, or a JSON sensor reference with source filters.

    Only a value shaped like a reference is parsed here, so that a bare ID reaches the schema just as it was typed.
    """
    if not isinstance(value, str) or not value.lstrip().startswith("{"):
        return value
    try:
        return json.loads(value)
    except json.JSONDecodeError as e:
        raise click.UsageError(
            f"--sensor looks like a JSON sensor reference, but it could not be parsed: {e}."
            " Pass a sensor ID, or a JSON object naming the sensor and the sources to train on,"
            ' such as \'{"sensor": 2092, "sources": [12]}\'.'
        ) from e


@click.group("add", cls=LoggedClickExceptionGroup)
def fm_add_data():
    """FlexMeasures: Add data."""


@fm_add_data.command("sources-for-generators")
@click.option(
    "--kind",
    default=["reporter"],
    type=click.Choice(["reporter", "scheduler", "forecaster"]),
    multiple=True,
    help="What kind of data generators to consider in the creation of the basic DataSources. Defaults to `reporter`.",
)
@with_appcontext
def add_sources_for_generators(kind: list[str]):
    """Create data sources for the data generators found registered in the
    application and the plugins. Currently, this command only registers the
    sources for the Reporters.
    """

    for k in kind:
        # todo: add other data-generators when adapted (and remove this check when all listed under our click.Choice are represented)
        if k not in ("reporter",):
            click.secho(f"Oh no, we don't support kind '{k}' yet.", **MsgStyle.WARN)
            continue
        click.echo(f"Adding `DataSources` for the {k} data generators.")

        for name, data_generator in app.data_generators[k].items():
            ds_info = data_generator.get_data_source_info()

            # add empty data_generator configuration
            ds_info["attributes"] = {"data_generator": {"config": {}, "parameters": {}}}

            source = get_or_create_source(**ds_info)

            click.secho(
                f"Done. DataSource for data generator `{name}` is `{source}`.",
                **MsgStyle.SUCCESS,
            )

    db.session.commit()


@fm_add_data.command("account-role")
@with_appcontext
@click.option("--name", required=True)
@click.option("--description")
def new_account_role(name: str, description: str):
    """
    Create an account role.
    """
    role = db.session.execute(
        select(AccountRole).filter_by(name=name)
    ).scalar_one_or_none()
    if role is not None:
        click.secho(f"Account role '{name}' already exists.", **MsgStyle.ERROR)
        raise click.Abort()
    role = AccountRole(
        name=name,
        description=description,
    )
    db.session.add(role)
    db.session.commit()
    click.secho(
        f"Account role '{name}' (ID: {role.id}) successfully created.",
        **MsgStyle.SUCCESS,
    )


@fm_add_data.command("plan")
@with_appcontext
@click.option("--name", required=True, help="Name of the plan, e.g. 'Pro'.")
@click.option(
    "--default-rate-limit",
    callback=validate_rate_limit_cli,
    help="How often accounts on this plan may call any API endpoint, e.g. '1000 per minute'."
    " Defaults to the FLEXMEASURES_API_DEFAULT_RATE_LIMIT setting. Pass 'unlimited' to exempt them.",
)
@click.option(
    "--trigger-rate-limit",
    callback=validate_rate_limit_cli,
    help="How often accounts on this plan may trigger a schedule, forecast or report, e.g. '60 per 5 minutes'."
    " Defaults to the FLEXMEASURES_API_TRIGGER_RATE_LIMIT setting. Pass 'unlimited' to exempt them.",
)
@click.option(
    "--max-users",
    type=click.IntRange(min=0),
    help="How many active users an account on this plan may have.",
)
@click.option(
    "--max-assets",
    type=click.IntRange(min=0),
    help="How many assets an account on this plan may have.",
)
@click.option(
    "--max-clients",
    type=click.IntRange(min=0),
    help="How many client organisations a consultancy organisation on this plan may have.",
)
def new_plan(
    name: str,
    default_rate_limit: str | None,
    trigger_rate_limit: str | None,
    max_users: int | None,
    max_assets: int | None,
    max_clients: int | None,
):
    """
    Create a plan, which bundles the rate limits and quotas for the accounts assigned to it.

    Assign accounts to a plan from the account page in the UI (as an admin).
    An unset rate limit uses the server-wide setting; an unset quota is unlimited.
    """
    plan = db.session.execute(select(Plan).filter_by(name=name)).scalar_one_or_none()
    if plan is not None:
        click.secho(f"Plan '{name}' already exists.", **MsgStyle.ERROR)
        raise click.Abort()

    plan = Plan(
        name=name,
        default_rate_limit=default_rate_limit,
        trigger_rate_limit=trigger_rate_limit,
        max_users=max_users,
        max_assets=max_assets,
        max_clients=max_clients,
    )
    db.session.add(plan)
    db.session.commit()
    click.secho(
        f"Plan '{name}' (ID: {plan.id}) successfully created.",
        **MsgStyle.SUCCESS,
    )
    if any(limit is not None for limit in (max_users, max_assets, max_clients)):
        warn_plan_quota_restrictions(editing=False)


@fm_add_data.command("account")
@with_appcontext
@click.option("--name", required=True)
@click.option("--roles", help="e.g. anonymous,Prosumer,CPO")
@click.option(
    "--primary-color",
    callback=validate_color_cli,
    help="Primary color to use in UI, in hex format. Defaults to FlexMeasures' primary color (#1a3443)",
)
@click.option(
    "--secondary-color",
    callback=validate_color_cli,
    help="Secondary color to use in UI, in hex format. Defaults to FlexMeasures' secondary color (#f1a122)",
)
@click.option(
    "--logo-url",
    callback=validate_url_cli,
    help="Logo URL to use in UI. Defaults to FlexMeasures' logo URL",
)
@click.option(
    "--consultancy",
    "consultancy_account",
    type=AccountIdField(required=False),
    help="ID of the consultancy account, whose consultants will have read access to this account",
)
def new_account(
    name: str,
    roles: str,
    consultancy_account: Account | None,
    primary_color: str | None,
    secondary_color: str | None,
    logo_url: str | None,
):
    """
    Create an account for a tenant in the FlexMeasures platform.
    """
    account = db.session.execute(
        select(Account).filter_by(name=name)
    ).scalar_one_or_none()
    if account is not None:
        click.secho(f"Account '{name}' already exists.", **MsgStyle.ERROR)
        raise click.Abort()

    # make sure both colors or none are given
    if (primary_color and not secondary_color) or (
        not primary_color and secondary_color
    ):
        click.secho(
            "Please provide both primary_color and secondary_color, or leave both fields blank.",
            **MsgStyle.ERROR,
        )
        raise click.Abort()

    # Add '#' if color is given and doesn't already start with it
    primary_color = (
        f"#{primary_color}"
        if primary_color and not primary_color.startswith("#")
        else primary_color
    )
    secondary_color = (
        f"#{secondary_color}"
        if secondary_color and not secondary_color.startswith("#")
        else secondary_color
    )

    account = create_account(
        name=name,
        consultancy_account=consultancy_account,
        primary_color=primary_color,
        secondary_color=secondary_color,
        logo_url=logo_url,
        context="via CLI",
    )
    if roles:
        for role_name in roles.split(","):
            role = db.session.execute(
                select(AccountRole).filter_by(name=role_name)
            ).scalar_one_or_none()
            if role is None:
                click.secho(f"Adding account role {role_name} ...", **MsgStyle.ERROR)
                role = AccountRole(name=role_name)
                db.session.add(role)
            db.session.add(RolesAccounts(role_id=role.id, account_id=account.id))
    db.session.commit()
    click.secho(
        f"Account '{name}' (ID: {account.id}) successfully created.",
        **MsgStyle.SUCCESS,
    )


@fm_add_data.command("user", cls=DeprecatedOptionsCommand)
@with_appcontext
@click.option("--username", required=True)
@click.option("--email", required=True)
@click.option(
    "--account",
    "--account-id",
    "account_id",
    type=int,
    required=True,
    cls=DeprecatedOption,
    deprecated=["--account-id"],
    preferred="--account",
    help="Add user to this account. Follow up with the account's ID.",
)
@click.option(
    "--roles",
    multiple=True,
    callback=split_commas,
    help="User roles, e.g. anonymous, account-admin. Pass a comma-separated list and/or use this option multiple times.",
)
@click.option(
    "--timezone",
    "timezone_optional",
    help="Timezone as string, e.g. 'UTC' or 'Europe/Amsterdam' (defaults to FLEXMEASURES_TIMEZONE config setting)",
)
def new_user(
    username: str,
    email: str,
    account_id: int,
    roles: list[str],
    timezone_optional: str | None,
):
    """
    Create a FlexMeasures user.

    The `users create` task from Flask Security Too is too simple for us.
    Use this to add email, timezone and roles.
    """
    if timezone_optional is None:
        timezone = app.config.get("FLEXMEASURES_TIMEZONE", "UTC")
        click.secho(
            f"Setting user timezone to {timezone} (taken from FLEXMEASURES_TIMEZONE config setting)...",
            **MsgStyle.WARN,
        )
    else:
        timezone = timezone_optional
    try:
        pytz.timezone(timezone)
    except pytz.UnknownTimeZoneError:
        click.secho(f"Timezone {timezone} is unknown!", **MsgStyle.ERROR)
        raise click.Abort()
    account = db.session.get(Account, account_id)
    if account is None:
        click.secho(f"No account with ID {account_id} found!", **MsgStyle.ERROR)
        raise click.Abort()
    pwd1 = getpass.getpass(prompt="Please enter the password:")
    pwd2 = getpass.getpass(prompt="Please repeat the password:")
    if pwd1 != pwd2:
        click.secho("Passwords do not match!", **MsgStyle.ERROR)
        raise click.Abort()
    # Hold the password to the same policy as the password forms (SECURITY_PASSWORD_LENGTH_MIN)
    password_problems = password_length_validator(pwd1)
    if password_problems:
        click.secho(" ".join(password_problems), **MsgStyle.ERROR)
        raise click.Abort()
    created_user = create_user(
        username=username,
        email=email,
        password=pwd1,
        account_name=account.name,
        timezone=timezone,
        user_roles=roles or None,
        check_email_deliverability=False,
    )
    db.session.commit()
    click.secho(f"Successfully created user {created_user}", **MsgStyle.SUCCESS)


@fm_add_data.command("sensor")
@with_appcontext
@click.option("--name", required=True)
@click.option("--unit", required=True, help="e.g. °C, m/s, kW/m²")
@click.option(
    "--event-resolution",
    required=True,
    type=str,
    help="Expected resolution of the data in ISO8601 duration string, such as PT15M, PT1H, P1D (a calendar day in the timezone of the sensor) or P1M (a calendar month)",
)
@click.option(
    "--timezone",
    required=True,
    help="Timezone as string, e.g. 'UTC' or 'Europe/Amsterdam'. Days, months and years start at midnight in this timezone, also when data is resampled to them.",
)
@click.option(
    "--asset",
    "asset",
    type=GenericAssetIdField(),
    required=True,
    help="ID of the asset to assign this sensor to",
)
@click.option(
    "--attributes",
    required=False,
    type=str,
    default="{}",
    help='Additional attributes. Passed as JSON string, should be a dict. Hint: Currently, for sensors that measure power, use {"capacity_in_mw": 10} to set a capacity of 10 MW',
)
def add_sensor(asset: GenericAsset, **args):
    """Add a sensor."""
    check_timezone(args["timezone"])
    try:
        attributes = json.loads(args["attributes"])
    except json.decoder.JSONDecodeError as jde:
        click.secho(
            f"Error decoding --attributes. Please check your JSON: {jde}",
            **MsgStyle.ERROR,
        )
        raise click.Abort()
    if not isinstance(attributes, dict):
        click.secho("Attributes should be a dict.", **MsgStyle.ERROR)
        raise click.Abort()
    del args["attributes"]  # set as a dict below
    if args["event_resolution"].isdigit():
        click.secho(
            "DeprecationWarning: Use ISO8601 duration string for event-resolution, minutes in int will be deprecated from v0.16.0",
            **MsgStyle.WARN,
        )
        timedelta_event_resolution = timedelta(minutes=int(args["event_resolution"]))
        isodate_event_resolution = duration_isoformat(timedelta_event_resolution)
        args["event_resolution"] = isodate_event_resolution
    args["generic_asset_id"] = asset.id

    check_errors(
        SensorSchema().validate({**args, "attributes": json.dumps(attributes)})
    )
    args["event_resolution"] = EventResolutionField().deserialize(
        args["event_resolution"]
    )

    sensor = Sensor(**args)
    sensor.attributes = attributes
    db.session.add(sensor)
    db.session.flush()
    AssetAuditLog.add_record(
        asset, f"Created sensor '{sensor.name}' ({sensor.id}) via CLI."
    )
    db.session.commit()
    click.secho(f"Successfully created sensor with ID {sensor.id}", **MsgStyle.SUCCESS)


@fm_add_data.command("asset-type")
@with_appcontext
@click.option("--name", required=True)
@click.option(
    "--description",
    type=str,
    help="Description (useful to explain acronyms, for example).",
)
def add_asset_type(**kwargs):
    """Add an asset type."""
    check_errors(GenericAssetTypeSchema().validate(kwargs))
    generic_asset_type = GenericAssetType(**kwargs)
    db.session.add(generic_asset_type)
    db.session.commit()
    click.secho(
        f"Successfully created asset type with ID {generic_asset_type.id}.",
        **MsgStyle.SUCCESS,
    )
    click.secho("You can now assign assets to it.", **MsgStyle.SUCCESS)


@fm_add_data.command("asset", cls=DeprecatedOptionsCommand)
@with_appcontext
@click.option("--name", required=True)
@click.option(
    "--latitude",
    type=LatitudeField(),
    help="Latitude of the asset's location",
)
@click.option(
    "--longitude",
    type=LongitudeField(),
    help="Longitude of the asset's location",
)
@click.option(
    "--account",
    "--account-id",
    "account_id",
    type=int,
    required=False,
    cls=DeprecatedOption,
    deprecated=["--account-id"],
    preferred="--account",
    help="Add asset to this account. Follow up with the account's ID. If not set, the asset will become public (which makes it accessible to all users).",
)
@click.option(
    "--asset-type",
    "--asset-type-id",
    "generic_asset_type_id",
    required=True,
    type=int,
    cls=DeprecatedOption,
    deprecated=["--asset-type-id"],
    preferred="--asset-type",
    help="Asset type to assign to this asset",
)
@click.option(
    "--parent-asset",
    "parent_asset_id",
    required=False,
    type=int,
    help="Parent of this asset. The entity needs to exists on the database.",
)
def add_asset(**args):
    """Add an asset."""
    check_errors(GenericAssetSchema().validate(args))
    generic_asset = GenericAsset(**args)
    if generic_asset.account_id is None:
        click.secho(
            "Creating a PUBLIC asset, as no --account-id is given ...",
            **MsgStyle.WARN,
        )
    db.session.add(generic_asset)
    db.session.flush()
    warning = cross_account_parent_warning(
        generic_asset, generic_asset.parent_asset, generic_asset.account_id
    )
    if warning:
        click.secho(warning, **MsgStyle.WARN)
    AssetAuditLog.add_record(
        generic_asset,
        f"Created asset '{generic_asset.name}' ({generic_asset.id}) via CLI.",
    )
    db.session.commit()
    click.secho(
        f"Successfully created asset with ID {generic_asset.id}.", **MsgStyle.SUCCESS
    )
    click.secho("You can now assign sensors to it.", **MsgStyle.SUCCESS)


@fm_add_data.command("initial-structure")
@with_appcontext
def add_initial_structure():
    """Initialize useful structural data."""
    populate_initial_structure(db)


@fm_add_data.command("source")
@with_appcontext
@click.option(
    "--name",
    required=True,
    type=str,
    help="Name of the source (usually an organization)",
)
@click.option(
    "--model",
    required=False,
    type=str,
    help="Optionally, specify a model (for example, a class name, function name or url).",
)
@click.option(
    "--version",
    required=False,
    type=str,
    help="Optionally, specify a version (for example, '1.0'.",
)
@click.option(
    "--type",
    "source_type",
    required=True,
    type=str,
    help=f"Type of source (free, but FlexMeasures has support for {DEFAULT_DATASOURCE_TYPES}).",
)
@click.option(
    "--account",
    "account",
    required=False,
    type=AccountIdField(),
    help="Organisation account associated with the source.",
)
def add_source(
    name: str, model: str, version: str, source_type: str, account: Account | None
):
    """Add a data source."""
    source = get_or_create_source(
        source=name,
        model=model,
        version=version,
        source_type=source_type,
        account=account,
    )
    db.session.commit()
    click.secho(f"Added source {source.__repr__()}", **MsgStyle.SUCCESS)


@fm_add_data.command("beliefs", cls=DeprecatedOptionsCommand)
@with_appcontext
@click.argument("file", type=click.Path(exists=True))
@click.option(
    "--sensor",
    "--sensor-id",
    "sensor",
    required=True,
    type=SensorIdField(),
    cls=DeprecatedOption,
    deprecated=["--sensor-id"],
    preferred="--sensor",
    help="Record the beliefs under this sensor. Follow up with the sensor's ID. ",
)
@click.option(
    "--source",
    required=True,
    type=str,
    help="Source of the beliefs (an existing source id or name, or a new name).",
)
@click.option(
    "--unit",
    required=False,
    type=str,
    help="Unit of the data, for conversion to the sensor unit, if possible (a string unit such as 'kW' or 'm³/h').\n"
    "Measurements of time itself that are formatted as a 'datetime' or 'timedelta' can be converted to a sensor unit representing time (such as 's' or 'h'),\n"
    "where datetimes are represented as a duration with respect to the UNIX epoch."
    "Hint: to switch the sign of the data, prepend a minus sign.\n"
    "For example, when assigning kW consumption data to a kW production sensor, use '-kW'.",
)
@click.option(
    "--horizon",
    required=False,
    type=int,
    help="Belief horizon in minutes (use positive horizon for ex-ante beliefs or negative horizon for ex-post beliefs).",
)
@click.option(
    "--cp",
    required=False,
    type=click.FloatRange(0, 1),
    help="Cumulative probability in the range [0, 1].",
)
@click.option(
    "--resample/--do-not-resample",
    default=True,
    help="Resample the data to fit the sensor's event resolution. "
    " Only downsampling is currently supported (for example, from hourly to daily data).",
)
@click.option(
    "--allow-overwrite/--do-not-allow-overwrite",
    default=False,
    help="Allow overwriting possibly already existing data.\n"
    "Not allowing overwriting can be much more efficient",
)
@click.option(
    "--skiprows",
    required=False,
    default=1,
    type=int,
    help="Number of rows to skip from the top. Set to >1 to skip additional headers.",
)
@click.option(
    "--na-values",
    required=False,
    multiple=True,
    help="Additional strings to recognize as NaN values. This argument can be given multiple times.",
)
@click.option(
    "--keep-default-na",
    default=False,
    type=bool,
    help="Whether or not to keep NaN values in the data.",
)
@click.option(
    "--nrows",
    required=False,
    type=int,
    help="Number of rows to read (from the top, after possibly skipping rows). Leave out to read all rows.",
)
@click.option(
    "--datecol",
    required=False,
    default=0,
    type=int,
    help="Column number with datetimes (0 is 1st column, the default)",
)
@click.option(
    "--valuecol",
    required=False,
    default=1,
    type=int,
    help="Column number with values (1 is 2nd column, the default)",
)
@click.option(
    "--beliefcol",
    required=False,
    type=int,
    help="Column number with datetimes",
)
@click.option(
    "--timezone",
    required=False,
    default=None,
    help="Timezone as string, e.g. 'UTC' or 'Europe/Amsterdam'",
)
@click.option(
    "--filter-column",
    "filter_columns",
    multiple=True,
    help="Set a column number to filter data. Use together with --filter-value.",
)
@click.option(
    "--filter-value",
    "filter_values",
    multiple=True,
    help="Set a column value to filter data. Only rows with this value will be added. Use together with --filter-column.",
)
@click.option(
    "--delimiter",
    required=True,
    type=str,
    default=",",
    help="[For CSV files] Character to delimit columns per row, defaults to comma",
)
@click.option(
    "--decimal",
    required=False,
    default=".",
    type=str,
    help="[For CSV files] decimal character, e.g. '.' for 10.5",
)
@click.option(
    "--thousands",
    required=False,
    default=None,
    type=str,
    help="[For CSV files] thousands separator, e.g. '.' for 10.035,2",
)
@click.option(
    "--sheet_number",
    required=False,
    type=int,
    help="[For xls or xlsx files] Sheet number with the data (0 is 1st sheet)",
)
def add_beliefs(
    file: str,
    sensor: Sensor,
    source: str,
    filter_columns: list[int],
    filter_values: list[int],
    unit: str | None = None,
    horizon: int | None = None,
    cp: float | None = None,
    resample: bool = True,
    allow_overwrite: bool = False,
    skiprows: int = 1,
    na_values: list[str] | None = None,
    keep_default_na: bool = False,
    nrows: int | None = None,
    datecol: int = 0,
    valuecol: int = 1,
    beliefcol: int | None = None,
    timezone: str | None = None,
    delimiter: str = ",",
    decimal: str = ".",
    thousands: str | None = None,
    sheet_number: int | None = None,
    **kwargs,  # in-code calls to this CLI command can set additional kwargs for use in pandas.read_csv or pandas.read_excel
):
    """Add sensor data from a CSV or Excel file.

    To use default settings, structure your CSV file as follows:

        - One header line (will be ignored!)
        - UTC datetimes in 1st column
        - values in 2nd column

    For example:

        Date,Inflow (cubic meter)
        2020-12-03 14:00,212
        2020-12-03 14:10,215.6
        2020-12-03 14:20,203.8

    In case no --horizon is specified and no beliefcol is specified,
    the moment of executing this CLI command is taken as the time at which the beliefs were recorded.
    """
    _source = parse_source(source)

    # Set up optional parameters for read_csv
    if file.split(".")[-1].lower() == "csv":
        kwargs["delimiter"] = delimiter
        kwargs["decimal"] = decimal
        kwargs["thousands"] = thousands
    if sheet_number is not None:
        kwargs["sheet_name"] = sheet_number
    if horizon is not None:
        kwargs["belief_horizon"] = timedelta(minutes=horizon)
    elif beliefcol is None:
        kwargs["belief_time"] = server_now().astimezone(pytz.timezone(sensor.timezone))

    # Set up optional filters:
    if len(filter_columns) != len(filter_values):
        raise ValueError(
            "The number of filter columns and filter values should be the same."
        )
    filter_by_column = (
        dict(zip(filter_columns, filter_values)) if filter_columns else None
    )
    bdf = tb.read_csv(
        file,
        sensor,
        source=_source,
        cumulative_probability=cp,
        resample=resample,
        header=None,
        skiprows=skiprows,
        nrows=nrows,
        usecols=(
            [datecol, valuecol] if beliefcol is None else [datecol, beliefcol, valuecol]
        ),
        parse_dates=True,
        na_values=na_values,
        keep_default_na=keep_default_na,
        timezone=timezone,
        filter_by_column=filter_by_column,
        **kwargs,
    )
    duplicate_rows = bdf.index.duplicated(keep="first")
    if any(duplicate_rows) > 0:
        click.secho(
            "Duplicates found. Dropping duplicates for the following records:",
            **MsgStyle.WARN,
        )
        click.secho(bdf[duplicate_rows], **MsgStyle.WARN)
        bdf = bdf[~duplicate_rows]
    if unit is not None:
        bdf["event_value"] = convert_units(
            bdf["event_value"],
            from_unit=unit,
            to_unit=sensor.unit,
            event_resolution=sensor.event_resolution,
        )
    try:
        TimedBelief.add(
            bdf,
            expunge_session=True,
            allow_overwrite=allow_overwrite,
            bulk_save_objects=True,
            commit_transaction=True,
        )
        click.secho(f"Successfully created beliefs\n{bdf}", **MsgStyle.SUCCESS)
    except IntegrityError as e:
        db.session.rollback()
        click.secho(
            f"Failed to create beliefs due to the following error: {e.orig}",
            **MsgStyle.ERROR,
        )
        if not allow_overwrite:
            click.secho(
                "As a possible workaround, use the --allow-overwrite flag.",
                **MsgStyle.ERROR,
            )


@fm_add_data.command("annotation", cls=DeprecatedOptionsCommand)
@with_appcontext
@click.option(
    "--content",
    required=True,
    prompt="Enter annotation",
)
@click.option(
    "--at",
    "start_str",
    required=True,
    help="Annotation is set (or starts) at this datetime. Follow up with a timezone-aware datetime in ISO 6801 format.",
)
@click.option(
    "--until",
    "end_str",
    required=False,
    help="Annotation ends at this datetime. Follow up with a timezone-aware datetime in ISO 6801 format. Defaults to one (nominal) day after the start of the annotation.",
)
@click.option(
    "--account",
    "account_ids",
    type=click.INT,
    multiple=True,
    help="Add annotation to this organisation account. Follow up with the account's ID. This argument can be given multiple times.",
)
@click.option(
    "--asset",
    "generic_asset_ids",
    type=int,
    multiple=True,
    help="Add annotation to this asset. Follow up with the asset's ID. This argument can be given multiple times.",
)
@click.option(
    "--sensor",
    "sensor_ids",
    type=int,
    multiple=True,
    help="Add annotation to this sensor. Follow up with the sensor's ID. This argument can be given multiple times.",
)
@click.option(
    "--user",
    "user_id",
    type=int,
    required=True,
    help="Attribute annotation to this user. Follow up with the user's ID.",
)
def add_annotation(
    content: str,
    start_str: str,
    end_str: str | None,
    account_ids: list[int],
    generic_asset_ids: list[int],
    sensor_ids: list[int],
    user_id: int,
):
    """Add annotation to accounts, assets and/or sensors."""

    # Parse input
    start = pd.Timestamp(start_str)
    end = (
        pd.Timestamp(end_str)
        if end_str is not None
        else start + pd.offsets.DateOffset(days=1)
    )
    if end < start:
        click.secho("End date must not be before start date.", **MsgStyle.ERROR)
        raise click.Abort()
    accounts = (
        db.session.scalars(select(Account).filter(Account.id.in_(account_ids))).all()
        if account_ids
        else []
    )
    assets = (
        db.session.scalars(
            select(GenericAsset).filter(GenericAsset.id.in_(generic_asset_ids))
        ).all()
        if generic_asset_ids
        else []
    )
    sensors = (
        db.session.scalars(select(Sensor).filter(Sensor.id.in_(sensor_ids))).all()
        if sensor_ids
        else []
    )
    user = db.session.get(User, user_id)
    _source = get_or_create_source(user)

    # Create annotation
    annotation, _ = get_or_create_annotation(
        Annotation(
            content=content,
            start=start,
            end=end,
            source=_source,
            type="label",
        )
    )
    if not accounts and not assets and not sensors:
        click.secho(
            "No accounts, assets or sensors specified to add the annotation to. Please specify at least one.",
            **MsgStyle.ERROR,
        )
        raise click.Abort()
    for account in accounts:
        account.annotations.append(annotation)
    for asset in assets:
        asset.annotations.append(annotation)
    for sensor in sensors:
        sensor.annotations.append(annotation)
    db.session.commit()
    click.secho("Successfully added annotation.", **MsgStyle.SUCCESS)


def _make_holiday_annotation(content, date, timezone, source):
    """Create (or look up) a single holiday Annotation at local midnight."""
    start = pd.Timestamp(date).tz_localize(timezone)
    end = start + pd.offsets.DateOffset(days=1)
    annotation, _ = get_or_create_annotation(
        Annotation(content=content, start=start, end=end, source=source, type="holiday")
    )
    return annotation


def _holidays_from_workalendar_class(year, calendar_class, calendar_kwargs, timezone):
    """Load holidays via a specific workalendar class path.

    :returns: (annotations, num_holidays_dict)
    """
    import importlib

    try:
        module_path, class_name = calendar_class.rsplit(".", 1)
        module = importlib.import_module(module_path)
        cls = getattr(module, class_name)
    except (ValueError, ImportError, AttributeError) as e:
        click.secho(
            f"Could not import calendar class '{calendar_class}': {e}",
            **MsgStyle.ERROR,
        )
        raise click.Abort()

    kwargs = {}
    if calendar_kwargs:
        try:
            kwargs = json.loads(calendar_kwargs)
        except json.JSONDecodeError as e:
            click.secho(
                f"Invalid JSON for --calendar-kwargs: {e}",
                **MsgStyle.ERROR,
            )
            raise click.Abort()

    try:
        calendar = cls(**kwargs)
    except (TypeError, ValueError) as e:
        click.secho(
            f"Could not instantiate calendar class '{class_name}' with arguments {kwargs}: {e}",
            **MsgStyle.ERROR,
        )
        raise click.Abort()
    try:
        holidays_list = calendar.holidays(year)
    except (NotImplementedError, KeyError, ValueError) as e:
        click.secho(
            f"Calendar '{class_name}' has no holiday data for year {year}: {e}",
            **MsgStyle.ERROR,
        )
        raise click.Abort()

    source = get_or_create_source(
        "workalendar", model=class_name, source_type="CLI script"
    )
    annotations = [
        _make_holiday_annotation(h[1], h[0], timezone, source) for h in holidays_list
    ]
    return annotations, {class_name: len(holidays_list)}


def _holidays_from_package(year, countries, subdiv, category, timezone):
    """Load holidays via the holidays Python package.

    :returns: (annotations, num_holidays_dict, effective_category, model_str)
    """
    if len(countries) != 1:
        click.secho(
            "Exactly one --country is required when using the holidays package.",
            **MsgStyle.ERROR,
        )
        raise click.Abort()
    country = countries[0]

    supported = hpkg.list_supported_countries()
    if country not in supported:
        click.secho(
            f"Country '{country}' is not supported by the holidays package.",
            **MsgStyle.ERROR,
        )
        click.secho(
            f"Supported countries include: {', '.join(list(supported.keys())[:20])} ...",
            **MsgStyle.WARN,
        )
        raise click.Abort()

    effective_category = category or "public"
    try:
        h = hpkg.country_holidays(
            country,
            subdiv=subdiv,
            years=year,
            categories=(effective_category,),
        )
    except (ValueError, NotImplementedError) as e:
        click.secho(
            f"Error creating holidays for {country}"
            + (f"/{subdiv}" if subdiv else "")
            + f" (category='{effective_category}'): {e}",
            **MsgStyle.ERROR,
        )
        click.secho(
            "Check valid subdivisions and categories at https://python-holidays.readthedocs.io/",
            **MsgStyle.WARN,
        )
        raise click.Abort()

    model_str = f"{country}/{subdiv}" if subdiv else country
    source = get_or_create_source("holidays", model=model_str, source_type="CLI script")
    annotations = [
        _make_holiday_annotation(h[date], date, timezone, source)
        for date in sorted(h.keys())
    ]
    return annotations, {model_str: len(h)}, effective_category, model_str


def _holidays_from_workalendar_registry(year, countries, timezone):
    """Load holidays via workalendar's ISO registry.

    :returns: (annotations, num_holidays_dict)
    """
    calendars = workalendar_registry.get_calendars(countries)
    annotations = []
    num_holidays = {}
    for country, calendar in calendars.items():
        source = get_or_create_source(
            "workalendar", model=country, source_type="CLI script"
        )
        holidays_list = calendar().holidays(year)
        for holiday in holidays_list:
            annotations.append(
                _make_holiday_annotation(holiday[1], holiday[0], timezone, source)
            )
        num_holidays[country] = len(holidays_list)
    return annotations, num_holidays


@fm_add_data.command("holidays", cls=DeprecatedOptionsCommand)
@with_appcontext
@click.option(
    "--year",
    type=click.INT,
    required=True,
    help="The year for which to look up holidays",
)
@click.option(
    "--country",
    "countries",
    type=click.STRING,
    multiple=True,
    help="The ISO 3166-1 country/region or ISO 3166-2 sub-region for which to look up holidays (such as US, BR and DE). This argument can be given multiple times. When using the holidays package, exactly one country is required.",
)
@click.option(
    "--calendar-class",
    "calendar_class",
    type=click.STRING,
    default=None,
    help="Full dotted path to a workalendar calendar class "
    "(e.g. 'workalendar.europe.netherlands.NetherlandsWithSchoolHolidays'). "
    "Use this for calendars not accessible via a simple country code.",
)
@click.option(
    "--calendar-kwargs",
    "calendar_kwargs",
    type=click.STRING,
    default=None,
    help="JSON string of keyword arguments to pass to the workalendar calendar constructor "
    '(e.g. \'{"region": "north"}\').',
)
@click.option(
    "--subdiv",
    "subdiv",
    type=click.STRING,
    default=None,
    help="Subdivision (state/province) code for the holidays package (e.g. 'BY' for Bavaria). "
    "If provided, the holidays package is used automatically.",
)
@click.option(
    "--category",
    "category",
    type=click.STRING,
    default=None,
    help="Holiday category for the holidays package (e.g. 'school', 'optional'). "
    "Defaults to 'public' when the holidays package is used. "
    "If provided, the holidays package is used automatically.",
)
@click.option(
    "--package",
    "package",
    type=click.Choice(["workalendar", "holidays"]),
    default=None,
    help="Which package to use: 'workalendar' (default) or 'holidays'. "
    "Auto-detected from --subdiv/--category when not specified.",
)
@click.option(
    "--asset",
    "--asset-id",
    "generic_asset_ids",
    type=click.INT,
    multiple=True,
    cls=DeprecatedOption,
    deprecated=["--asset-id"],
    preferred="--asset",
    help="Add annotations to this asset. Follow up with the asset's ID. This argument can be given multiple times.",
)
@click.option(
    "--account",
    "--account-id",
    "account_ids",
    type=click.INT,
    multiple=True,
    cls=DeprecatedOption,
    deprecated=["--account-id"],
    preferred="--account",
    help="Add annotations to this account. Follow up with the account's ID. This argument can be given multiple times.",
)
@click.option(
    "--timezone",
    "timezone",
    type=click.STRING,
    default=None,
    help="Timezone for holiday annotations (e.g. 'Europe/Amsterdam'). "
    "Defaults to the FLEXMEASURES_TIMEZONE config setting. "
    "Use this to ensure holidays appear at midnight local time in the UI.",
)
def add_holidays(
    year: int,
    countries: list[str],
    calendar_class: str | None,
    calendar_kwargs: str | None,
    subdiv: str | None,
    category: str | None,
    package: str | None,
    generic_asset_ids: list[int],
    account_ids: list[int],
    timezone: str | None,
):
    """Add holiday annotations to accounts and/or assets.

    Uses the workalendar package by default. Switch to the holidays package with
    --package holidays (or automatically by passing --subdiv or --category).
    Use --calendar-class to specify a specific workalendar calendar class (e.g.
    NetherlandsWithSchoolHolidays) along with --calendar-kwargs for its constructor.

    \b
    Examples:
      # NL public holidays via workalendar (default)
      flexmeasures add holidays --year 2024 --country NL --account 1 --timezone Europe/Amsterdam

      # Bavaria school holidays via holidays package
      flexmeasures add holidays --year 2024 --country DE --subdiv BY --category school --account 1

      # Netherlands school holidays (north region) via workalendar class
      flexmeasures add holidays --year 2024 \\
        --calendar-class workalendar.europe.netherlands.NetherlandsWithSchoolHolidays \\
        --calendar-kwargs '{"region": "north"}' --account 1 --timezone Europe/Amsterdam
    """
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    # Resolve timezone: default to FLEXMEASURES_TIMEZONE config setting
    if timezone is None:
        timezone = app.config.get("FLEXMEASURES_TIMEZONE", "UTC")
        click.secho(
            f"No --timezone given; using FLEXMEASURES_TIMEZONE setting ({timezone!r}). "
            "Pass --timezone explicitly to override.",
            **MsgStyle.WARN,
        )
    try:
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, KeyError):
        click.secho(f"Unknown timezone: {timezone!r}", **MsgStyle.ERROR)
        raise click.Abort()

    # Determine which package to use
    use_holidays_pkg = package == "holidays" or (
        package is None and (subdiv is not None or category is not None)
    )

    accounts = (
        db.session.scalars(select(Account).filter(Account.id.in_(account_ids))).all()
        if account_ids
        else []
    )
    assets = (
        db.session.scalars(
            select(GenericAsset).filter(GenericAsset.id.in_(generic_asset_ids))
        ).all()
        if generic_asset_ids
        else []
    )

    if calendar_class and not use_holidays_pkg:
        annotations, num_holidays = _holidays_from_workalendar_class(
            year, calendar_class, calendar_kwargs, timezone
        )
    elif use_holidays_pkg:
        annotations, num_holidays, effective_category, model_str = (
            _holidays_from_package(year, countries, subdiv, category, timezone)
        )
    else:
        annotations, num_holidays = _holidays_from_workalendar_registry(
            year, countries, timezone
        )

    db.session.add_all(annotations)
    for account in accounts:
        account.annotations += annotations
    for asset in assets:
        asset.annotations += annotations
    db.session.commit()

    if use_holidays_pkg:
        click.secho(
            f"Successfully added {len(annotations)} holidays (category='{effective_category}') "
            f"for {model_str} in {year} to "
            f"{len(accounts)} {flexmeasures_inflection.pluralize('account', len(accounts))} and "
            f"{len(assets)} {flexmeasures_inflection.pluralize('asset', len(assets))}.",
            **MsgStyle.SUCCESS,
        )
    else:
        click.secho(
            f"Successfully added holidays to "
            f"{len(accounts)} {flexmeasures_inflection.pluralize('account', len(accounts))} and "
            f"{len(assets)} {flexmeasures_inflection.pluralize('asset', len(assets))}:\n{num_holidays}",
            **MsgStyle.SUCCESS,
        )


def _normalize_yaml_value(value):
    """Convert YAML-native date values to the strings expected by our schemas."""
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _normalize_yaml_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_normalize_yaml_value(item) for item in value]
    return value


def _load_yaml_mapping(stream: TextIOBase, option_name: str) -> dict:
    """Load a YAML/JSON CLI option file whose top level must be an object."""
    try:
        value = yaml.safe_load(stream)
    except yaml.YAMLError as exc:
        raise click.UsageError(
            f"The {option_name} file is not valid YAML or JSON."
        ) from exc
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise click.UsageError(
            f"The {option_name} file must contain a YAML or JSON object "
            "at the top level."
        )
    return _normalize_yaml_value(value)


def _normalize_yaml_mapping(value, option_name: str) -> dict:
    """Validate and normalize YAML/JSON data returned by the editor."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise click.UsageError(
            f"The {option_name} data must contain a YAML or JSON object "
            "at the top level."
        )
    return _normalize_yaml_value(value)


def _find_options_given_on_command_line(
    options_by_param_name: dict[str, str],
    *schemas: Schema,
) -> list[str]:
    """List which of the given CLI options were actually passed on the command line.

    Options are looked up by their click parameter name, both from an explicit mapping
    of parameter names to option names, and from the CLI metadata of any schema fields
    (as added by `add_cli_options_from_schema`).
    """
    ctx = click.get_current_context(silent=True)
    if ctx is None:
        return []
    options_by_param_name = dict(options_by_param_name)
    for schema in schemas:
        for field_name, field in schema.fields.items():
            cli = field.metadata.get("cli")
            if cli:
                options_by_param_name[field_name] = cli["option"]
    return [
        option
        for param_name, option in options_by_param_name.items()
        if ctx.get_parameter_source(param_name) == ParameterSource.COMMANDLINE  # type: ignore[attr-defined]
    ]


def _assemble_forecaster_config_and_parameters(
    kwargs: dict,
    source: DataSource | None = None,
    config_file: TextIOBase | None = None,
    parameters_file: TextIOBase | None = None,
    edit_config: bool = False,
    edit_parameters: bool = False,
) -> tuple[dict, dict]:
    """Build the forecaster config and (serialized) forecast parameters
    from optional files, editors and remaining CLI options.

    CLI options matching config schema fields are popped from kwargs into the config;
    all remaining options become (kebab-cased) parameters. None values are dropped.
    """
    config = dict()
    if config_file:
        config = _load_yaml_mapping(config_file, "--config")
    for field_name, field in TrainPredictPipelineConfigSchema._declared_fields.items():
        field_value = kwargs.pop(field_name, None)
        # Skip unset options: click passes None, or an empty tuple for a multiple-value option.
        if field_value is not None and field_value != ():
            if field_name in {
                "future_regressors",
                "past_regressors",
                "regressors",
            }:
                field_value = _parse_regressor_cli_values(field_value)
            config[field.data_key] = field_value

    if edit_config:
        config = _normalize_yaml_mapping(
            launch_editor("/tmp/config.yml"), "--edit-config"
        )

    if source is not None:
        # The forecaster class and its configuration are read from the data source's data
        # generator attributes, so anything configured here would be silently ignored.
        # Only options actually given on the command line count: the configuration options
        # that were left out still show up in the config, with their schema defaults.
        conflicting_options = _find_options_given_on_command_line(
            {
                # `add forecasts` and `add automation` name this parameter differently,
                # and a parameter the running command does not have is simply not reported.
                "forecaster_class": "--forecaster",
                "generator_class": "--data-generator",
                "config_file": "--config",
                "edit_config": "--edit-config",
            },
            TrainPredictPipelineConfigSchema(),
        )
        if conflicting_options:
            raise click.UsageError(
                f"{flexmeasures_inflection.join_words_into_a_list(conflicting_options)} cannot be"
                " combined with --source: --source uses the forecaster configuration stored with"
                " that source. Omit --source to use the supplied configuration options."
            )

    parameters = dict()
    if parameters_file:
        parameters = _load_yaml_mapping(parameters_file, "--parameters")

    if edit_parameters:
        parameters = _normalize_yaml_mapping(
            launch_editor("/tmp/parameters.yml"), "--edit-parameters"
        )

    # Move remaining kwargs to parameters, converting from snake_case to kebab-case to match schema expectation
    for k, v in kwargs.items():
        kebab_key = snake_to_kebab(k)
        if kebab_key not in parameters:
            parameters[kebab_key] = v

    # The target sensor is given either as a bare ID, or as a JSON sensor reference with source filters.
    if "sensor" in parameters:
        parameters["sensor"] = _parse_target_sensor_cli_value(parameters["sensor"])

    # Drop unset values
    parameters = {k: v for k, v in parameters.items() if v is not None and v != ()}

    return config, parameters


def _apply_report_template(
    template_name: str,
    reporter_class: str | None,
    config: dict,
    parameters: dict,
    user_provided_timing: bool = False,
) -> tuple[str | None, dict, dict]:
    """Use a prepared report template as defaults for the reporter class, config and parameters.

    Anything the user provided wins: an explicitly given reporter class is kept,
    and top-level config/parameters keys override the template's.
    """
    template = get_report_template(template_name)
    if template is None:
        available_templates = ", ".join(t["name"] for t in list_report_templates())
        click.secho(
            f"Unknown report template '{template_name}'."
            f" Available report templates: {available_templates}.",
            **MsgStyle.ERROR,
        )
        raise click.Abort()
    reporter_class = reporter_class or template.get("reporter")
    # A field the user gives in its legacy spelling replaces the template's, which is spelled in kebab-case.
    reporter = app.data_generators["reporter"].get(reporter_class)
    config_aliases = getattr(
        getattr(reporter, "_config_schema", None), "legacy_field_aliases", {}
    )
    parameters_aliases = getattr(
        getattr(reporter, "_parameters_schema", None), "legacy_field_aliases", {}
    )
    config = {
        **without_fields_given_in_another_spelling(
            template.get("config") or {}, config, config_aliases
        ),
        **config,
    }
    parameters = merge_template_parameters(
        template.get("parameters") or {},
        parameters,
        user_provided_timing=user_provided_timing,
        legacy_field_aliases=parameters_aliases,
    )
    return reporter_class, config, parameters


def _check_report_template_use(
    template_name: str | None, automation_type: str, source: DataSource | None
) -> None:
    """Abort if --template is given to an automation that a report template cannot apply to."""
    if template_name is not None and automation_type != "reporting":
        click.secho(
            "The --template option is only supported for report automations (--type reporting).",
            **MsgStyle.ERROR,
        )
        raise click.Abort()
    _reject_source_with_report_template(source, template_name)


def _reject_source_with_report_template(
    source: DataSource | None, template_name: str | None
) -> None:
    """Reject two competing sources of reporter identity and configuration."""
    if source is not None and template_name is not None:
        raise click.UsageError(
            "--source cannot be combined with --template: a source already determines"
            " the reporter and its configuration. Omit --source to use the prepared template."
        )


def _abort_on_unfilled_placeholders(config: dict, parameters: dict):
    """Abort if template placeholders were left unfilled, with the message the API and the UI give for them."""
    try:
        refuse_unfilled_placeholders(config, parameters)
    except ValidationError as e:
        abort_on_invalid_definition("report definition", e)


@fm_add_data.command("forecasts")
@click.option(
    "--resolution",
    help="[DEPRECATED] Resolution of forecast in minutes. If not set, resolution is determined from the sensor to be forecasted",
)
@click.option(
    "--horizon",
    help="[DEPRECATED] Forecasting horizon in hours. This argument can be given multiple times. Defaults to all possible horizons.",
)
@click.option(
    "--config",
    "config_file",
    required=False,
    type=click.File("r"),
    help="Path to the JSON or YAML file with the configuration of the forecaster.",
)
@click.option(
    "--forecaster",
    "forecaster_class",
    default="TrainPredictPipeline",
    type=click.STRING,
    help="Forecaster class registered in flexmeasures.data.models.forecasting or in an available flexmeasures plugin."
    " Use the command `flexmeasures show forecasters` to list all the available forecasters.",
)
@click.option(
    "--source",
    "source",
    required=False,
    type=DataSourceIdField(),
    help="DataSource ID of the `Forecaster`.",
)
@click.option(
    "--parameters",
    "parameters_file",
    required=False,
    type=click.File("r"),
    help="Path to the JSON or YAML file with the forecast parameters (passed to the compute step).",
)
@click.option(
    "--edit-config",
    "edit_config",
    is_flag=True,
    help="Add this flag to edit the configuration of the Forecaster in your default text editor (e.g. nano).",
)
@click.option(
    "--edit-parameters",
    "edit_parameters",
    is_flag=True,
    help="Add this flag to edit the parameters passed to the Forecaster in your default text editor (e.g. nano).",
)
@add_cli_options_from_schema(ForecasterParametersSchema())
@add_cli_options_from_schema(TrainPredictPipelineConfigSchema())
@click.option(
    "--as-job",
    is_flag=True,
    help="Whether to queue a forecasting job instead of computing directly. "
    "To process the job, run a worker (on any computer, but configured to the same databases) to process the 'forecasting' queue. Defaults to False.",
)
@with_appcontext
def add_forecast(  # noqa: C901
    forecaster_class: str,
    source: DataSource | None = None,
    config_file: TextIOBase | None = None,
    parameters_file: TextIOBase | None = None,
    edit_config: bool = False,
    edit_parameters: bool = False,
    as_job: bool = False,
    **kwargs,
):
    """
    Generate forecasts for a target sensor.

    \b
    Example
      flexmeasures add forecasts --sensor 2092 --regressors 2093
        --to-date 2025-10-15T00:00:00+01:00

    \b
    Workflow
      - Training window: spans --train-period, 30 days by default,
        and begins no earlier than --train-start when one is given.
      - Prediction window: defaults from CLI execution time until --to-date.
      - max-forecast-horizon: defaults to the length of the prediction window.
      - Forecasts are computed immediately; use --as-job to enqueue them.
      - Forecasts are saved to the database; use --dry-run to compute them without saving.
      - Sensor 2093 is used as a regressor in this example.

    \b
    Notes:
    - Use --from-date to explicitly set when the forecasts will start.
    - Use --train-period to set the training window,
        which will grow each cycle until the specified --to-date is reached.
    - Setting both --train-start and --train-period trains on whichever of the two asks for less data:
        --train-start says where training may begin, --train-period says how much history to use.
    - --max-training-period is a deprecated alias of --train-period, which now says the same thing.
    - Use --predict-period to set the prediction window.
        It rolls forward by the forecast period each cycle, similar to the training window,
        but its size does not grow.
    """

    # Deprecation warnings for CLI options specific to rolling viewpoint predictions
    if kwargs.get("horizon") is not None:
        click.secho(
            "The --horizon option is deprecated since v0.28.0. Use the max-forecast-horizon option instead.",
            **MsgStyle.WARN,
        )
    del kwargs["horizon"]
    if kwargs.get("resolution") is not None:
        click.secho(
            "The --resolution option is deprecated since v0.28.0. The resolution of the target sensor is used instead.",
            **MsgStyle.WARN,
        )
    del kwargs["resolution"]

    config, parameters = _assemble_forecaster_config_and_parameters(
        kwargs,
        source,
        config_file,
        parameters_file,
        edit_config,
        edit_parameters,
    )

    # Read the flag from the assembled parameters, so that it counts however it was supplied:
    # as the --dry-run option, or through the --parameters file or the --edit-parameters editor.
    dry_run = parameters.get("dry-run", False)
    if as_job and dry_run:
        click.secho(
            "The --as-job flag cannot be combined with --dry-run:"
            " a queued job runs on a worker, where the forecast that a dry run computes would be discarded unseen."
            " Drop --as-job to compute the forecast here.",
            **MsgStyle.ERROR,
        )
        raise click.Abort()

    try:
        forecaster = get_data_generator(
            source=source,
            model=forecaster_class,
            config=config,
            save_config=True,
            data_generator_type=Forecaster,
        )
    except ValidationError as e:
        raise click.UsageError(
            f"Invalid forecasting configuration: {e.messages}"
        ) from e
    if forecaster is None:
        # A forecaster-type source may store a reporter (a sum of forecasts, see `AggregatorReporter.source_type`),
        # so refuse it in the words a forecast automation refuses it with.
        if source is not None:
            click.secho(_source_refusal(source, "forecaster"), **MsgStyle.ERROR)
        else:
            click.secho(
                f"Forecaster `{forecaster_class}` is not available."
                " See `flexmeasures show forecasters` for the forecasters on this server.",
                **MsgStyle.ERROR,
            )
        raise click.Abort()

    forecaster.set_job_trigger("CLI")

    try:
        pipeline_returns = forecaster.compute(as_job=as_job, parameters=parameters)

        # Empty result
        if not pipeline_returns:
            click.secho("No forecasts or jobs were created.", **MsgStyle.ERROR)
            return

        # as_job case → list of job dicts like {"job-1": "<uuid>"}
        if as_job:
            n_jobs = pipeline_returns["n_jobs"]
            click.secho(f"Created {n_jobs} forecasting job(s).", **MsgStyle.SUCCESS)
            return

        # direct computation: list of dicts containing BeliefsDataFrames
        total_beliefs = sum(len(item["data"]) for item in pipeline_returns)
        unique_belief_times = {
            ts for item in pipeline_returns for ts in item["data"].belief_times.unique()
        }
        if dry_run:
            sensor_to_save = forecaster.output_sensors[0]
            # Only frames with beliefs have an event range; without any, we still report the rest.
            frames_with_beliefs = [
                item["data"] for item in pipeline_returns if not item["data"].empty
            ]
            event_range = (
                f" covering events from {min(data.event_starts.min() for data in frames_with_beliefs)}"
                f" until {max(data.event_ends.max() for data in frames_with_beliefs)},"
                if frames_with_beliefs
                else ""
            )
            click.secho(
                f"Not saving forecasts to the database (because of --dry-run), but this is what I computed:"
                f"\n{pluralize('forecast belief', total_beliefs, include_count=True)}"
                f" across {pluralize('unique belief time', len(unique_belief_times), include_count=True)},"
                f"{event_range}"
                f" for sensor `{sensor_to_save}` (ID {sensor_to_save.id}),"
                # The data source is named without its ID on purpose.
                # A dry run never commits, so a source that this run had to create is rolled back on the way out,
                # and the ID it was given belongs to nothing by the time the command returns.
                f" to be recorded under data source `{forecaster.data_source}`.",
                **MsgStyle.SUCCESS,
            )
            for item in pipeline_returns:
                click.echo(item["data"])
            return

    except Exception as e:
        # Name the forecaster that failed: it need not be the built-in Train-Predict Pipeline.
        click.echo(f"Error running {type(forecaster).__name__}: {str(e)}")
        raise

    # Saving happens outside the try above, so that a failed save is reported as itself, not as a failure to compute.
    # A forecaster that only returns its forecasts has them saved here, as every data generator's results are,
    # so that what is reported below is what was saved. The built-in pipeline saves as it goes, and says so.
    save_results_not_yet_saved(pipeline_returns)
    db.session.commit()

    # Here the ID is worth naming, unlike on a dry run: this run committed, so the source is there to look up.
    source_named = f" under data source `{forecaster.data_source}` (ID {forecaster.data_source.id})."
    computed = (
        f"{pluralize('forecast belief', total_beliefs, include_count=True)}"
        f" across {pluralize('unique belief time', len(unique_belief_times), include_count=True)}"
    )
    # Say what was saved, which is fewer than was computed where a forecast repeats the belief right before it.
    total_saved = sum(item["n_saved"] for item in pipeline_returns)
    if total_saved == total_beliefs:
        click.secho(
            f"Successfully created {computed},{source_named}", **MsgStyle.SUCCESS
        )
    elif total_saved == 0:
        click.secho(
            f"Computed {computed}, all of which were already on record (from an earlier run, or saved by the forecaster itself), so none were added,{source_named}",
            **MsgStyle.SUCCESS,
        )
    else:
        click.secho(
            f"Computed {computed} and saved {total_saved} of them, the rest repeating beliefs already on record,{source_named}",
            **MsgStyle.SUCCESS,
        )


@fm_add_data.command("automation")
@with_appcontext
@click.option(
    "--asset",
    "asset",
    required=True,
    type=AssetIdField(),
    help="ID of the asset to automate a recurring task for.",
)
@click.option(
    "--name",
    "name",
    required=True,
    type=click.STRING,
    help="Name of the automation.",
)
@click.option(
    "--cron",
    "cronstr",
    default="0 0 * * *",
    show_default=True,
    type=CronField(),
    help='Recurrence as a standard five-field cron expression, e.g. "0 6 * * *" for daily at 06:00.'
    " The expression is interpreted in the automation timezone. Defaults to daily at midnight.",
)
@click.option(
    "--timezone",
    "timezone",
    default=None,
    show_default="the asset's timezone, else FLEXMEASURES_TIMEZONE",
    type=TimezoneField(),
    help='IANA timezone in which to interpret --cron, e.g. "UTC" or "Europe/Amsterdam".'
    " Defaults to the asset's own timezone, taken from its timezone attribute or one of its sensors,"
    " and to FLEXMEASURES_TIMEZONE if the asset has neither.",
)
@click.option(
    "--type",
    "automation_type",
    default="forecasting",
    show_default=True,
    type=click.STRING,
    help="Registered type of task to automate, including types provided by plugins.",
)
@click.option(
    "--inactive",
    "inactive",
    is_flag=True,
    help="Add this flag to create the automation in deactivated state.",
)
@click.option(
    "--critical",
    "critical",
    is_flag=True,
    help="Add this flag to mark the automation as critical to your organisation."
    " It changes nothing about how the automation runs or how its failures are retried:"
    " it decides whether a failed run is handed to the critical-automation-failure hooks,"
    " where your own business logic can act on it, for instance by paging the engineer on duty.",
)
@click.option(
    "--unmonitored",
    "unmonitored",
    is_flag=True,
    help="Add this flag to keep the automation's failed runs out of `flexmeasures monitor automations`.",
)
@click.option(
    "--max-dispatch-attempts",
    "max_dispatch_attempts",
    type=click.IntRange(1, MAX_DISPATCH_ATTEMPTS),
    default=None,
    help="How often a runner may try to queue the jobs of one scheduled run, the first try included. Defaults to 5."
    " An automation of a plugin's type can only set this if the plugin declares its runs safe to queue again.",
)
@click.option(
    "--dispatch-retry-delay",
    "dispatch_retry_delay",
    type=RetryDelayField(),
    default=None,
    help="How long to wait before trying again to queue a run's jobs, as an ISO 8601 duration, such as PT10M."
    " By default, the wait grows after each try, up to an hour."
    " An automation of a plugin's type can only set this if the plugin declares its runs safe to queue again.",
)
@click.option(
    "--max-job-retries",
    "max_job_retries",
    type=click.IntRange(0, MAX_JOB_RETRIES),
    default=0,
    show_default=True,
    help="How often a failed job of a scheduled run is queued again, until the automation's next run is due."
    " A job that lost its worker, or its connection to the database or Redis, is retried once or twice in any case."
    " An automation of a plugin's type can only set this if the plugin declares its jobs safe to retry.",
)
@click.option(
    "--job-retry-delay",
    "job_retry_delay",
    type=RetryDelayField(),
    default=None,
    help="How long a failed job waits before it is queued again, as an ISO 8601 duration, such as PT10M. Defaults to 1 minute.",
)
@click.option(
    "--data-generator",
    "--forecaster",
    "--scheduler",
    "--reporter",
    "generator_class",
    default=None,
    type=click.STRING,
    help="Class of the data generator that computes this automation's results, registered in FlexMeasures or in an available plugin."
    " Name it by what it is, if you prefer: --forecaster, --scheduler and --reporter all set the same thing."
    " Defaults to TrainPredictPipeline for a forecast automation. Use `flexmeasures show forecasters` to list the available forecasters."
    " Cannot be combined with --source, which already determines the data generator.",
)
@click.option(
    "--template",
    "template_name",
    required=False,
    type=click.STRING,
    help="Name of a prepared report template to use as defaults for the reporter, config and parameters"
    " (only used for --type reporting). Any --config/--parameters files and other options override it."
    " Cannot be combined with --source, which already determines the reporter and configuration."
    " Use the command `flexmeasures show report-templates` to list all the available templates.",
)
@click.option(
    "--source",
    "source",
    required=False,
    type=DataSourceIdField(),
    help="DataSource ID of the data generator. Its class and configuration are read from"
    " the source, so --data-generator and --config cannot be combined with it.",
)
@click.option(
    "--config",
    "config_file",
    required=False,
    type=click.File("r"),
    help="Path to the JSON or YAML file with the configuration of the data generator."
    " Cannot be combined with --source, which already determines the configuration.",
)
@click.option(
    "--parameters",
    "parameters_file",
    required=False,
    type=click.File("r"),
    help="Path to the JSON or YAML file with the parameters used on each run of the automation:"
    " forecast parameters for --type forecasting, a schedule trigger message for --type scheduling,"
    " report parameters for --type reporting, or plugin-defined parameters.",
)
@click.option(
    "--start-offset",
    "start_offset",
    required=False,
    help="Where the period each run covers starts, relative to the time the run was due, on the automation's own clock:"
    " an offset chain of comma-separated Pandas offsets, plus DB (day begin) and HB (hour begin), such as 1D,DB for the next day."
    " Describe the period with two of --start-offset, --end-offset and --duration.",
)
@click.option(
    "--end-offset",
    "end_offset",
    required=False,
    help="Where the period each run covers ends, as an offset chain like --start-offset takes.",
)
@click.option(
    "--duration",
    "duration",
    required=False,
    help="How long the period each run covers lasts, as an ISO 8601 duration, such as P1D."
    " For a forecast or schedule automation, the period then starts at the run time, unless --start-offset or --end-offset says otherwise.",
)
@click.option(
    "--depends-on",
    "depends_on",
    multiple=True,
    type=AutomationIdField(),
    help="ID of an automation whose runs each run of this one waits for: its latest run due at or before the run's own time."
    " A run queues its jobs once the runs it waits for ended, and is skipped if one of them failed (but see --allow-failure-of)."
    " The automation waited for may recur on another schedule."
    " Repeat to wait for several automations.",
)
@click.option(
    "--allow-failure-of",
    "allow_failure_of",
    multiple=True,
    type=AutomationIdField(),
    help="ID of an automation given with --depends-on whose failed (or missed) run should not stop this automation's run."
    " Repeat for several.",
)
@add_cli_options_from_schema(
    ForecasterParametersSchema(),
    hidden=True,
    force_optional=True,
    # Every automation type describes its window with a duration, so this command declares the option itself.
    exclude=("duration",),
)
@add_cli_options_from_schema(
    TrainPredictPipelineConfigSchema(), hidden=True, force_optional=True
)
def add_automation(  # noqa: C901
    asset: GenericAsset,
    name: str,
    cronstr: str,
    timezone: str,
    automation_type: str,
    inactive: bool = False,
    critical: bool = False,
    unmonitored: bool = False,
    max_dispatch_attempts: int | None = None,
    dispatch_retry_delay: timedelta | None = None,
    max_job_retries: int = 0,
    job_retry_delay: timedelta | None = None,
    generator_class: str | None = None,
    template_name: str | None = None,
    source: DataSource | None = None,
    config_file: TextIOBase | None = None,
    parameters_file: TextIOBase | None = None,
    depends_on: tuple[Automation, ...] = (),
    allow_failure_of: tuple[Automation, ...] = (),
    **kwargs,
):
    """
    Add an automation: a recurring task on an asset.

    \b
    Examples
      flexmeasures add automation --asset 3 --name "Day-ahead PV forecasts"
        --cron "0 6 * * *" --timezone Europe/Amsterdam
        --parameters forecast-parameters.yml
      flexmeasures add automation --asset 3 --name "Hourly schedules"
        --cron "0 * * * *" --type scheduling --parameters trigger-message.yml
      flexmeasures add automation --asset 3 --name "Daily self-consumption report"
        --cron "0 1 * * *" --type reporting --template self-consumption
        --parameters report-parameters.yml

    For forecasts and reports, the data generator configuration is stored on a data source,
    and the parameters are validated and stored on the automation itself.
    For schedules, the parameters form a schedule trigger message, as accepted by the [POST] /assets/(id)/schedules/trigger API endpoint,
    without the asset id.
    A fixed "start", "end" or "prior" is refused for any automation, as every run would share it:
    describe the period each run covers with two of --start-offset, --end-offset and --duration instead,
    or leave the timing out to start at the run time, or, for a report, to cover the period since the last successful report.
    Each time the automation runs, jobs are queued (see `flexmeasures jobs run-automations`).

    Alternatively, pass an existing data source (--source) to reuse the forecaster
    and configuration stored on it.

    An automation that consumes what another automation produces can wait for it (--depends-on),
    so that each of its runs queues its jobs only once the other automation's latest run due at or before that time ended.

    Every forecaster and pipeline option that `flexmeasures add forecast` accepts is accepted here, too,
    but is left out of the help text above to keep it focused on the automation itself;
    run `flexmeasures add forecast --help` to see them.
    They only apply to forecast automations.
    A configuration option given on the command line overrides the same setting from --config,
    while a parameter from --parameters takes precedence over the matching command-line option.
    """
    try:
        handler = get_automation_handler(automation_type)
    except (ValueError, NotImplementedError) as e:
        available = ", ".join(get_automation_types())
        raise click.UsageError(f"{e} Available types: {available}.")
    dependencies = assemble_automation_dependencies(depends_on, allow_failure_of)

    # Only a forecast automation has a default generator:
    # a report automation has to name its reporter, and the service says so, while a schedule automation resolves its own.
    if generator_class is None and automation_type == "forecasting":
        generator_class = "TrainPredictPipeline"

    _check_report_template_use(template_name, automation_type, source)

    if automation_type in {"forecasting", "scheduling", "reporting"}:
        config, parameters = _assemble_forecaster_config_and_parameters(
            kwargs, source, config_file, parameters_file
        )
    else:
        config, parameters = _assemble_plugin_automation_payload(
            kwargs, source, generator_class, config_file, parameters_file
        )

    # An automation exists to record what it computes, so a dry run would render it pointless.
    # Popping the parameter also keeps it out of the parameters stored on the automation,
    # where a schedule trigger message would reject it as an unknown field.
    if automation_type in {"forecasting", "scheduling", "reporting"} and parameters.pop(
        "dry-run", False
    ):
        click.secho(
            "The dry-run option is not supported for automations, which exist to record what they compute.",
            **MsgStyle.ERROR,
        )
        raise click.Abort()

    if template_name is not None:
        generator_class, config, parameters = _apply_report_template(
            template_name, generator_class, config, parameters
        )
    if automation_type == "scheduling":
        # Only options actually given on the command line count: the forecaster and the
        # configuration options that were left out still show up here, with their defaults.
        forecast_options = _find_options_given_on_command_line(
            {
                "generator_class": "--data-generator",
                "source": "--source",
                "config_file": "--config",
                "edit_config": "--edit-config",
            },
            TrainPredictPipelineConfigSchema(),
        )
        if forecast_options:
            raise click.UsageError(
                f"{flexmeasures_inflection.join_words_into_a_list(forecast_options)} cannot be"
                " combined with --type scheduling: a schedule automation is not computed by a forecaster."
            )

    # The service validates the parameters by automation type (we store them serialized)
    try:
        automation, warnings = create_automation(
            asset=asset,
            name=name,
            cronstr=cronstr,
            timezone=timezone,
            automation_type=automation_type,
            active=not inactive,
            critical=critical,
            monitored=not unmonitored,
            max_dispatch_attempts=max_dispatch_attempts,
            dispatch_retry_delay=dispatch_retry_delay,
            max_job_retries=max_job_retries,
            job_retry_delay=job_retry_delay,
            parameters=parameters,
            generator_class=generator_class,
            config=config,
            source=source,
            origin="CLI",
            dependencies=dependencies,
        )
    except ValidationError as e:
        # The messages name the part of the request at fault, which is not always the parameters.
        abort_on_invalid_definition(f"{handler.result_noun} automation", e)
    except RecurringAutomationFixesAMoment as e:
        # A usage error: the automation cannot be defined this way, whatever the data says.
        raise click.UsageError(str(e))
    except AutomationSensorsUnknown as e:
        click.secho(str(e), **MsgStyle.ERROR)
        raise click.Abort()
    except ValueError as e:
        click.secho(str(e), **MsgStyle.ERROR)
        raise click.Abort()
    for warning in warnings:
        click.secho(f"Warning: {warning}", **MsgStyle.WARN)
    db.session.commit()
    click.secho(
        f"Successfully created {'inactive ' if inactive else ''}"
        f"{'critical ' if critical else ''}automation '{name}' (ID: {automation.id})"
        f" for {automation_type} on asset {asset.id}, recurring per cron string '{cronstr}' in timezone '{automation.timezone}'.",
        **MsgStyle.SUCCESS,
    )


@fm_add_data.command("schedule")
@with_appcontext
@click.option(
    "--sensor",
    "power_sensor",
    type=SensorIdField(),
    help="Create schedule for this sensor. Should be a power sensor. Follow up with the sensor's ID.",
)
@click.option(
    "--asset",
    "asset",
    type=AssetIdField(),
    help="Create schedule for this asset. The flex model arg then needs to be a list with an entry for each relevant device sensor. Follow up with the asset's ID.",
)
@click.option(
    "--start",
    "start",
    type=AwareDateTimeField(),
    required=True,
    help="Schedule starts at this datetime. Follow up with a timezone-aware datetime in ISO 6801 format.",
)
@click.option(
    "--duration",
    "duration",
    type=DurationField(),
    required=True,
    help="Duration of schedule, after --start. Follow up with a duration in ISO 6801 format, e.g. PT1H (1 hour) or PT45M (45 minutes).",
)
@click.option(
    "--resolution",
    "resolution",
    type=ResolutionField(),
    required=False,
    help=AssetTriggerSchema._declared_fields["resolution"].metadata["description"],
)
@click.option(
    "--prior",
    "belief_time",
    type=AwareDateTimeField(),
    required=False,
    help="Schedule with only information known prior to this datetime. If not set, defaults to now. Follow up with a timezone-aware datetime in ISO 6801 format.",
)
@click.option(
    "--soc-at-start",
    "soc_at_start",
    type=QuantityField("%", validate=validate.Range(min=0, max=1)),
    required=False,
    help="State of charge (e.g 32.8%, or 0.328) at the start of the schedule.",
)
@click.option(
    "--scheduler",
    "scheduler_class",
    default="StorageScheduler",
    type=click.STRING,
    help="Scheduler class registered in flexmeasures.data.models.planning.storage.",
)
@click.option(
    "--flex-context",
    "flex_context",
    type=JSONOrFile(),
    required=False,
    help="Asset FlexContext data, provided as a JSON string or a path to a JSON file.",
)
@click.option(
    "--flex-model",
    "flex_model",
    type=JSONOrFile(),
    required=False,
    help="Asset FlexModel data, provided as a JSON string or a path to a JSON file.",
)
@click.option(
    "--as-job",
    is_flag=True,
    help="Whether to queue a scheduling job instead of computing directly. "
    "To process the job, run a worker (on any computer, but configured to the same databases) to process the 'scheduling' queue. Defaults to False.",
)
@click.option(
    "--dry-run",
    "dry_run",
    is_flag=True,
    help="Add this flag to avoid saving the results to the database.",
)
def add_schedule(  # noqa C901
    power_sensor: Sensor,
    asset: GenericAsset,
    start: datetime,
    duration: timedelta,
    resolution: timedelta,
    belief_time: datetime,
    scheduler_class: str,
    soc_at_start: ur.Quantity,
    flex_context: str | None = None,
    flex_model: str | None = None,
    as_job: bool = False,
    dry_run: bool = False,
):
    """Create a new schedule for an asset.

    Current limitations:

    - Limited to power sensors (probably possible to generalize to non-electric assets)
    - Only supports datetimes on the hour or a multiple of the sensor resolution thereafter
    """
    if as_job and dry_run:
        click.secho(
            "The --as-job flag cannot be combined with --dry-run:"
            " a queued job runs on a worker, where the schedule that a dry run computes would be discarded unseen,"
            " and where it would be saved to the database, which is exactly what --dry-run asks it not to do."
            " Drop --as-job to compute the schedule here.",
            **MsgStyle.ERROR,
        )
        raise click.Abort()

    asset_or_sensor = None
    if not power_sensor and not asset:
        click.secho(
            "Either --sensor or --asset is required.",
            **MsgStyle.ERROR,
        )
        raise click.Abort()
    if power_sensor and asset:
        click.secho(
            "Do not supply both --sensor as well as --asset.",
            **MsgStyle.ERROR,
        )
        raise click.Abort()
    if asset:
        asset_or_sensor = asset
        if not isinstance(flex_model, list):
            click.secho(
                "When scheduling an asset, the flex-model is expected to be passed as a list, so that it can describe multiple devices.",
                **MsgStyle.ERROR,
            )
            raise click.Abort()
    else:
        asset_or_sensor = power_sensor
        if not isinstance(flex_model, dict):
            click.secho(
                "For scheduling one device (using the --sensor option), --flex-model should be a dict - the flex-model for the device.",
                **MsgStyle.ERROR,
            )
            raise click.Abort()
    scheduler_module = None

    if scheduler_class == "ProcessScheduler":
        scheduler_module = "flexmeasures.data.models.planning.process"
    elif scheduler_class == "StorageScheduler":
        scheduler_module = "flexmeasures.data.models.planning.storage"
        if soc_at_start:
            flex_model["soc-at-start"] = soc_at_start.to("%")

    scheduling_kwargs = dict(
        start=start,
        end=start + duration,
        belief_time=belief_time or server_now(),
        flex_model=flex_model,
        flex_context=flex_context,
        scheduler_specs={
            "module": scheduler_module,
            "class": scheduler_class,
        },
    )
    if resolution:
        scheduling_kwargs["resolution"] = resolution
    elif power_sensor:
        scheduling_kwargs["resolution"] = power_sensor.event_resolution
    # otherwise, the scheduler will infer the resolution from the asset's device sensors

    if as_job:
        job = create_scheduling_job(
            asset_or_sensor=asset_or_sensor,
            trigger={"origin": "CLI"},
            **scheduling_kwargs,
        )
        if job:
            click.secho(
                f"New scheduling job {job.id} has been added to the queue.",
                **MsgStyle.SUCCESS,
            )
    else:
        scheduling_result = make_schedule(
            asset_or_sensor=get_asset_or_sensor_ref(asset_or_sensor),
            dry_run=dry_run,
            **scheduling_kwargs,
        )
        n_computed = sum(
            output["num-computed-beliefs"] for output in scheduling_result["outputs"]
        )
        n_recorded = sum(
            output["num-recorded-beliefs"] for output in scheduling_result["outputs"]
        )
        if n_computed == 0:
            click.secho(
                "The scheduler computed no beliefs, so no new schedule was stored.",
                **MsgStyle.WARN,
            )
        else:
            if dry_run:
                reason = ", as this was a dry run"
            elif n_recorded < n_computed:
                reason = ", as the rest was already on record"
            else:
                reason = ""
            click.secho(
                f"Scheduling done: computed {n_computed}, recorded {n_recorded}{reason}.",
                **MsgStyle.SUCCESS,
            )


@fm_add_data.command("report")
@with_appcontext
@click.option(
    "--config",
    "config_file",
    required=False,
    type=click.File("r"),
    help="Path to the JSON or YAML file with the configuration of the reporter.",
)
@click.option(
    "--source",
    "source",
    required=False,
    type=DataSourceIdField(),
    help="DataSource ID of the `Reporter`.",
)
@click.option(
    "--parameters",
    "parameters_file",
    required=False,
    type=click.File("r"),
    help="Path to the JSON or YAML file with the report parameters (passed to the compute step).",
)
@click.option(
    "--reporter",
    "reporter_class",
    default=None,
    type=click.STRING,
    help="Reporter class registered in flexmeasures.data.models.reporting or in an available flexmeasures plugin"
    " (defaults to PandasReporter, or to the template's reporter if --template is given)."
    " Use the command `flexmeasures show reporters` to list all the available reporters.",
)
@click.option(
    "--template",
    "template_name",
    required=False,
    type=click.STRING,
    help="Name of a prepared report template to use as defaults for the reporter, config and parameters."
    " Any --config/--parameters files and other options override it."
    " Cannot be combined with --source, which already determines the reporter and configuration."
    " Use the command `flexmeasures show report-templates` to list all the available templates.",
)
@click.option(
    "--start",
    "start",
    type=AwareDateTimeField(),
    required=False,
    help="Report start time. `--start-offset` can be used instead. Follow up with a timezone-aware datetime in ISO 6801 format.",
)
@click.option(
    "--start-offset",
    "start_offset",
    type=str,
    required=False,
    help="Report start offset time from now. Use multiple Pandas offset strings separated by commas, e.g: -3D,DB,1W. Use DB or HB to offset to the begin of the day or hour, respectively.",
)
@click.option(
    "--end-offset",
    "end_offset",
    type=str,
    required=False,
    help="Report end offset time from now. Use multiple Pandas offset strings separated by commas, e.g: -3D,DB,1W. Use DB or HB to offset to the begin of the day or hour, respectively.",
)
@click.option(
    "--end",
    "end",
    type=AwareDateTimeField(),
    required=False,
    help="Report end time. `--end-offset` can be used instead. Follow up with a timezone-aware datetime in ISO 6801 format.",
)
@click.option(
    "--resolution",
    "resolution",
    type=ResolutionField(),
    required=False,
    help="Time resolution of the input time series to employ for the calculations. Follow up with a ISO 8601 duration string",
)
@click.option(
    "--output-file",
    "output_file_pattern",
    required=False,
    type=click.Path(),
    help="Format of the output file. Use dollar sign ($) to interpolate values among the following ones:"
    " now (current time), name (name of the output), sensor_id (id of the sensor), column (column of the output)."
    " Example: 'result_file_$name_$now.csv'. "
    "Use the `.csv` suffix to save the results as Comma Separated Values and `.xlsx` to export them as Excel sheets.",
)
@click.option(
    "--timezone",
    "timezone",
    required=False,
    help="Timezone as string, e.g. 'UTC' or 'Europe/Amsterdam' (defaults to the timezone of the sensor used to save the report)."
    "The timezone of the first output sensor (specified in the parameters) is taken as a default.",
)
@click.option(
    "--dry-run",
    "dry_run",
    is_flag=True,
    help="Add this flag to avoid saving the results to the database.",
)
@click.option(
    "--edit-config",
    "edit_config",
    is_flag=True,
    help="Add this flag to edit the configuration of the Reporter in your default text editor (e.g. nano).",
)
@click.option(
    "--edit-parameters",
    "edit_parameters",
    is_flag=True,
    help="Add this flag to edit the parameters passed to the Reporter in your default text editor (e.g. nano).",
)
@click.option(
    "--save-config/--no-save-config",
    "save_config",
    default=True,
    show_default=True,
    help="Whether to save the `config` in the attributes of the DataSource, which tells reports computed under different configs apart, and lets `--source` compute one again.",
)
@click.option(
    "--as-job",
    is_flag=True,
    help="Whether to queue a reporting job instead of computing directly. "
    "Process it with a worker on the 'reporting' queue.",
)
def add_report(  # noqa: C901
    reporter_class: str | None = None,
    template_name: str | None = None,
    source: DataSource | None = None,
    config_file: TextIOBase | None = None,
    parameters_file: TextIOBase | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    start_offset: str | None = None,
    end_offset: str | None = None,
    resolution: timedelta | None = None,
    output_file_pattern: Path | None = None,
    dry_run: bool = False,
    edit_config: bool = False,
    edit_parameters: bool = False,
    save_config: bool = True,
    timezone: str | None = None,
    as_job: bool = False,
):
    """
    Create a new report using the Reporter class and save the results
    to the database or export them as CSV or Excel file.
    """
    _reject_source_with_report_template(source, template_name)

    if as_job and (dry_run or output_file_pattern):
        click.secho(
            "The --as-job flag cannot be combined with --dry-run or --output-file:"
            " the job saves the report to the database only.",
            **MsgStyle.ERROR,
        )
        raise click.Abort()
    if as_job and not save_config:
        click.secho(
            "Saving the reporter config to its data source after all (required for --as-job).",
            **MsgStyle.WARN,
        )
        save_config = True

    config = dict()

    if config_file:
        config = _load_yaml_mapping(config_file, "--config")

    if edit_config:
        config = _normalize_yaml_mapping(
            launch_editor("/tmp/config.yml"), "--edit-config"
        )

    parameters = dict()

    if parameters_file:
        parameters = _load_yaml_mapping(parameters_file, "--parameters")

    if edit_parameters:
        parameters = _normalize_yaml_mapping(
            launch_editor("/tmp/parameters.yml"), "--edit-parameters"
        )

    if template_name is not None:
        reporter_class, config, parameters = _apply_report_template(
            template_name,
            reporter_class,
            config,
            parameters,
            user_provided_timing=any(
                timing_option is not None
                for timing_option in (start, end, start_offset, end_offset)
            ),
        )
    if reporter_class is None:
        reporter_class = "PandasReporter"

    # Offset fields in the parameters (e.g. from a template) serve as fallbacks for the CLI options
    start_offset = (
        start_offset if start_offset is not None else parameters.get("start-offset")
    )
    end_offset = end_offset if end_offset is not None else parameters.get("end-offset")
    parameters.pop("start-offset", None)
    parameters.pop("end-offset", None)

    _abort_on_unfilled_placeholders(config, parameters)

    # check if sensor is not provided in the `parameters` description
    if "output" not in parameters or len(parameters["output"]) == 0:
        click.secho(
            "At least one output sensor needs to be specified in the parameters description.",
            **MsgStyle.ERROR,
        )
        raise click.Abort()

    output = [Output().load(o) for o in parameters["output"]]

    # compute now in the timezone local to the output sensor
    if timezone is not None:
        check_timezone(timezone)

    tz = pytz.timezone(timezone if timezone else output[0]["sensor"].timezone)
    now = server_now().astimezone(tz)

    # apply offsets, if provided
    if start_offset is not None:
        if start is None:
            start = now
        try:
            start = apply_offset_chain(start, start_offset)
        except ValueError as e:
            raise click.BadParameter(str(e), param_hint="--start-offset")

    if end_offset is not None:
        if end is None:
            end = now
        try:
            end = apply_offset_chain(end, end_offset)
        except ValueError as e:
            raise click.BadParameter(str(e), param_hint="--end-offset")

    # the case of not getting --start or --start-offset
    if start is None:
        click.secho(
            "Either --start or --start-offset should be provided."
            " Trying to use the latest datapoint of the report sensor as the start time...",
            **MsgStyle.WARN,
        )

        # todo: get the oldest last_value among all the sensors
        last_value_datetime = db.session.execute(
            select(func.max(TimedBelief.event_start))
            .select_from(TimedBelief)
            .filter(TimedBelief.sensor_id == output[0]["sensor"].id)
        ).scalar_one_or_none()
        # If there's data saved to the reporter sensors
        if last_value_datetime is not None:
            start = last_value_datetime
        else:
            click.secho(
                "Could not find any data for the output sensors provided. Such data is needed to compute"
                " a sensible default start for the report, so setting a start explicitly would resolve this issue.",
                **MsgStyle.ERROR,
            )
            raise click.Abort()

    # the case of not getting --end or --end-offset
    if end is None:
        click.secho(
            "Either --end or --end-offset should be provided."
            " Trying to use the current time as the end...",
            **MsgStyle.WARN,
        )
        end = now

    click.echo(f"Report scope:\n\tstart: {start}\n\tend:   {end}")
    if end < start:
        click.secho(
            "Invalid report period (end must not precede start).",
            **MsgStyle.ERROR,
        )
        raise click.Abort()

    reporter = get_data_generator(
        source=source,
        model=reporter_class,
        config=config,
        save_config=save_config,
        data_generator_type=Reporter,
    )
    if reporter is None:
        if source is not None:
            click.secho(
                f"No reporter can be set up from data source {source.id} ({source.description})."
                " Pass the source of a report computed earlier, or name a reporter with --reporter instead.",
                **MsgStyle.ERROR,
            )
        else:
            click.secho(
                f"Reporter `{reporter_class}` is not available."
                " See `flexmeasures show reporters` for the reporters on this server.",
                **MsgStyle.ERROR,
            )
        raise click.Abort()

    if ("start" not in parameters) and (start is not None):
        parameters["start"] = start.isoformat()
    if ("end" not in parameters) and (end is not None):
        parameters["end"] = end.isoformat()
    if ("resolution" not in parameters) and (resolution is not None):
        parameters["resolution"] = duration_isoformat(resolution)

    reporter.set_job_trigger("CLI")

    if as_job:
        returns = reporter.compute(as_job=True, parameters=parameters)
        click.secho(
            f"Created reporting job {returns['job_id']} (the report will be saved to the database once processed).",
            **MsgStyle.SUCCESS,
        )
        return

    click.echo("Report computation is running...")

    def announce_computation(results: list[dict]) -> None:
        # Say what was computed before saving any of it, so that a save that fails still leaves this on screen.
        for result in results:
            if not result["data"].empty:
                click.secho(
                    f"Report computation done for sensor `{result['sensor']}`.",
                    **MsgStyle.SUCCESS,
                )
            else:
                click.secho(
                    f"Report computation done for sensor `{result['sensor']}`, but the report is empty.",
                    **MsgStyle.WARN,
                )
        if not dry_run:
            click.echo("Saving the report to the database...")

    # Save all outputs or none, unless running in dry mode, as every data generator's results are saved.
    results, saved = compute_and_save_report(
        reporter,
        parameters,
        persist=not dry_run,
        on_computed=announce_computation,
    )
    if not dry_run:
        db.session.commit()

    for i, result in enumerate(results):
        data = result["data"]
        sensor = result["sensor"]

        # The report was saved above, unless running in dry mode, so say what that save stored.
        if not dry_run:
            n_saved = saved[i]["n_rows"]
            n_computed = saved[i]["n_computed"]
            if n_saved and n_saved == n_computed:
                click.secho(
                    f"Success. Recorded {pluralize('belief', n_saved, include_count=True)} of the report for sensor `{sensor}` in the database.",
                    **MsgStyle.SUCCESS,
                )
            elif n_saved:
                click.secho(
                    f"Success. Recorded {n_saved} of the {pluralize('belief', n_computed, include_count=True)} computed for the report for sensor `{sensor}` in the database:"
                    " the rest was already on record or had no value.",
                    **MsgStyle.SUCCESS,
                )
            elif count_persistable_values(data):
                click.secho(
                    f"The report for sensor `{sensor}` repeats beliefs already on record, so nothing new was recorded (computed {n_computed}, recorded 0).",
                    **MsgStyle.SUCCESS,
                )
            else:
                click.secho(
                    f"Nothing was recorded for sensor `{sensor}`, as the report holds no values to record (computed {n_computed}, recorded 0)."
                    " This can happen when its inputs do not align on source and belief time.",
                    **MsgStyle.WARN,
                )
        else:
            click.echo(
                f"Not saving report for sensor `{sensor}` to the database  (because of --dry-run), but this is what I computed:\n{data}"
            )

        # if an output file path is provided, save the data
        if output_file_pattern:
            suffix = (
                str(output_file_pattern).split(".")[-1]
                if "." in str(output_file_pattern)
                else ""
            )
            template = Template(str(output_file_pattern))

            filename = template.safe_substitute(
                sensor_id=result["sensor"].id,
                name=result.get("name", ""),
                column=result.get("column", ""),
                reporter_class=reporter_class,
                now=now.strftime("%Y_%m_%dT%H%M%S"),
            )

            if suffix == "xlsx":  # save to EXCEL
                data.to_excel(filename)
                click.secho(
                    f"Success. The report for sensor `{sensor}` has been exported as EXCEL to the file `{filename}`",
                    **MsgStyle.SUCCESS,
                )

            elif suffix == "csv":  # save to CSV
                data.to_csv(filename)
                click.secho(
                    f"Success. The report for sensor `{sensor}` has been exported as CSV to the file `{filename}`",
                    **MsgStyle.SUCCESS,
                )

            else:  # default output format: CSV.
                click.secho(
                    f"File suffix not provided. Exporting results for sensor `{sensor}` as CSV to file {filename}",
                    **MsgStyle.WARN,
                )
                data.to_csv(filename)
        else:
            click.secho(
                "Success.",
                **MsgStyle.SUCCESS,
            )


def launch_editor(filename: str) -> dict:
    """Launch editor to create/edit a json object"""
    click.edit("{\n}", filename=filename)

    with open(filename, "r") as f:
        content = yaml.safe_load(f)
        if content is None:
            return dict()

        return content


def get_or_create_toy_asset(
    asset_name: str,
    asset_type: str,
    asset_types: dict[str, GenericAssetType],
    account_owner: Account,
    location: tuple[float, float],
    parent_asset_id: int | None = None,
    flex_context: dict | None = None,
    flex_model: dict | None = None,
    **asset_attributes,
) -> GenericAsset:
    asset_query = select(GenericAsset).filter_by(
        name=asset_name,
        account_id=account_owner.id,
    )
    if parent_asset_id is None:
        asset_query = asset_query.filter(GenericAsset.parent_asset_id.is_(None))
    else:
        asset_query = asset_query.filter_by(parent_asset_id=parent_asset_id)
    asset = db.session.execute(asset_query).scalar_one_or_none()

    if asset is not None:
        return asset

    asset_kwargs: Dict[str, Any] = {}
    if parent_asset_id is not None:
        asset_kwargs["parent_asset_id"] = parent_asset_id
    if flex_context is not None:
        asset_kwargs["flex_context"] = flex_context
    if flex_model is not None:
        asset_kwargs["flex_model"] = flex_model

    asset = GenericAsset(
        name=asset_name,
        generic_asset_type=asset_types[asset_type],
        owner=account_owner,
        latitude=location[0],
        longitude=location[1],
        attributes=asset_attributes,
        **asset_kwargs,
    )
    db.session.add(asset)
    db.session.flush()
    click.echo(f"Created {repr(asset)}")
    return asset


@fm_add_data.command("toy-account")
@with_appcontext
@click.option(
    "--kind",
    default="battery",
    type=click.Choice(["battery", "process", "reporter"]),
    help="What kind of toy account. Defaults to a battery.",
)
@click.option("--name", type=str, default="Toy Account", help="Name of the account")
@click.option(
    "--client-version",
    type=str,
    default=None,
    help="Set the flexmeasures-client-version attribute on the toy building asset.",
)
@click.option(
    "--shell-vars",
    is_flag=True,
    help=(
        "Print created toy account IDs as shell variable assignments. "
        "This suppresses the regular command output so scripts can use "
        '`eval "$(flexmeasures add toy-account --shell-vars)"`.'
    ),
)
def add_toy_account(kind: str, name: str, client_version: str | None, shell_vars: bool):
    """
    Create a toy account, for tutorials and trying things.
    """
    shell_var_output: dict[str, int] = {}
    stdout_context = redirect_stdout(StringIO()) if shell_vars else nullcontext()

    with stdout_context:
        asset_types = add_default_asset_types(db=db)
        location = (52.374, 4.88969)  # Amsterdam

        # make an account (if not exist)
        account = db.session.execute(
            select(Account).filter_by(name=name)
        ).scalar_one_or_none()
        if account:
            click.secho(
                f"Account '{account}' already exists. Skipping account creation. Use `flexmeasures delete account --id {account.id}` if you need to remove it.",
                **MsgStyle.WARN,
            )

        # make an account user (account-admin?)
        email = "toy-user@flexmeasures.io"
        user = db.session.execute(
            select(User).filter_by(email=email)
        ).scalar_one_or_none()
        if user is not None:
            click.secho(
                f"User with email {email} already exists in account {user.account.name}.",
                **MsgStyle.WARN,
            )
        else:
            user = create_user(
                email=email,
                check_email_deliverability=False,
                password="toy-password",
                user_roles=["account-admin"],
                account_name=name,
            )
            click.secho(
                f"Toy account {name} with user {user.email} created successfully. You might want to run `flexmeasures show account --id {user.account.id}`",
                **MsgStyle.SUCCESS,
            )

        db.session.commit()

        # add public day-ahead market (as sensor of transmission zone asset)
        nl_zone = add_transmission_zone_asset("NL", db=db)
        day_ahead_sensor = get_or_create_model(
            Sensor,
            name="day-ahead prices",
            generic_asset=nl_zone,
            unit="EUR/kWh",
            timezone="Europe/Amsterdam",
            event_resolution=timedelta(minutes=60),
            knowledge_horizon=(
                x_days_ago_at_y_oclock,
                {"x": 1, "y": 12, "z": "Europe/Paris"},
            ),
        )
        db.session.commit()
        click.secho(
            f"The sensor recording day-ahead prices is {day_ahead_sensor} (ID: {day_ahead_sensor.id}).",
            **MsgStyle.SUCCESS,
        )

        account_id = user.account_id
        account_owner = db.session.get(Account, account_id)
        shell_var_output["FM_TOY_ACCOUNT_ID"] = account_owner.id
        shell_var_output["FM_TOY_PRICE_SENSOR_ID"] = day_ahead_sensor.id

        def create_asset_with_one_sensor(
            asset_name: str,
            asset_type: str,
            sensor_name: str,
            unit: str = "kW",
            parent_asset_id: int | None = None,
            flex_context: dict | None = None,
            flex_model: dict | None = None,
            **asset_attributes,
        ):
            asset = get_or_create_toy_asset(
                asset_name=asset_name,
                asset_type=asset_type,
                asset_types=asset_types,
                account_owner=account_owner,
                location=location,
                parent_asset_id=parent_asset_id,
                flex_context=flex_context,
                flex_model=flex_model,
                **asset_attributes,
            )

            sensor_specs = dict(
                generic_asset=asset,
                unit=unit,
                timezone="Europe/Amsterdam",
                event_resolution=timedelta(minutes=15),
            )
            sensor = get_or_create_model(
                Sensor,
                name=sensor_name,
                **sensor_specs,
            )
            return sensor

        # create building asset
        building_asset = get_or_create_toy_asset(
            asset_name="toy-building",
            asset_type="building",
            asset_types=asset_types,
            account_owner=account_owner,
            location=location,
            flex_context={
                "site-power-capacity": "500 kVA",
                "consumption-price": {"sensor": day_ahead_sensor.id},
            },
        )
        if client_version:
            building_asset.attributes = {
                **(building_asset.attributes or {}),
                "flexmeasures-client-version": client_version,
            }
        db.session.flush()
        shell_var_output["FM_TOY_BUILDING_ASSET_ID"] = building_asset.id

        if kind == "battery":
            # create battery
            discharging_sensor = create_asset_with_one_sensor(
                "toy-battery",
                "battery",
                "discharging",
                parent_asset_id=building_asset.id,
                flex_model={
                    "power-capacity": "500 kVA",
                    "roundtrip-efficiency": "90%",
                    "soc-min": "0 kWh",
                    "soc-max": "450 kWh",
                },
            )

            # create solar
            production_sensor = create_asset_with_one_sensor(
                "toy-solar",
                "solar",
                "production",
                parent_asset_id=building_asset.id,
            )

            # add day-ahead price sensor and PV production sensor to show on the battery's asset page
            db.session.flush()
            battery = discharging_sensor.generic_asset
            battery.sensors_to_show = [
                {"title": "Prices", "plots": [{"sensor": day_ahead_sensor.id}]},
                {
                    "title": "Power flows",
                    "plots": [
                        {"sensors": [production_sensor.id, discharging_sensor.id]},
                    ],
                },
            ]

            # the site gets a similar dashboard (TODO: after #1801, add also capacity constraint)
            building_asset.sensors_to_show = [
                {
                    "title": "Prices",
                    "plots": [
                        {
                            "asset": building_asset.id,
                            "flex-context": "consumption-price",
                        }
                    ],
                },
                {
                    "title": "Power flows",
                    "plots": [
                        {"sensors": [production_sensor.id, discharging_sensor.id]},
                    ],
                },
            ]

            db.session.commit()

            click.secho(
                f"The sensor recording battery discharging is {discharging_sensor} (ID: {discharging_sensor.id}).",
                **MsgStyle.SUCCESS,
            )
            click.secho(
                f"The sensor recording solar forecasts is {production_sensor} (ID: {production_sensor.id}).",
                **MsgStyle.SUCCESS,
            )
            shell_var_output["FM_TOY_BATTERY_ASSET_ID"] = battery.id
            shell_var_output["FM_TOY_BATTERY_SENSOR_ID"] = discharging_sensor.id
            shell_var_output["FM_TOY_SOLAR_ASSET_ID"] = (
                production_sensor.generic_asset.id
            )
            shell_var_output["FM_TOY_SOLAR_SENSOR_ID"] = production_sensor.id
        elif kind == "process":
            inflexible_power = create_asset_with_one_sensor(
                "toy-process",
                "process",
                "Power (Inflexible)",
                flex_context={"consumption-price": {"sensor": day_ahead_sensor.id}},
            )

            breakable_power = create_asset_with_one_sensor(
                "toy-process",
                "process",
                "Power (Breakable)",
                flex_context={"consumption-price": {"sensor": day_ahead_sensor.id}},
            )

            shiftable_power = create_asset_with_one_sensor(
                "toy-process",
                "process",
                "Power (Shiftable)",
                flex_context={"consumption-price": {"sensor": day_ahead_sensor.id}},
            )

            db.session.flush()

            process = shiftable_power.generic_asset
            process.sensors_to_show = [
                {"title": "Prices", "plots": [{"sensor": day_ahead_sensor.id}]},
                {"title": "Inflexible", "plots": [{"sensor": inflexible_power.id}]},
                {"title": "Breakable", "plots": [{"sensor": breakable_power.id}]},
                {"title": "Shiftable", "plots": [{"sensor": shiftable_power.id}]},
            ]

            db.session.commit()

            click.secho(
                f"The sensor recording the power of the inflexible load is {inflexible_power} (ID: {inflexible_power.id}).",
                **MsgStyle.SUCCESS,
            )
            click.secho(
                f"The sensor recording the power of the breakable load is {breakable_power} (ID: {breakable_power.id}).",
                **MsgStyle.SUCCESS,
            )
            click.secho(
                f"The sensor recording the power of the shiftable load is {shiftable_power} (ID: {shiftable_power.id}).",
                **MsgStyle.SUCCESS,
            )
            shell_var_output["FM_TOY_PROCESS_ASSET_ID"] = process.id
            shell_var_output["FM_TOY_PROCESS_INFLEXIBLE_SENSOR_ID"] = (
                inflexible_power.id
            )
            shell_var_output["FM_TOY_PROCESS_BREAKABLE_SENSOR_ID"] = breakable_power.id
            shell_var_output["FM_TOY_PROCESS_SHIFTABLE_SENSOR_ID"] = shiftable_power.id
        elif kind == "reporter":
            # Part A) of tutorial IV
            grid_connection_capacity = get_or_create_model(
                Sensor,
                name="grid connection capacity",
                generic_asset=building_asset,
                timezone="Europe/Amsterdam",
                event_resolution="P1Y",
                unit="kW",
            )
            db.session.commit()

            click.secho(
                f"The sensor storing the grid connection capacity of the building is {grid_connection_capacity} (ID: {grid_connection_capacity.id}).",
                **MsgStyle.SUCCESS,
            )

            local_timezone = pytz.timezone(grid_connection_capacity.timezone)
            tomorrow = server_now().astimezone(local_timezone).date() + timedelta(
                days=1
            )
            start_year = local_timezone.localize(datetime(tomorrow.year, 1, 1))

            belief = TimedBelief(
                event_start=start_year,
                belief_time=server_now(),
                event_value=500,
                source=get_or_create_source(user),
                sensor=grid_connection_capacity,
            )

            db.session.add(belief)
            db.session.commit()

            headroom = create_asset_with_one_sensor(
                "toy-battery",
                "battery",
                "headroom",
                parent_asset_id=building_asset.id,
            )

            db.session.commit()

            click.secho(
                f"The sensor storing the headroom is {headroom} (ID: {headroom.id}).",
                **MsgStyle.SUCCESS,
            )
            shell_var_output["FM_TOY_GRID_CAPACITY_SENSOR_ID"] = (
                grid_connection_capacity.id
            )
            shell_var_output["FM_TOY_HEADROOM_SENSOR_ID"] = headroom.id

            for name in ["Inflexible", "Breakable", "Shiftable"]:
                loss_sensor = create_asset_with_one_sensor(
                    "toy-process", "process", f"costs ({name})", unit="EUR"
                )

                db.session.commit()
                click.secho(
                    f"The sensor storing the loss is {loss_sensor} (ID: {loss_sensor.id}).",
                    **MsgStyle.SUCCESS,
                )
                shell_var_output[f"FM_TOY_PROCESS_{name.upper()}_COST_SENSOR_ID"] = (
                    loss_sensor.id
                )

            reporter = ProfitOrLossReporter(
                consumption_price_sensor=day_ahead_sensor,
                loss_is_positive=True,
            )
            ds = reporter.data_source
            db.session.commit()

            click.secho(
                f"Reporter `ProfitOrLossReporter` saved with the day ahead price sensor in the `DataSource` (id={ds.id})",
                **MsgStyle.SUCCESS,
            )
            shell_var_output["FM_TOY_PROFIT_OR_LOSS_REPORTER_SOURCE_ID"] = ds.id

    if shell_vars:
        for variable_name, variable_value in shell_var_output.items():
            click.echo(f"{variable_name}={variable_value}")


def check_timezone(timezone):
    try:
        pytz.timezone(timezone)
    except pytz.UnknownTimeZoneError:
        click.secho("Timezone %s is unknown!" % timezone, **MsgStyle.ERROR)
        raise click.Abort()


def check_errors(errors: dict[str, list[str]]):
    if errors:
        click.secho(
            f"Please correct the following errors:\n{errors}.\n Use the --help flag to learn more.",
            **MsgStyle.ERROR,
        )
        raise click.Abort()


def parse_source(source):
    if source.isdigit():
        _source = get_source_or_none(int(source))
        if not _source:
            click.secho(f"Failed to find source {source}.", **MsgStyle.ERROR)
            raise click.Abort()
    else:
        _source = get_or_create_source(source, source_type="CLI script")
    return _source


def _assemble_plugin_automation_payload(
    kwargs, source, generator_class, config_file, parameters_file
):
    """Load plugin payloads without the hidden forecasting option defaults."""
    # Custom handlers validate their own schemas, so forecast defaults must not enter their payloads.
    config = _load_yaml_mapping(config_file, "--config") if config_file else {}
    parameters = (
        _load_yaml_mapping(parameters_file, "--parameters") if parameters_file else {}
    )
    # A plugin type decides for itself when its runs compute, so the window options would go nowhere.
    # Say so, rather than accept an automation that quietly ignores the timing it was given.
    window_options = {
        "--start-offset": kwargs.get("start_offset"),
        "--end-offset": kwargs.get("end_offset"),
        "--duration": kwargs.get("duration"),
    }
    given_window_options = [
        option for option, value in window_options.items() if value is not None
    ]
    if given_window_options:
        raise click.UsageError(
            f"{flexmeasures_inflection.join_words_into_a_list(given_window_options)} cannot be used with"
            " a plugin automation type: such a type says for itself which period each of its runs covers."
        )
    supplied_forecast_options = [
        option
        for option in _find_options_given_on_command_line(
            {}, TrainPredictPipelineConfigSchema()
        )
        + _find_options_given_on_command_line({}, ForecasterParametersSchema())
        if option not in window_options
    ]
    if supplied_forecast_options:
        raise click.UsageError(
            "Forecast-specific options cannot be used with plugin automation types. "
            "Pass the plugin configuration and parameters with --config and --parameters."
        )
    if source is not None and (generator_class is not None or config_file is not None):
        raise click.UsageError(
            "--source cannot be combined with --data-generator or --config. "
            "The source already determines the generator and its configuration."
        )
    return config, parameters


@fm_add_data.command("connector")
@with_appcontext
@click.option(
    "--name",
    type=str,
    required=True,
    help="Name of the connector, as the connector pages show it.",
)
@click.option(
    "--asset",
    "asset",
    type=GenericAssetIdField(),
    required=True,
    help="ID of the asset whose devices the connector pairs. On pairing, the connector gets a user in the asset's organisation, as a member.",
)
@click.option(
    "--code-ttl",
    "code_ttl",
    type=click.IntRange(min=1, max=24 * 60),
    default=15,
    show_default=True,
    help="Minutes the installation code is valid.",
)
def add_connector(name: str, asset: GenericAsset, code_ttl: int):
    """Register a connector daemon, which pairs with this server by the installation code printed here, and then checks in.

    The code is shown once; start the connector with this server's address (FLEXMEASURES_CONNECTOR_LINK_ORIGIN) and the code.
    """
    from flexmeasures.data.services.connector_pairing import create_registration

    try:
        registration, code = create_registration(
            name, asset, ttl=timedelta(minutes=code_ttl)
        )
    except ValueError as exc:
        raise click.ClickException(str(exc))
    db.session.commit()
    _print_installation_code(registration, code)


@fm_add_data.command("connector-installation-code")
@with_appcontext
@click.option(
    "--connector",
    "slug",
    type=str,
    required=True,
    help="Slug of the registered connector, as in its page's address (/connectors/<slug>).",
)
@click.option(
    "--code-ttl",
    "code_ttl",
    type=click.IntRange(min=1, max=24 * 60),
    default=15,
    show_default=True,
    help="Minutes the installation code is valid.",
)
def add_connector_installation_code(slug: str, code_ttl: int):
    """Hand out a new installation code for a registered connector, such as one which lost its token; pairing with it replaces the connector's token."""
    from flexmeasures.data.services.connector_pairing import (
        new_installation_code,
        registration_by_slug,
    )

    registration = registration_by_slug(slug)
    if registration is None:
        raise click.ClickException(f"No connector '{slug}' is registered.")
    code = new_installation_code(registration, ttl=timedelta(minutes=code_ttl))
    db.session.commit()
    _print_installation_code(registration, code)


def _print_installation_code(registration, code) -> None:
    origin = app.config.get("FLEXMEASURES_CONNECTOR_LINK_ORIGIN")
    click.secho(
        f"Connector '{registration.name}' (slug {registration.slug}, ID {registration.id}) for organisation '{registration.account.name}'.",
        **MsgStyle.SUCCESS,
    )
    click.echo(f"Installation code: {code.code}")
    click.echo(f"Valid until: {code.expires_at.isoformat()}")
    if origin:
        click.echo(f"FlexMeasures address: {origin}")
    else:
        click.secho(
            "FLEXMEASURES_CONNECTOR_LINK_ORIGIN is not set, so connectors cannot pair with this server yet.",
            **MsgStyle.WARN,
        )


app.cli.add_command(fm_add_data)
