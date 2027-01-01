"""CLI commands for editing data."""

from __future__ import annotations

from datetime import datetime, timedelta
from io import TextIOBase

import click
import pandas as pd
from timely_beliefs import BeliefsDataFrame, NominalDuration
from timely_beliefs.beliefs.utils import select_most_recent_belief
from flask import current_app as app
from flask.cli import with_appcontext
from marshmallow import ValidationError
import json
from flexmeasures.api.common.schemas.sensor_data import downsampling_method
from flexmeasures.api.common.schemas.users import UserIdField
from flexmeasures.data.models.user import Account, Plan, User
from flexmeasures.data.schemas.account import AccountIdField
from sqlalchemy import delete, select

from flexmeasures import Sensor, Asset
from flexmeasures.data import db
from flexmeasures.data.queries.generic_assets import asset_is_in_subtree
from flexmeasures.data.schemas.attributes import (
    validate_cell_method_fits_resolution,
    validate_special_attributes,
)
from flexmeasures.data.schemas import AssetIdField
from flexmeasures.data.schemas.sensors import SensorIdField
from flexmeasures.data.models.generic_assets import GenericAsset
from flexmeasures.data.models.automations import Automation
from flexmeasures.data.models.audit_log import AssetAuditLog, AuditLog
from flexmeasures.data.schemas.automations import (
    MAX_DISPATCH_ATTEMPTS,
    MAX_JOB_RETRIES,
    AutomationIdField,
    CronField,
    RetryDelayField,
)
from flexmeasures.data.schemas.times import TimezoneField
from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.schemas.sources import DataSourceIdField
from flexmeasures.data.services.automations import (
    UNCHANGED,
    AssignedRunUserLacksAccess,
    AutomationSensorsUnknown,
    run_user_problem,
    update_automation,
)
from flexmeasures.data.services.connector_pairing import (
    hand_over_connectors,
    registrations,
)
from flexmeasures.data.services.generic_assets import cross_account_parent_warning
from flexmeasures.data.services.plan_quotas import get_organisations_over_plan_quotas
from flexmeasures.data.models.time_series import TimedBelief
from flexmeasures.data.queries.utils import event_end
from flexmeasures.data.utils import save_to_db
from flexmeasures.cli.utils import (
    LoggedClickExceptionGroup,
    MsgStyle,
    DeprecatedOption,
    DeprecatedOptionsCommand,
    abort,
    abort_on_invalid_definition,
    assemble_automation_dependencies,
    parse_event_resolution,
    validate_rate_limit_cli,
    warn_plan_quota_restrictions,
)
from flexmeasures.utils.flexmeasures_inflection import pluralize
from flexmeasures.utils.time_utils import (
    duration_isoformat,
    floor_to_event_start,
    typical_length,
)
from flexmeasures.utils.secrets_utils import store_account_secret, store_asset_secret


def _resolve_secret_path(
    secret: str | None, secret_path_parts: tuple[str, ...]
) -> str | tuple[str, ...]:
    """Normalize CLI secret path arguments to a utility-friendly path."""
    if secret is not None and secret_path_parts:
        raise ValueError("Pass either --secret or --secret-path, not both.")
    if secret is None and not secret_path_parts:
        raise ValueError("Pass either --secret or --secret-path.")
    if len(secret_path_parts) > 2:
        raise ValueError("Pass --secret-path at most twice.")
    if secret_path_parts:
        return secret_path_parts
    assert secret is not None
    return secret


# What an option of `OrDefault` gives for the value 'default'.
DEFAULT = object()


def _retry_setting(value):
    """Turn the value of an `OrDefault` option into what `update_automation` takes: UNCHANGED when it was left out, and None for 'default'."""
    if value is None:
        return UNCHANGED
    if value is DEFAULT:
        return None
    return value


class OrDefault(click.ParamType):
    """A click type that takes the value 'default', besides the values of the type it wraps."""

    def __init__(self, wrapped: click.ParamType):
        self.wrapped = wrapped
        self.name = f"{getattr(wrapped, 'name', 'value')} or 'default'"

    def convert(self, value, param, ctx):
        if value is DEFAULT or (isinstance(value, str) and value == "default"):
            return DEFAULT
        return self.wrapped.convert(value, param, ctx)


@click.group("edit", cls=LoggedClickExceptionGroup)
def fm_edit_data():
    """FlexMeasures: Edit data."""


@fm_edit_data.command("automation")
@with_appcontext
@click.option(
    "--id",
    "automation",
    required=True,
    type=AutomationIdField(),
    help="ID of the automation to edit.",
)
@click.option(
    "--name",
    "name",
    required=False,
    type=click.STRING,
    help="New name of the automation.",
)
@click.option(
    "--cron",
    "cronstr",
    required=False,
    type=CronField(),
    help="New recurrence as a standard five-field cron expression, interpreted in the automation timezone.",
)
@click.option(
    "--timezone",
    "timezone",
    required=False,
    type=TimezoneField(),
    help='New IANA timezone in which to interpret the cron recurrence, e.g. "Europe/Amsterdam".',
)
@click.option(
    "--activate/--deactivate",
    "active",
    default=None,
    help="Activate or deactivate the automation.",
)
@click.option(
    "--depends-on",
    "depends_on",
    multiple=True,
    type=AutomationIdField(),
    help="ID of an automation whose runs each run of this one waits for: its latest run due at or before the run's own time."
    " Replaces the automations it waited for. Repeat to wait for several automations.",
)
@click.option(
    "--allow-failure-of",
    "allow_failure_of",
    multiple=True,
    type=AutomationIdField(),
    help="ID of an automation given with --depends-on whose failed (or missed) run should not stop this automation's run."
    " Repeat for several.",
)
@click.option(
    "--no-dependencies",
    "no_dependencies",
    is_flag=True,
    help="Stop waiting for other automations.",
)
@click.option(
    "--parameters",
    "parameters_file",
    required=False,
    type=click.File("r"),
    help="Path to a JSON or YAML file with new parameters, replacing the current ones as a whole.",
)
@click.option(
    "--data-generator",
    "generator_class",
    required=False,
    type=click.STRING,
    help="Class of a new data generator. Leaving out --config keeps the current configuration.",
)
@click.option(
    "--config",
    "config_file",
    required=False,
    type=click.File("r"),
    help="Path to a JSON or YAML file with a new configuration for the data generator, replacing the current one as a whole."
    " The automation moves to the data source storing it, and the old data source is left as it is.",
)
@click.option(
    "--source",
    "source",
    required=False,
    type=DataSourceIdField(),
    help="ID of an existing data source to move the automation to."
    " Its class and configuration are read from the source, so --data-generator and --config cannot be combined with it.",
)
@click.option(
    "--run-as",
    "run_as",
    required=False,
    type=UserIdField(),
    help="ID of the user to run the automation as from now on: every run checks that user's access to the asset and its sensors."
    " See `flexmeasures show automations` for whom it runs as now.",
)
@click.option(
    "--critical/--not-critical",
    "critical",
    default=None,
    help="Mark the automation as critical to your organisation, or no longer critical."
    " A failed run of a critical automation is handed to the critical-automation-failure hooks.",
)
@click.option(
    "--monitored/--unmonitored",
    "monitored",
    default=None,
    help="Whether `flexmeasures monitor automations` reports the automation's failed runs.",
)
@click.option(
    "--max-dispatch-attempts",
    "max_dispatch_attempts",
    type=OrDefault(click.IntRange(1, MAX_DISPATCH_ATTEMPTS)),
    default=None,
    help="How often a runner may try to queue the jobs of one scheduled run, the first try included."
    " Pass 'default' to go back to the default of 5."
    " An automation of a plugin's type can only set this if the plugin declares its runs safe to queue again.",
)
@click.option(
    "--dispatch-retry-delay",
    "dispatch_retry_delay",
    type=OrDefault(RetryDelayField()),
    default=None,
    help="How long to wait before trying again to queue a run's jobs, as an ISO 8601 duration, such as PT10M."
    " Pass 'default' to wait longer after each try again, up to an hour."
    " An automation of a plugin's type can only set this if the plugin declares its runs safe to queue again.",
)
@click.option(
    "--max-job-retries",
    "max_job_retries",
    type=OrDefault(click.IntRange(0, MAX_JOB_RETRIES)),
    default=None,
    help="How often a failed job of a scheduled run is queued again, until the automation's next run is due."
    " Pass 0 or 'default' to only retry a job that lost its worker, or its connection to the database or Redis, which is retried once or twice in any case.",
)
@click.option(
    "--job-retry-delay",
    "job_retry_delay",
    type=OrDefault(RetryDelayField()),
    default=None,
    help="How long a failed job waits before it is queued again, as an ISO 8601 duration, such as PT10M."
    " Pass 'default' to wait 1 minute again.",
)
def edit_automation(
    automation: Automation,
    name: str | None = None,
    cronstr: str | None = None,
    timezone: str | None = None,
    active: bool | None = None,
    depends_on: tuple[Automation, ...] = (),
    allow_failure_of: tuple[Automation, ...] = (),
    no_dependencies: bool = False,
    parameters_file: TextIOBase | None = None,
    generator_class: str | None = None,
    config_file: TextIOBase | None = None,
    source: DataSource | None = None,
    run_as: User | None = None,
    critical: bool | None = None,
    monitored: bool | None = None,
    max_dispatch_attempts=None,
    dispatch_retry_delay=None,
    max_job_retries=None,
    job_retry_delay=None,
):
    """Edit an automation.

    \b
    Examples
      flexmeasures edit automation --id 4 --cron "0 7 * * *"
      flexmeasures edit automation --id 4 --parameters forecast-parameters.yml
      flexmeasures edit automation --id 4 --config forecaster-config.yml
      flexmeasures edit automation --id 4 --run-as 2
      flexmeasures edit automation --id 4 --depends-on 3
      flexmeasures edit automation --id 4 --max-job-retries 2 --job-retry-delay PT10M

    New parameters, a new data generator or config, or another data source are validated as on creation.
    A new configuration moves the automation to the data source storing it,
    because other automations may share the old one, and what was computed under it was computed with its configuration.
    A schedule automation's data source follows from the asset, so it accepts new --parameters only.
    The CLI is trusted, so an edit is not checked against anyone's access.
    Still, an edit of what the automation computes, or of whom it runs as, is refused when that user could not run it,
    as every run would then be refused; pass --run-as in the same command to run it as someone who may.
    Other edits only warn about this.
    """
    from flexmeasures.cli.data_add import _load_yaml_mapping

    if no_dependencies and (depends_on or allow_failure_of):
        raise click.UsageError(
            "--no-dependencies cannot be combined with --depends-on or --allow-failure-of."
        )
    if allow_failure_of and not depends_on:
        raise click.UsageError(
            "--allow-failure-of needs --depends-on, as it replaces all the automations this one waits for."
        )
    if no_dependencies:
        dependencies: list[dict] | None = []
    elif depends_on:
        dependencies = assemble_automation_dependencies(depends_on, allow_failure_of)
    else:
        dependencies = None
    # An option left out leaves the setting as it is, and 'default' restores its default.
    retry_settings = {
        name: _retry_setting(value)
        for name, value in dict(
            max_dispatch_attempts=max_dispatch_attempts,
            dispatch_retry_delay=dispatch_retry_delay,
            max_job_retries=max_job_retries,
            job_retry_delay=job_retry_delay,
        ).items()
    }
    try:
        changes = update_automation(
            automation,
            name=name,
            cronstr=cronstr,
            timezone=timezone,
            active=active,
            critical=critical,
            monitored=monitored,
            parameters=(
                _load_yaml_mapping(parameters_file, "--parameters")
                if parameters_file
                else None
            ),
            generator_class=generator_class,
            config=_load_yaml_mapping(config_file, "--config") if config_file else None,
            source=source,
            origin="CLI",
            run_as_user_id=run_as.id if run_as is not None else None,
            dependencies=dependencies,
            **retry_settings,
        )
    except AssignedRunUserLacksAccess as e:
        db.session.rollback()
        abort(
            f"Automation {automation.id} was not changed, as the user named with --run-as could not run it: {e.refusal}"
        )
    except ValidationError as e:
        # The messages name the part of the definition at fault, which is not always the parameters.
        db.session.rollback()
        abort_on_invalid_definition("automation", e)
    except (AutomationSensorsUnknown, ValueError) as e:
        db.session.rollback()
        abort(str(e))
    if not changes:
        click.secho("Nothing to change.", **MsgStyle.WARN)
        return
    problem = run_user_problem(automation)
    run_as_hint = f"Run it as someone who may with `flexmeasures edit automation --id {automation.id} --run-as <user id>`."
    # A user named with --run-as who could not run it was refused already, while updating.
    changes_what_runs = any(
        given is not None
        for given in (parameters_file, generator_class, config_file, source)
    )
    if problem is not None and changes_what_runs:
        db.session.rollback()
        abort(
            f"Automation {automation.id} was not changed, as every run would be refused: {problem}"
            f" Pass --run-as <user id> in the same command to run it as someone who may."
        )
    db.session.commit()
    click.secho(
        f"Successfully updated automation '{automation.name}' (ID: {automation.id}): {'; '.join(changes)}.",
        **MsgStyle.SUCCESS,
    )
    if problem is not None:
        click.secho(
            f"Warning: the runs of this automation will be refused: {problem} {run_as_hint}",
            **MsgStyle.WARN,
        )


# Plan fields which may be cleared back to NULL (meaning: server-wide behaviour applies)
CLEARABLE_PLAN_FIELDS = [
    "default-rate-limit",
    "trigger-rate-limit",
    "max-users",
    "max-assets",
    "max-clients",
]


@fm_edit_data.command("plan")
@with_appcontext
@click.option(
    "--id",
    "plan_id",
    required=True,
    type=int,
    help="ID of the plan to edit (see `flexmeasures show plans`).",
)
@click.option("--name", help="Rename the plan to this name.")
@click.option(
    "--default-rate-limit",
    callback=validate_rate_limit_cli,
    help="How often accounts on this plan may call any API endpoint, e.g. '1000 per minute'."
    " Pass 'unlimited' to exempt them.",
)
@click.option(
    "--trigger-rate-limit",
    callback=validate_rate_limit_cli,
    help="How often accounts on this plan may trigger a schedule or forecast, e.g. '60 per 5 minutes'."
    " Pass 'unlimited' to exempt them.",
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
@click.option(
    "--legacy/--no-legacy",
    default=None,
    help="Retire this plan (or bring it back). A legacy plan keeps applying to the accounts already on it,"
    " but is no longer offered when assigning a plan.",
)
@click.option(
    "--clear",
    "fields_to_clear",
    multiple=True,
    type=click.Choice(CLEARABLE_PLAN_FIELDS),
    help="Clear the given field, so that accounts on this plan fall back to the server-wide behaviour."
    " Repeat to clear several fields.",
)
def edit_plan(
    plan_id: int,
    name: str | None,
    default_rate_limit: str | None,
    trigger_rate_limit: str | None,
    max_users: int | None,
    max_assets: int | None,
    max_clients: int | None,
    legacy: bool | None,
    fields_to_clear: tuple[str, ...],
):
    """
    Edit a plan's name, rate limits and quotas, retire it, or clear fields back to the server defaults.

    Only the fields you pass are changed. A plan usually reflects a contractual agreement,
    so consider retiring a plan (--legacy) and creating a new one, rather than editing one
    on which there are already accounts.
    """
    # Serialise plan edits so the audit record reflects the values being replaced.
    plan = db.session.get(
        Plan, plan_id, populate_existing=True, with_for_update={"key_share": True}
    )
    if plan is None:
        abort(f"Plan with ID {plan_id} does not exist.")
    if name is not None and name != plan.name:
        plan_with_that_name = db.session.execute(
            select(Plan).filter_by(name=name)
        ).scalar_one_or_none()
        if plan_with_that_name is not None:
            abort(f"Plan '{name}' (ID: {plan_with_that_name.id}) already exists.")

    updates = {
        "name": name,
        "default_rate_limit": default_rate_limit,
        "trigger_rate_limit": trigger_rate_limit,
        "max_users": max_users,
        "max_assets": max_assets,
        "max_clients": max_clients,
        "legacy": legacy,
    }
    updates = {field: value for field, value in updates.items() if value is not None}
    for field in fields_to_clear:
        field_attr = field.replace("-", "_")
        if field_attr in updates:
            abort(f"Cannot both set and clear {field}.")
        updates[field_attr] = None
    if not updates:
        abort("Nothing to edit. Pass at least one field to change.")
    tightened_quotas = {
        field: updates[field]
        for field in ("max_users", "max_assets", "max_clients")
        if field in updates
        and updates[field] is not None
        and (getattr(plan, field) is None or updates[field] < getattr(plan, field))
    }
    if tightened_quotas:
        warn_plan_quota_restrictions(editing=True)
        new_limits = {
            field.removeprefix("max_"): limit
            for field, limit in tightened_quotas.items()
        }
        for line in get_organisations_over_plan_quotas(db.session, plan, new_limits):
            click.secho(f"Warning: {line}", **MsgStyle.WARN)
    AuditLog.add_records_for_plan_update(plan, updates)
    for field, value in updates.items():
        setattr(plan, field, value)
    db.session.commit()

    click.secho(
        f"Plan '{plan.name}' (ID: {plan.id}) successfully edited: {', '.join(updates)}.",
        **MsgStyle.SUCCESS,
    )


@fm_edit_data.command("reset-rate-limit")
@with_appcontext
@click.option(
    "--account",
    required=True,
    type=AccountIdField(),
    help="ID of the account whose rate limits to reset.",
)
@click.option(
    "--limit",
    "limit_name",
    type=click.Choice(["trigger", "default"]),
    help="Reset only this limit: the trigger limit (on schedules and forecasts), or the default limit (on all API requests)."
    " Both are reset if you leave this out.",
)
def reset_rate_limit(account: Account, limit_name: str | None):
    """
    Reset an account's rate limits, so that its requests are accepted again straight away.

    Use this when an account ran into a rate limit and its integration has been fixed,
    so that it does not have to wait out the rest of the window.
    """
    from flexmeasures.api.common.rate_limiting import limiter, reset_rate_limits

    if not limiter.enabled:
        abort(
            "Rate limiting is turned off on this server, so there is nothing to reset."
        )
    limit_names = [limit_name] if limit_name else ["trigger", "default"]
    reset = reset_rate_limits(account, limit_names)
    skipped = [name for name in limit_names if name not in reset]
    if skipped:
        click.secho(
            f"Account '{account.name}' (ID: {account.id}) is exempt from the {' and '.join(skipped)} rate {pluralize('limit', len(skipped))}, so there was nothing to reset there.",
            **MsgStyle.WARN,
        )
    if reset:
        click.secho(
            f"Reset the {' and '.join(reset)} rate {pluralize('limit', len(reset))} of account '{account.name}' (ID: {account.id}).",
            **MsgStyle.SUCCESS,
        )


@fm_edit_data.command("attribute")
@with_appcontext
@click.option(
    "--account",
    "accounts",
    required=False,
    multiple=True,
    type=AccountIdField(),
    help="Add/edit attribute to this account. Follow up with the account's ID.",
)
@click.option(
    "--asset",
    "--asset-id",
    "assets",
    required=False,
    multiple=True,
    type=AssetIdField(),
    cls=DeprecatedOption,
    deprecated=["--asset-id"],
    preferred="--asset",
    help="Add/edit attribute to this asset. Follow up with the asset's ID.",
)
@click.option(
    "--sensor",
    "--sensor-id",
    "sensors",
    required=False,
    multiple=True,
    type=SensorIdField(),
    cls=DeprecatedOption,
    deprecated=["--sensor-id"],
    preferred="--sensor",
    help="Add/edit attribute to this sensor. Follow up with the sensor's ID.",
)
@click.option(
    "--attribute",
    "attribute_key",
    required=True,
    help="Add/edit this attribute. Follow up with the name of the attribute.",
)
@click.option(
    "--float",
    "attribute_float_value",
    required=False,
    type=float,
    help="Set the attribute to this float value.",
)
@click.option(
    "--bool",
    "attribute_bool_value",
    required=False,
    type=bool,
    help="Set the attribute to this bool value.",
)
@click.option(
    "--str",
    "attribute_str_value",
    required=False,
    type=str,
    help="Set the attribute to this string value.",
)
@click.option(
    "--int",
    "attribute_int_value",
    required=False,
    type=int,
    help="Set the attribute to this integer value.",
)
@click.option(
    "--list",
    "attribute_list_value",
    required=False,
    type=str,
    help="Set the attribute to this list value. Pass a string with a JSON-parse-able list representation, e.g. '[1,\"a\"]'.",
)
@click.option(
    "--dict",
    "attribute_dict_value",
    required=False,
    type=str,
    help="Set the attribute to this dict value. Pass a string with a JSON-parse-able dict representation, e.g. '{1:\"a\"}'.",
)
@click.option(
    "--null",
    "attribute_null_value",
    required=False,
    is_flag=True,
    default=False,
    help="Set the attribute to a null value.",
)
def edit_attribute(
    attribute_key: str,
    accounts: list[Account],
    assets: list[GenericAsset],
    sensors: list[Sensor],
    attribute_null_value: bool,
    attribute_float_value: float | None = None,
    attribute_bool_value: bool | None = None,
    attribute_str_value: str | None = None,
    attribute_int_value: int | None = None,
    attribute_list_value: str | None = None,
    attribute_dict_value: str | None = None,
):
    """Edit (or add) an asset attribute or sensor attribute."""

    if not accounts and not assets and not sensors:
        raise ValueError(
            "Missing flag: pass at least one --account, --asset or --sensor."
        )

    # Parse attribute value
    attribute_value = parse_attribute_value(
        attribute_float_value=attribute_float_value,
        attribute_bool_value=attribute_bool_value,
        attribute_str_value=attribute_str_value,
        attribute_int_value=attribute_int_value,
        attribute_list_value=attribute_list_value,
        attribute_dict_value=attribute_dict_value,
        attribute_null_value=attribute_null_value,
    )

    # Some attributes with special in meaning in FlexMeasures must pass validation
    validate_special_attributes(attribute_key, attribute_value)
    if attribute_key == "cell-method":
        for sensor in sensors:
            if sensor.attributes.get(attribute_key) == attribute_value:
                continue
            try:
                validate_cell_method_fits_resolution(
                    {attribute_key: attribute_value}, sensor.event_resolution
                )
            except ValidationError as e:
                abort(f"Cannot edit {sensor}: {' '.join(e.messages)}")

    # Set attribute
    for account in accounts:
        AuditLog.add_record_for_attribute_update(
            attribute_key, attribute_value, account
        )
        account.attributes[attribute_key] = attribute_value
        db.session.add(account)
    for asset in assets:
        AssetAuditLog.add_record_for_attribute_update(
            attribute_key, attribute_value, asset
        )
        asset.attributes[attribute_key] = attribute_value
        db.session.add(asset)
    for sensor in sensors:
        AssetAuditLog.add_record_for_attribute_update(
            attribute_key, attribute_value, sensor
        )
        sensor.attributes[attribute_key] = attribute_value
        db.session.add(sensor)
    db.session.commit()
    click.secho("Successfully edited/added attribute.", **MsgStyle.SUCCESS)


@fm_edit_data.command("secret")
@with_appcontext
@click.option(
    "--account",
    "account",
    required=False,
    type=AccountIdField(),
    help="Add/edit secret on this account. Follow up with the account's ID.",
)
@click.option(
    "--asset",
    "asset",
    required=False,
    type=AssetIdField(),
    help="Add/edit secret on this asset. Follow up with the asset's ID.",
)
@click.option(
    "--secret",
    "secret",
    required=False,
    help="Add/edit this secret. Follow up with a secret name. Can also be a dot-separated path (maximally one dot), so the secret can be stored under a platform name (part before the dot).",
)
@click.option(
    "--secret-path",
    "secret_path_parts",
    required=False,
    multiple=True,
    help="Add/edit secret with this path part. Pass once or twice. Use this instead of --secret if your secret name contains a dot.",
)
@click.option(
    "--value",
    "secret_value",
    required=False,
    type=str,
    help="Set the secret to this string value.",
)
@click.option(
    "--prompt",
    "prompt_for_secret",
    required=False,
    is_flag=True,
    default=False,
    help="Prompt for the secret value without echoing it.",
)
@click.option(
    "--metadata",
    "metadata_json",
    required=False,
    type=str,
    help="Non-secret metadata to store with the encrypted value, as a JSON object.",
)
def edit_secret(
    account: Account | None,
    asset: GenericAsset | None,
    secret: str | None,
    secret_path_parts: tuple[str, ...],
    prompt_for_secret: bool,
    secret_value: str | None = None,
    metadata_json: str | None = None,
):
    """Edit (or add) an encrypted account or asset secret.

    The command accepts exactly one account or asset. Prefer ``--prompt`` over
    ``--value`` to avoid putting sensitive values in shell history.

    \b
    Examples:
      flexmeasures edit secret --account 1 --secret platform.refresh_token --prompt
      flexmeasures edit secret --asset 2 --secret-path platform --secret-path token.v2 --prompt
      flexmeasures edit secret --asset 2 --secret platform.password --value secret --metadata '{"expires_at": "2026-06-24T02:00:00"}'
    """
    if (account is None) == (asset is None):
        raise ValueError("Pass exactly one of --account or --asset.")
    if (secret_value is None) == (not prompt_for_secret):
        raise ValueError("Pass exactly one of --value or --prompt.")
    resolved_secret_path = _resolve_secret_path(secret, secret_path_parts)
    if prompt_for_secret:
        secret_value = click.prompt("Secret value", hide_input=True)
    assert secret_value is not None

    metadata = parse_secret_metadata(metadata_json)

    if account is not None:
        store_account_secret(
            account, resolved_secret_path, secret_value, metadata=metadata
        )
        db.session.add(account)
    if asset is not None:
        store_asset_secret(asset, resolved_secret_path, secret_value, metadata=metadata)
        db.session.add(asset)
    db.session.commit()
    click.secho("Successfully edited/added secret.", **MsgStyle.SUCCESS)


def _resample_by_cell_method(
    df: BeliefsDataFrame, sensor: Sensor, event_resolution: timedelta | NominalDuration
) -> BeliefsDataFrame:
    """Resample the sensor's beliefs in the way its ``cell-method`` attribute says, which is also how posted data is resampled.

    Aborts if that is not possible.
    """
    try:
        cell_method = sensor.get_attribute("cell-method")
        method = downsampling_method(sensor, posted_unit=sensor.unit)
        validate_cell_method_fits_resolution(
            {"cell-method": cell_method}, event_resolution
        )
    except ValidationError as e:
        abort(
            f"Cannot resample {sensor} to {duration_isoformat(event_resolution)}, so nothing was changed. {' '.join(e.messages)}"
        )
    is_upsampling = typical_length(event_resolution) < typical_length(
        sensor.event_resolution
    )
    if is_upsampling and method != "sum":
        # Values are repeated, which is what the default method does.
        method = "mean"
    if method == "sum":
        # Missing values are not zero
        df = df.dropna(subset=["event_value"])
    if event_resolution == timedelta(0) and cell_method == "point":
        # Keep each reading at the start of its event, and do not fill in missing values
        df = df.copy()
        df.event_resolution = event_resolution
        return df
    try:
        df = df.resample_events(event_resolution, method=method)
        # Leave out new events without any recorded data, for which timely-beliefs gives a sum of 0 without a source
        return df[df.index.get_level_values("source").notna()]
    except NotImplementedError:
        if method == "mean":
            if df.event_resolution != timedelta(0):
                raise
            abort(
                f"Cannot resample {sensor} to {duration_isoformat(event_resolution)}, so nothing was changed."
                " The installed version of timely-beliefs does not support this for instantaneous readings"
                " with several sources (or versions of a source) or recording times for the same event."
            )
        abort(
            f"Cannot resample {sensor} to {duration_isoformat(event_resolution)}, so nothing was changed."
            f" Its attribute 'cell-method: {cell_method}' asks for the {method} of the values in each new event,"
            f" which the installed version of timely-beliefs does not support for this data."
        )


def _abort_if_window_cuts_through_new_event(
    sensor: Sensor,
    event_resolution: timedelta | NominalDuration,
    window: dict[str, pd.Timestamp],
):
    """Abort if resampling to a coarser resolution would give an event that lies only partly within the window.

    Such an event would be based on part of its data, and overlap with the original data that is left alone outside the window.

    :param window: the start and end of the window (NaT if open), by the name of the option that sets it
    """
    if typical_length(event_resolution) <= typical_length(sensor.event_resolution):
        return
    problems = []
    for option, time in window.items():
        if pd.isnull(time):
            continue
        time = time.tz_convert(sensor.timezone)
        event_start = floor_to_event_start(time, event_resolution, sensor.timezone)
        if event_start != time:
            event_end = (event_start + event_resolution).tz_convert(sensor.timezone)
            problems.append(
                f"{option} {time.isoformat()} falls within a new event. The nearest times that fit are {event_start.isoformat()} and {event_end.isoformat()}."
            )
    if problems:
        abort(
            f"Cannot resample {sensor} to {duration_isoformat(event_resolution)}, so nothing was changed. {' '.join(problems)}"
        )


def _abort_if_last_new_event_passes_window(
    df_resampled: BeliefsDataFrame,
    sensor: Sensor,
    event_resolution: timedelta | NominalDuration,
    event_ends_before: pd.Timestamp,
):
    """Abort if resampling to a coarser resolution gave a last event that runs past the end of the window.

    New events are counted from the first recorded one. So even if the window starts and ends with a new event on the clock,
    a whole number of them may not fit in it, such as weeks in 10 days, or 2 hours in the 23 hours of a day on which the clock changes.
    """
    if (
        df_resampled.empty
        or pd.isnull(event_ends_before)
        # A reading at the end of the window belongs to it
        or sensor.event_resolution == timedelta(0)
        or typical_length(event_resolution) <= typical_length(sensor.event_resolution)
    ):
        return
    event_starts = df_resampled.index.get_level_values("event_start").tz_convert(
        sensor.timezone
    )
    last_event_end = event_starts.max() + event_resolution
    if last_event_end > event_ends_before:
        abort(
            f"Cannot resample {sensor} to {duration_isoformat(event_resolution)}, so nothing was changed."
            f" New events are counted from the first recorded one, at {event_starts.min().isoformat()},"
            f" so the last one would run until {last_event_end.tz_convert(sensor.timezone).isoformat()},"
            f" which is after --until {event_ends_before.tz_convert(sensor.timezone).isoformat()}."
            " Choose a window in which a whole number of new events fits."
        )


@fm_edit_data.command("resample-data", cls=DeprecatedOptionsCommand)
@with_appcontext
@click.option(
    "--sensor",
    "--sensor-id",
    "sensor_ids",
    multiple=True,
    required=True,
    cls=DeprecatedOption,
    deprecated=["--sensor-id"],
    preferred="--sensor",
    help="Resample data for this sensor. Follow up with the sensor's ID. This argument can be given multiple times.",
)
@click.option(
    "--event-resolution",
    "event_resolution",
    type=str,
    required=True,
    callback=parse_event_resolution,
    help="New event resolution as an ISO 8601 duration, such as PT15M, PT1H or P1D (a calendar day), or as an integer number of minutes.",
)
@click.option(
    "--from",
    "start_str",
    required=False,
    help="Resample only data from this datetime onwards. Follow up with a timezone-aware datetime in ISO 6801 format."
    " When going to a coarser resolution, this must be the start of a new event, such as a whole hour for PT1H.",
)
@click.option(
    "--until",
    "end_str",
    required=False,
    help="Resample only data until this datetime. Follow up with a timezone-aware datetime in ISO 6801 format."
    " When going to a coarser resolution, this must be the end of a new event, such as a whole hour for PT1H.",
)
@click.option(
    "--skip-integrity-check",
    is_flag=True,
    help="Whether to skip checking the resampled time series data for each sensor."
    " By default, an excerpt and the mean value of the original"
    " and resampled data will be shown for manual approval"
    " (and the total, for a sensor with the attribute 'cell-method: sum').",
)
def resample_sensor_data(
    sensor_ids: list[int],
    event_resolution: timedelta | NominalDuration,
    start_str: str | None = None,
    end_str: str | None = None,
    skip_integrity_check: bool = False,
):
    """Assign a new event resolution to an existing sensor and resample its data accordingly.

    The sensor attribute 'cell-method' decides how: amounts per event, such as a meter's kWh ('sum'), are split or summed,
    and other values are repeated or averaged, unless it asks for their 'maximum' or 'minimum'.
    Values that stand for an instant ('point') need a resolution of zero, so they cannot be given another one.
    A sensor from before v1.3.0 that has another resolution can be given one of zero ('PT0M'): each value then stands for the start of its event.
    """
    event_starts_after = pd.Timestamp(start_str)  # note that "" or None becomes NaT
    event_ends_before = pd.Timestamp(end_str)
    sensors = [db.session.get(Sensor, sensor_id) for sensor_id in sensor_ids]
    # Check all sensors before changing any of them
    for sensor in sensors:
        _abort_if_window_cuts_through_new_event(
            sensor,
            event_resolution,
            {"--from": event_starts_after, "--until": event_ends_before},
        )
    for sensor in sensors:
        if sensor.event_resolution == event_resolution:
            click.echo(f"{sensor} already has the desired event resolution.")
            continue
        df_original = sensor.search_beliefs(
            most_recent_beliefs_only=False,
            # All versions of a source are deleted below, so resample them all
            use_latest_version_per_event=False,
            event_starts_after=event_starts_after,
            event_ends_before=event_ends_before,
        ).sort_values("event_start")
        df_resampled = _resample_by_cell_method(
            df_original, sensor, event_resolution
        ).sort_values("event_start")
        if event_resolution == timedelta(0) and not pd.isnull(event_ends_before):
            # The last event also gives a reading for when it ends, which is up to the event that starts there
            df_resampled = df_resampled[
                df_resampled.index.get_level_values("event_start") < event_ends_before
            ]
        _abort_if_last_new_event_passes_window(
            df_resampled, sensor, event_resolution, event_ends_before
        )
        if not skip_integrity_check:
            message = ""
            if typical_length(sensor.event_resolution) < typical_length(
                event_resolution
            ):
                message += f"Downsampling {sensor} to {duration_isoformat(event_resolution)} will result in a loss of data. "
            totals = ""
            if sensor.get_attribute("cell-method") == "sum":
                # Count each event once, by its most recent belief
                total_before, total_after = (
                    select_most_recent_belief(df)["event_value"].sum()
                    for df in (df_original, df_resampled)
                )
                totals = f"Total before: {total_before}\nTotal after: {total_after}\n"
            click.confirm(
                message
                + f"Data before:\n{df_original}\nData after:\n{df_resampled}\nMean before: {df_original['event_value'].mean()}\nMean after: {df_resampled['event_value'].mean()}\n{totals}Continue?",
                abort=True,
            )

        AssetAuditLog.add_record(
            sensor.generic_asset,
            f"Resampled sensor data for sensor '{sensor.name}': {sensor.id} to {duration_isoformat(event_resolution)} from {duration_isoformat(sensor.event_resolution)}",
        )

        # Delete the original data that was resampled, which are the events that occur at least in part within the window.
        # This needs the original resolution, so it comes before updating the sensor.
        query = delete(TimedBelief).filter_by(sensor=sensor)
        if sensor.event_resolution == timedelta(0):
            if not pd.isnull(event_starts_after):
                query = query.filter(TimedBelief.event_start >= event_starts_after)
            if not pd.isnull(event_ends_before):
                query = query.filter(TimedBelief.event_start <= event_ends_before)
        else:
            if not pd.isnull(event_starts_after):
                query = query.filter(
                    event_end(TimedBelief.event_start, sensor) > event_starts_after
                )
            if not pd.isnull(event_ends_before):
                query = query.filter(TimedBelief.event_start < event_ends_before)
        db.session.execute(query)

        # Update sensor
        sensor.event_resolution = event_resolution
        db.session.add(sensor)

        save_to_db(df_resampled, bulk_save_objects=True)
    db.session.commit()
    click.secho("Successfully resampled sensor data.", **MsgStyle.SUCCESS)


@fm_edit_data.command("transfer-ownership")
@with_appcontext
@click.option(
    "--asset",
    "asset",
    type=AssetIdField(),
    required=True,
    help="Change the ownership of this asset and its children. Follow up with the asset's ID.",
)
@click.option(
    "--new-owner",
    "new_owner",
    type=AccountIdField(),
    required=True,
    help="New owner of the asset and its children.",
)
def transfer_ownership(asset: Asset, new_owner: Account):
    """
    Transfer the ownership of an asset and its children to an account.

    Connectors which were added to these assets move along, and keep running.
    """

    transferred: list[Asset] = []

    def transfer_ownership_recursive(asset: Asset, account: Account):
        AssetAuditLog.add_record(
            asset,
            (
                f"Transferred ownership for asset '{asset.name}': {asset.id} from '{asset.owner.name}': {asset.owner.id} to '{account.name}': {account.id}"
                if asset.owner is not None
                else f"Assign ownership to public asset '{asset.name}': {asset.id} to '{account.name}': {account.id}"
            ),
        )

        asset.owner = account
        transferred.append(asset)
        for child in asset.child_assets:
            transfer_ownership_recursive(child, account)

    transfer_ownership_recursive(asset, new_owner)
    # Its children move along, but its parent stays where it is.
    warning = cross_account_parent_warning(asset, asset.parent_asset, new_owner.id)
    if warning:
        click.secho(warning, **MsgStyle.WARN)
    for moved_asset in transferred:
        for connector in hand_over_connectors(moved_asset):
            click.secho(
                f"Connector '{connector.name}' of asset {moved_asset.id} moves along and keeps running, so whoever runs it has access to the assets of `{new_owner}` from now on. "
                f"If that should be somebody else, get a new installation code on the asset's Connectors page, or remove the connector there.",
                **MsgStyle.WARN,
            )
    ancestor = asset.parent_asset
    while ancestor is not None:
        for connector in registrations(ancestor.id):
            if connector.account != new_owner:
                click.secho(
                    f"Connector '{connector.name}' stays with asset {ancestor.id} of `{connector.account}`, so it can no longer reach the transferred assets.",
                    **MsgStyle.WARN,
                )
        ancestor = ancestor.parent_asset
    db.session.commit()
    click.secho(
        f"Success! Asset `{asset}` ownership was transferred to account `{new_owner}`.",
        **MsgStyle.SUCCESS,
    )


@fm_edit_data.command("transfer-parenthood")
@with_appcontext
@click.option(
    "--asset",
    "asset",
    type=AssetIdField(),
    required=False,
    help="Change/set the parent of this asset. Follow up with the asset's ID.",
)
@click.option(
    "--new-parent",
    "new_parent",
    type=AssetIdField(),
    required=False,
    help="New parent of the asset. Follow up with the new parent's ID, or omit to orphan the asset.",
)
@click.option(
    "--old-parent",
    "old_parent",
    type=AssetIdField(),
    required=False,
    help="Change the parent of all of this asset's children. Follow up with the old parent's ID.",
)
def transfer_parenthood(
    new_parent: Asset, asset: Asset | None = None, old_parent: Asset | None = None
):
    """Transfer the parenthood of an asset, or of all children of a parent asset, to another asset.

    Either `--asset` or `--old-parent` must be specified (but not both).

    Examples:

    - Move a top-level asset 1 under asset 2:

          flexmeasures edit transfer-parenthood --asset 1 --new-parent 2

    - Reassign asset 1 to asset 3:

          flexmeasures edit transfer-parenthood --asset 1 --new-parent 3

    - Reassign all children of asset 3 to asset 4:

          flexmeasures edit transfer-parenthood --old-parent 3 --new-parent 4
    """
    validate_options_for_editing_parenthood(
        asset=asset, old_parent=old_parent, new_parent=new_parent
    )
    if new_parent is None:
        click.confirm(
            "No new parent specified. This will orphan the asset(s). Continue?",
            abort=True,
        )
    else:
        confirm_ownership_change(
            old_owner=(asset or old_parent).owner, new_owner=new_parent.owner
        )

    if old_parent is not None:
        assets = old_parent.child_assets
        if new_parent is None:
            message = f"Orphan {len(assets)} children from asset {old_parent.id}?"
        else:
            message = f"Reassign {len(assets)} children from asset {old_parent.id} to asset {new_parent.id}?"
        click.confirm(message, abort=True)
    else:
        assets = [asset]

    changed = 0
    for asset in assets:
        if new_parent is not None and asset.parent_asset_id == new_parent.id:
            click.secho(
                f"Asset {asset.id} already has asset {new_parent.id} as its parent. Skipping.",
                **MsgStyle.WARN,
            )
            continue
        old_parent_name = (
            asset.parent_asset.name if asset.parent_asset_id is not None else None
        )
        if new_parent is None:
            audit_log_message = f"Orphaned asset '{asset.name}' (ID: {asset.id}): from '{old_parent_name}' (ID: {asset.parent_asset_id}) to no parent"
            success_message = (
                f"Success! Asset '{asset.name}' (ID: {asset.id}) is now orphaned."
            )
        else:
            audit_log_message = f"Parent changed for asset '{asset.name}' (ID: {asset.id}): from '{old_parent_name}' (ID: {asset.parent_asset_id}) to '{new_parent.name}' (ID: {new_parent.id})"
            success_message = f"Success! Asset '{asset.name}' (ID: {asset.id}) is now a child of '{new_parent.name}' (ID: {new_parent.id})."
        if new_parent is None:
            asset.parent_asset_id = None
        else:
            asset.parent_asset_id = new_parent.id
        AssetAuditLog.add_record(asset, audit_log_message)
        click.secho(success_message, **MsgStyle.SUCCESS)
        warning = cross_account_parent_warning(asset, new_parent, asset.account_id)
        if warning:
            click.secho(warning, **MsgStyle.WARN)
        changed += 1
    if changed == 0:
        click.secho("No assets were updated.", **MsgStyle.WARN)
    elif new_parent is None:
        click.secho(
            f"Successfully orphaned {pluralize('asset', changed, include_count=True)}.",
            **MsgStyle.SUCCESS,
        )
    else:
        click.secho(
            f"Successfully transferred {pluralize('asset', changed, include_count=True)} to new parent '{new_parent.name}' (ID: {new_parent.id}).",
            **MsgStyle.SUCCESS,
        )

    db.session.commit()


app.cli.add_command(fm_edit_data)


def parse_attribute_value(  # noqa: C901
    attribute_null_value: bool,
    attribute_float_value: float | None = None,
    attribute_bool_value: bool | None = None,
    attribute_str_value: str | None = None,
    attribute_int_value: int | None = None,
    attribute_list_value: str | None = None,
    attribute_dict_value: str | None = None,
) -> float | int | bool | str | list | dict | None:
    """Parse attribute value."""
    if not single_true(
        [attribute_null_value]
        + [
            v is not None
            for v in [
                attribute_float_value,
                attribute_bool_value,
                attribute_str_value,
                attribute_int_value,
                attribute_list_value,
                attribute_dict_value,
            ]
        ]
    ):
        raise ValueError("Cannot set multiple values simultaneously.")
    if attribute_null_value:
        return None
    elif attribute_float_value is not None:
        return float(attribute_float_value)
    elif attribute_bool_value is not None:
        return bool(attribute_bool_value)
    elif attribute_int_value is not None:
        return int(attribute_int_value)
    elif attribute_list_value is not None:
        try:
            val = json.loads(attribute_list_value)
        except json.decoder.JSONDecodeError as jde:
            raise ValueError(f"Error parsing list value: {jde}")
        if not isinstance(val, list):
            raise ValueError(f"{val} is not a list.")
        return val
    elif attribute_dict_value is not None:
        try:
            val = json.loads(attribute_dict_value)
        except json.decoder.JSONDecodeError as jde:
            raise ValueError(f"Error parsing dict value: {jde}")
        if not isinstance(val, dict):
            raise ValueError(f"{val} is not a dict.")
        return val
    return attribute_str_value


def parse_secret_metadata(metadata_json: str | None = None) -> dict | None:
    """Parse secret metadata from a JSON object."""
    if metadata_json is None:
        return None
    try:
        metadata = json.loads(metadata_json)
    except json.decoder.JSONDecodeError as jde:
        raise ValueError(f"Error parsing secret metadata: {jde}")
    if not isinstance(metadata, dict):
        raise ValueError("Secret metadata must be a JSON object.")
    expires_at = metadata.get("expires_at")
    if expires_at is not None:
        if not isinstance(expires_at, str):
            raise ValueError("Secret metadata field 'expires_at' must be a string.")
        try:
            datetime.fromisoformat(
                f"{expires_at[:-1]}+00:00" if expires_at.endswith("Z") else expires_at
            )
        except ValueError as exc:
            raise ValueError(
                "Secret metadata field 'expires_at' must be a valid ISO datetime."
            ) from exc
    return metadata


def single_true(iterable) -> bool:
    i = iter(iterable)
    return any(i) and not any(i)


def validate_options_for_editing_parenthood(
    asset: Asset | None, old_parent: Asset | None, new_parent: Asset | None = None
) -> None:
    if asset is None and old_parent is None:
        abort("Use either the `--asset` or `--old-parent` option.")
    if asset is not None and old_parent is not None:
        abort("Use either the `--asset` or `--old-parent` option.")
    if old_parent is not None:
        assets = old_parent.child_assets
        if not assets:
            abort(f"Asset {old_parent.id} has no child assets.")
    else:
        assets = [asset]
    if new_parent is not None:
        for moving_asset in assets:
            if asset_is_in_subtree(moving_asset.id, new_parent.id):
                abort(
                    f"Asset {new_parent.id} cannot become the parent of asset {moving_asset.id}, as it is that asset itself or one of its descendants."
                )


def confirm_ownership_change(
    old_owner: Account | None, new_owner: Account | None
) -> None:
    if old_owner is None and new_owner is not None:
        # public → owned
        click.confirm(
            f"You are moving public asset(s) under an account-owned parent: "
            f"{new_owner.name} (ID: {new_owner.id}). Continue?",
            abort=True,
        )
    elif old_owner is not None and new_owner is None:
        # owned → public
        click.confirm(
            f"You are moving asset(s) from account {old_owner.name} (ID: {old_owner.id}) "
            "under a public parent (no owner). Continue?",
            abort=True,
        )
    elif old_owner != new_owner:
        # cross-account move
        click.confirm(
            f"You are moving asset(s) from account {old_owner.name} (ID: {old_owner.id}) "
            f"under a parent in a different account: {new_owner.name} (ID: {new_owner.id}). Continue?",
            abort=True,
        )
