"""
CLI commands for removing data
"""

from __future__ import annotations

from datetime import datetime, timedelta
from itertools import chain

import click
from flask import current_app as app
from flask.cli import with_appcontext
from timely_beliefs.beliefs.queries import query_unchanged_beliefs
from sqlalchemy import delete, func, select


from flexmeasures import Source
from flexmeasures.data import db
from flexmeasures.data.models.user import Account, AccountRole, RolesAccounts, User
from flexmeasures.data.models.automations import Automation
from flexmeasures.data.models.generic_assets import GenericAsset
from flexmeasures.data.schemas.automations import AutomationIdField
from flexmeasures.data.services.automations import (
    delete_automation as remove_automation,
    get_automations_waiting_for,
    get_automations_involving_sensor,
)
from flexmeasures.data.models.time_series import Sensor, TimedBelief
from flexmeasures.data.queries.utils import event_end
from flexmeasures.data.schemas import (
    AccountIdField,
    AssetIdField,
    AwareDateTimeField,
    SensorIdField,
    SourceIdField,
)
from flexmeasures.data.services.automation_status import (
    automations_involving_assets,
    automations_run_by,
    commit_refreshed_automation_statuses,
)
from flexmeasures.data.services.generic_assets import delete_asset
from flexmeasures.data.services.users import find_user_by_email, delete_user
from flexmeasures.data.services.sensors import delete_sensor as delete_sensor_and_data
from flexmeasures.cli.utils import (
    LoggedClickExceptionGroup,
    abort,
    done,
    DeprecatedOption,
    DeprecatedOptionsCommand,
    MsgStyle,
)
from flexmeasures.utils.flexmeasures_inflection import join_words_into_a_list
from flexmeasures.utils.secrets_utils import delete_secret, get_secret_paths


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


def _count_affected_secrets(
    secrets: dict | None, secret_path: str | tuple[str, ...]
) -> int:
    """Count stored secrets that would be removed by deleting ``secret_path``."""
    if isinstance(secret_path, str):
        prefix = secret_path
    else:
        prefix = ".".join(secret_path)
    return sum(
        path == prefix or path.startswith(f"{prefix}.")
        for path in get_secret_paths(secrets)
    )


@click.group("delete", cls=LoggedClickExceptionGroup)
def fm_delete_data():
    """FlexMeasures: Delete data."""


@fm_delete_data.command("secret")
@with_appcontext
@click.option(
    "--account",
    "account",
    required=False,
    type=AccountIdField(),
    help="Delete a secret from this account. Follow up with the account's ID.",
)
@click.option(
    "--asset",
    "asset",
    required=False,
    type=AssetIdField(),
    help="Delete a secret from this asset. Follow up with the asset's ID.",
)
@click.option(
    "--secret",
    "secret",
    required=False,
    help="Delete the secret with this name. Can also be a dot-separated path (maximally one dot).",
)
@click.option(
    "--secret-path",
    "secret_path_parts",
    required=False,
    multiple=True,
    help="Delete the secret with this path part. Pass once or twice. Use this instead of --secret if your secret name contains a dot.",
)
@click.option(
    "--force/--no-force",
    default=False,
    help="Delete without asking for confirmation.",
)
def delete_stored_secret(
    account: Account | None,
    asset: GenericAsset | None,
    secret: str | None,
    secret_path_parts: tuple[str, ...],
    force: bool,
) -> None:
    """Delete one encrypted secret from an account or asset.

    The command accepts exactly one account or asset and asks for confirmation
    unless ``--force`` is used.

    \b
    Examples:
      flexmeasures delete secret --account 1 --secret platform.access_token
      flexmeasures delete secret --asset 2 --secret-path platform --secret-path token.v2 --force
      flexmeasures delete secret --asset 2 --secret platform.password --force
    """
    if (account is None) == (asset is None):
        raise ValueError("Pass exactly one of --account or --asset.")
    resolved_secret_path = _resolve_secret_path(secret, secret_path_parts)
    display_secret_path = secret or ".".join(secret_path_parts)

    if account is not None:
        target: Account | GenericAsset = account
        target_type = "account"
    else:
        assert asset is not None
        target = asset
        target_type = "asset"
    if not force:
        affected_count = _count_affected_secrets(target.secrets, resolved_secret_path)
        affected_clause = (
            f" This affects {affected_count} stored secrets."
            if affected_count > 1
            else ""
        )
        click.confirm(
            f"Delete secret '{display_secret_path}' from {target_type} {target.id}?{affected_clause}",
            abort=True,
        )

    try:
        target.secrets = delete_secret(target.secrets, resolved_secret_path)
    except KeyError:
        abort(f"Secret path '{display_secret_path}' does not exist.")
    db.session.add(target)
    db.session.commit()
    done(
        f"Secret '{display_secret_path}' has been deleted from {target_type} {target.id}."
    )


@fm_delete_data.command("account-role")
@with_appcontext
@click.option("--name", required=True)
def delete_account_role(name: str):
    """
    Delete an account role.
    If it has accounts connected, print them before deleting the connection.
    """
    role: AccountRole = db.session.execute(
        select(AccountRole).filter_by(name=name)
    ).scalar_one_or_none()
    if role is None:
        abort(f"Account role '{name}' does not exist.")
    accounts = role.accounts.all()
    if len(accounts) > 0:
        click.secho(
            f"The following accounts have role '{role.name}': {join_words_into_a_list([a.name for a in accounts])}. Removing this role from them ...",
        )
        for account in accounts:
            account.account_roles.remove(role)
    db.session.execute(delete(AccountRole).filter_by(id=role.id))
    db.session.commit()
    done(f"Account role '{name}' has been deleted.")


@fm_delete_data.command("account")
@with_appcontext
@click.option("--id", "account", type=AccountIdField())
@click.option(
    "--force/--no-force", default=False, help="Skip warning about consequences."
)
def delete_account(account: Account, force: bool):
    """
    Delete an account, including their users & data.
    """
    if not force:
        prompt = f"Delete account '{account.name}', including generic assets, users and all their data?\n"
        users = db.session.scalars(select(User).filter_by(account_id=account.id)).all()
        if users:
            prompt += "Affected users: " + ",".join([u.username for u in users]) + "\n"
        generic_assets = db.session.scalars(
            select(GenericAsset).filter_by(account_id=account.id)
        ).all()
        if generic_assets:
            prompt += (
                "Affected generic assets: "
                + ",".join([ga.name for ga in generic_assets])
                + "\n"
            )
        click.confirm(prompt, abort=True)
    deleted_user_ids = [user.id for user in account.users]
    # Automations of other organisations may also read from a sensor of one of these assets.
    involved_automations = automations_involving_assets(list(account.generic_assets))
    for user in account.users:
        click.secho(f"Deleting user {user} ...")
        delete_user(user)
    for role_account_association in db.session.scalars(
        select(RolesAccounts).filter_by(account_id=account.id)
    ).all():
        role = db.session.get(AccountRole, role_account_association.role_id)
        click.echo(
            f"Deleting association of account {account.name} and role {role.name} ...",
        )
        db.session.execute(
            delete(RolesAccounts).filter_by(
                account_id=role_account_association.account_id
            )
        )
    for asset in account.generic_assets:
        click.echo(f"Deleting generic asset {asset} (and sensors & beliefs) ...")
        db.session.execute(delete(GenericAsset).filter_by(id=asset.id))
    account_name = account.name
    db.session.execute(delete(Account).filter_by(id=account.id))
    db.session.commit()
    # Automations of other organisations may run as one of these users, say a consultant's.
    commit_refreshed_automation_statuses(
        list(
            {
                automation.id: automation
                for automation in automations_run_by(deleted_user_ids)
                + involved_automations
            }.values()
        ),
        after=f"account {account_name} was deleted",
    )
    done(f"Account {account_name} has been deleted.")


@fm_delete_data.command("user")
@with_appcontext
@click.option("--email")
@click.option(
    "--force/--no-force", default=False, help="Skip warning about consequences."
)
def delete_a_user(email: str, force: bool):
    """
    Delete a user & also their assets and data.
    """
    if not force:
        prompt = f"Delete user '{email}'?"
        click.confirm(prompt, abort=True)
    the_user = find_user_by_email(email)
    if the_user is None:
        abort(f"Could not find user with email address '{email}' ...")
    user_id = the_user.id
    delete_user(the_user)
    db.session.commit()
    commit_refreshed_automation_statuses(
        automations_run_by([user_id]), after=f"user {user_id} was deleted"
    )


@fm_delete_data.command("asset")
@with_appcontext
@click.option("--id", "asset", type=AssetIdField())
@click.option(
    "--force/--no-force", default=False, help="Skip warning about consequences."
)
def delete_asset_and_data(asset: GenericAsset, force: bool):
    """
    Delete an asset & also its sensors and data.
    """
    if not force:
        prompt = (
            f"Delete {asset.__repr__()}, including all its sensors, data and children?"
        )
        click.confirm(prompt, abort=True)
    # An automation elsewhere may read from a sensor of this asset or its offspring, whose runs are refused once it is gone.
    involved_automations = automations_involving_assets([asset])
    delete_asset(asset)
    db.session.commit()
    # This comes after the commit, as working out a status may roll back the session.
    commit_refreshed_automation_statuses(
        involved_automations, after=f"asset {asset.id} was deleted"
    )


@fm_delete_data.command("automation")
@with_appcontext
@click.option(
    "--id",
    "automation",
    required=True,
    type=AutomationIdField(),
    help="ID of the automation to delete.",
)
@click.option("--force/--no-force", default=False, help="Skip confirmation prompt.")
def delete_automation(automation: Automation, force: bool):
    """
    Delete an automation.
    """
    if not force:
        prompt = f"Delete automation '{automation.name}' (ID: {automation.id}) of asset '{automation.asset.name}'?"
        waiting = get_automations_waiting_for(automation)
        if waiting:
            names = ", ".join(f"'{other.name}' (ID: {other.id})" for other in waiting)
            prompt = f"{names} {'waits' if len(waiting) == 1 else 'wait'} for this automation, and will run without it from now on. {prompt}"
        click.confirm(prompt, abort=True)
    remove_automation(automation, origin="CLI")
    db.session.commit()
    click.secho(
        f"Successfully deleted automation '{automation.name}' (ID: {automation.id}).",
        **MsgStyle.SUCCESS,
    )


@fm_delete_data.command("structure")
@with_appcontext
@click.option(
    "--force/--no-force", default=False, help="Skip warning about consequences."
)
def delete_structure(force):
    """
    Delete all structural (non time-series) data like assets (types),
    sources, roles and users.
    """
    if not force:
        click.confirm(
            f"Sure to delete all asset(type)s, sources, roles and users from {db.engine}?",
            abort=True,
        )
    from flexmeasures.data.scripts.data_gen import depopulate_structure

    depopulate_structure(db)


@fm_delete_data.command("measurements", cls=DeprecatedOptionsCommand)
@with_appcontext
@click.option(
    "--sensor",
    "--sensor-id",
    "sensor",
    type=SensorIdField(),
    cls=DeprecatedOption,
    deprecated=["--sensor-id"],
    preferred="--sensor",
    help="Delete (time series) data for a single sensor only. Follow up with the sensor's ID.",
)
@click.option(
    "--force/--no-force", default=False, help="Skip warning about consequences."
)
def delete_measurements(
    force: bool,
    sensor: Sensor | None = None,
):
    """Delete measurements (ex-post beliefs, i.e. with belief_horizon <= 0)."""
    if not force:
        click.confirm(f"Sure to delete all measurements from {db.engine}?", abort=True)
    from flexmeasures.data.scripts.data_gen import depopulate_measurements

    depopulate_measurements(db, sensor=sensor)


@fm_delete_data.command("prognoses", cls=DeprecatedOptionsCommand)
@with_appcontext
@click.option(
    "--force/--no-force", default=False, help="Skip warning about consequences."
)
@click.option(
    "--sensor",
    "--sensor-id",
    "sensor",
    type=SensorIdField(),
    cls=DeprecatedOption,
    deprecated=["--sensor-id"],
    preferred="--sensor",
    help="Delete (time series) data for a single sensor only. Follow up with the sensor's ID.",
)
def delete_prognoses(
    force: bool,
    sensor: Sensor | None = None,
):
    """Delete forecasts and schedules (ex-ante beliefs, i.e. with belief_horizon > 0)."""
    if not force:
        click.confirm(f"Sure to delete all prognoses from {db.engine}?", abort=True)
    from flexmeasures.data.scripts.data_gen import depopulate_prognoses

    depopulate_prognoses(db, sensor=sensor)


@fm_delete_data.command("beliefs")
@with_appcontext
@click.option(
    "--asset",
    "generic_assets",
    required=False,
    multiple=True,
    type=AssetIdField(),
    help="Delete all beliefs associated with (sensors of) this asset. Add --offspring to include its child assets.",
)
@click.option(
    "--sensor",
    "sensors",
    required=False,
    multiple=True,
    type=SensorIdField(),
    help="Delete all beliefs associated with this sensor.",
)
@click.option(
    "--source",
    "sources",
    type=SourceIdField(),
    required=False,
    multiple=True,
    help="Delete time series data for a single data source only. Follow up with the source's ID. "
    "This argument can be given multiple times",
)
@click.option(
    "--start",
    "start",
    type=AwareDateTimeField(),
    required=False,
    help="Delete only beliefs about events starting at or after this datetime. Follow up with a timezone-aware datetime in ISO 6801 format.",
)
@click.option(
    "--end",
    "end",
    type=AwareDateTimeField(),
    required=False,
    help="Delete only beliefs about events ending at or before this datetime. Follow up with a timezone-aware datetime in ISO 6801 format.",
)
@click.option(
    "--force/--no-force", default=False, help="Skip warning about consequences."
)
@click.option(
    "--offspring",
    type=bool,
    required=False,
    default=False,
    is_flag=True,
    help="Together with --asset, also delete the beliefs associated with its child assets, their child assets, and so on.",
)
def delete_beliefs(  # noqa: C901
    generic_assets: list[GenericAsset],
    sensors: list[Sensor],
    sources: list[Source],
    start: datetime | None = None,
    end: datetime | None = None,
    force: bool = False,
    offspring: bool = False,
):
    """Delete all beliefs recorded on a given sensor (or on sensors of a given asset)."""

    # Validate input
    if not generic_assets and not sensors:
        abort("Must pass at least one sensor or asset.")
    elif generic_assets and sensors:
        abort("Passing both sensors and assets at the same time is not supported.")
    if start is not None and end is not None and start > end:
        abort("Start should not exceed end.")
    if offspring and len(generic_assets) == 0:
        abort("Must pass at least one asset when the offspring option is employed.")

    # Time window filter
    event_filters = []
    if start is not None:
        event_filters += [TimedBelief.event_start >= start]
    if end is not None:
        # Without tying the sensor to the belief, the delete statement would take the resolution of any sensor.
        event_filters += [
            TimedBelief.sensor_id == Sensor.id,
            event_end(TimedBelief.event_start, Sensor) <= end,
        ]

    # Entity filter
    entity_filters = []
    if sensors:
        entity_filters += [TimedBelief.sensor_id.in_([sensor.id for sensor in sensors])]
    if generic_assets:
        if offspring:
            generic_assets = list(generic_assets) + [
                child for asset in generic_assets for child in asset.offspring
            ]

        entity_filters += [
            TimedBelief.sensor_id == Sensor.id,
            Sensor.generic_asset_id.in_([asset.id for asset in generic_assets]),
        ]

    # Source filter
    source_filters = []
    if sources:
        source_filters += [TimedBelief.source_id.in_([source.id for source in sources])]

    # Create query
    q = (
        select(TimedBelief)
        .join(Sensor)
        .where(*entity_filters, *event_filters, *source_filters)
    )

    # Prompt based on count of query
    num_beliefs_up_for_deletion = db.session.scalar(
        select(func.count()).select_from(q.subquery())
    )
    if num_beliefs_up_for_deletion == 0:
        done("0 beliefs found.")
        return

    # Describe which beliefs were selected, so that a message about some of the beliefs does not seem to be about all of them.
    # repr(entity) includes the IDs, which matters for the confirmation prompt
    selection = "beliefs"
    if sources:
        selection += (
            f" from {join_words_into_a_list([repr(source) for source in sources])}"
        )
    if start is not None:
        selection += f" about events starting at or after {start.isoformat()}"
    if end is not None:
        selection += " and" if start is not None else " about events"
        selection += f" ending at or before {end.isoformat()}"
    if sensors:
        location = join_words_into_a_list([repr(sensor) for sensor in sensors])
    else:
        location = f"sensors of {join_words_into_a_list([repr(asset) for asset in generic_assets])}"

    if not force:
        quantifier = "" if source_filters or event_filters else "all "
        click.confirm(
            f"Delete {quantifier}{num_beliefs_up_for_deletion} {selection} on {location}?",
            abort=True,
        )
    db.session.execute(
        delete(TimedBelief).where(*entity_filters, *event_filters, *source_filters)
    )
    click.secho(f"Removing {num_beliefs_up_for_deletion} beliefs ...")
    db.session.commit()
    num_beliefs_after = db.session.scalar(
        select(func.count()).select_from(q.subquery())
    )
    done(f"{num_beliefs_after} {selection} left on {location}.")


@fm_delete_data.command("unchanged-beliefs", cls=DeprecatedOptionsCommand)
@with_appcontext
@click.option(
    "--sensor",
    "--sensor-id",
    "sensor",
    type=SensorIdField(),
    cls=DeprecatedOption,
    deprecated=["--sensor-id"],
    preferred="--sensor",
    help="Delete unchanged (time series) data for a single sensor only. Follow up with the sensor's ID.",
)
@click.option(
    "--source",
    "sources",
    type=SourceIdField(),
    required=False,
    multiple=True,
    help="Delete unchanged (time series) data for a single data source only. Follow up with the source's ID. "
    "This argument can be given multiple times",
)
@click.option(
    "--delete-forecasts/--keep-forecasts",
    "delete_unchanged_forecasts",
    default=True,
    help="Use the --keep-forecasts flag to keep unchanged beliefs with a positive belief horizon (forecasts).",
)
@click.option(
    "--delete-measurements/--keep-measurements",
    "delete_unchanged_measurements",
    default=True,
    help="Use the --keep-measurements flag to keep beliefs with a zero or negative belief horizon (measurements, nowcasts and backcasts).",
)
@click.option(
    "--start",
    "start",
    type=AwareDateTimeField(),
    required=False,
    help="Delete records of events starting on or after this datetime. Follow up with a timezone-aware datetime in ISO 6801 format.",
)
@click.option(
    "--end",
    "end",
    type=AwareDateTimeField(),
    required=False,
    help="Delete records of events ending on or before this datetime."
    " Instantaneous events exactly at this datetime are included."
    " Follow up with a timezone-aware datetime in ISO 6801 format.",
)
def delete_unchanged_beliefs(
    sources: list[Source],
    sensor: Sensor | None = None,
    delete_unchanged_forecasts: bool = True,
    delete_unchanged_measurements: bool = True,
    start: datetime | None = None,
    end: datetime | None = None,
):
    """Delete unchanged beliefs (i.e. updated beliefs with a later belief time, but with the same event value)."""
    q = select(TimedBelief)
    if sensor:
        q = q.filter_by(sensor_id=sensor.id)
    if sources:
        q = q.filter(TimedBelief.source_id.in_([source.id for source in sources]))
    if start:
        q = q.filter(TimedBelief.event_start >= start)
    if end:
        q = q.join(Sensor, TimedBelief.sensor_id == Sensor.id)
        q = q.filter(event_end(TimedBelief.event_start, Sensor) <= end)
    num_beliefs_before = db.session.scalar(
        select(func.count()).select_from(q.subquery())
    )
    unchanged_queries = []
    num_forecasts_up_for_deletion = 0
    num_measurements_up_for_deletion = 0
    if delete_unchanged_forecasts:
        q_unchanged_forecasts = query_unchanged_beliefs(
            db.session,
            TimedBelief,
            q.filter(
                TimedBelief.belief_horizon > timedelta(0),
            ),
            include_non_positive_horizons=False,
        )
        unchanged_queries.append(q_unchanged_forecasts)
        num_forecasts_up_for_deletion = db.session.scalar(
            select(func.count()).select_from(q_unchanged_forecasts.subquery())
        )
    if delete_unchanged_measurements:
        q_unchanged_measurements = query_unchanged_beliefs(
            db.session,
            TimedBelief,
            q.filter(
                TimedBelief.belief_horizon <= timedelta(0),
            ),
            include_positive_horizons=False,
        )
        unchanged_queries.append(q_unchanged_measurements)
        num_measurements_up_for_deletion = db.session.scalar(
            select(func.count()).select_from(q_unchanged_measurements.subquery())
        )

    num_beliefs_up_for_deletion = (
        num_forecasts_up_for_deletion + num_measurements_up_for_deletion
    )
    if num_beliefs_up_for_deletion == 0:
        done("0 unchanged beliefs found.")
        return
    prompt = f"Delete {num_beliefs_up_for_deletion} unchanged beliefs ({num_measurements_up_for_deletion} measurements and {num_forecasts_up_for_deletion} forecasts) out of {num_beliefs_before} beliefs?"
    click.confirm(prompt, abort=True)

    beliefs_up_for_deletion = list(
        chain(*[db.session.scalars(q).all() for q in unchanged_queries])
    )
    batch_size = 10000
    for i, b in enumerate(beliefs_up_for_deletion, start=1):
        if i % batch_size == 0 or i == num_beliefs_up_for_deletion:
            click.echo(f"{i} beliefs processed ...")
        db.session.delete(b)
    click.secho(f"Removing {num_beliefs_up_for_deletion} beliefs ...")
    db.session.commit()
    num_beliefs_after = db.session.scalar(
        select(func.count()).select_from(q.subquery())
    )
    done(f"{num_beliefs_after} beliefs left.")


@fm_delete_data.command("nan-beliefs", cls=DeprecatedOptionsCommand)
@with_appcontext
@click.option(
    "--sensor",
    "--sensor-id",
    "sensor",
    type=SensorIdField(),
    cls=DeprecatedOption,
    deprecated=["--sensor-id"],
    preferred="--sensor",
    help="Delete NaN time series data for a single sensor only. Follow up with the sensor's ID.",
)
@click.option(
    "--source",
    "sources",
    type=SourceIdField(),
    required=False,
    multiple=True,
    help="Delete NaN time series data for a single data source only. Follow up with the source's ID. "
    "This argument can be given multiple times",
)
def delete_nan_beliefs(
    sources: list[Source],
    sensor: Sensor | None = None,
):
    """Delete NaN beliefs."""
    q = db.session.query(TimedBelief)
    if sensor is not None:
        q = q.filter(TimedBelief.sensor_id == sensor.id)
    if sources:
        q = q.filter(TimedBelief.source_id.in_([source.id for source in sources]))
    query = q.filter(TimedBelief.event_value == float("NaN"))
    prompt = f"Delete {query.count()} NaN beliefs out of {q.count()} beliefs?"
    click.confirm(prompt, abort=True)
    query.delete()
    db.session.commit()
    done(f"Done! {q.count()} beliefs left")


@fm_delete_data.command("sensor")
@with_appcontext
@click.option(
    "--id",
    "sensors",
    type=SensorIdField(),
    required=True,
    multiple=True,
    help="Delete a sensor and its (time series) data. Follow up with the sensor's ID. "
    "This argument can be given multiple times",
)
def delete_sensor(
    sensors: list[Sensor],
):
    """Delete sensors and their (time series) data."""
    n_beliefs = db.session.execute(
        select(func.count())
        .select_from(TimedBelief)
        .where(TimedBelief.sensor_id.in_([sensor.id for sensor in sensors]))
    ).scalar_one()
    # An automation refers to its sensors by ID in its parameters, which no foreign key protects,
    # so deleting one here would leave the automation to fail on its next run. Say so up front.
    all_involved_automations = []
    for sensor in sensors:
        involved_automations = get_automations_involving_sensor(sensor)
        all_involved_automations.extend(involved_automations)
        if involved_automations:
            click.secho(
                f"Sensor {sensor.id} is used by "
                + join_words_into_a_list(
                    [
                        f"automation '{automation.name}' ({automation.id})"
                        for automation in involved_automations
                    ]
                )
                + ", which will fail on the next run after this deletion.",
                **MsgStyle.WARN,
            )
    click.confirm(
        f"Delete {', '.join(sensor.__repr__() for sensor in sensors)}, along with {n_beliefs} beliefs?",
        abort=True,
    )
    for sensor in sensors:
        delete_sensor_and_data(sensor)
    db.session.commit()
    # Their status says that their runs are now refused. This comes after the commit, as working it out may roll back the session.
    commit_refreshed_automation_statuses(
        all_involved_automations, after="sensors were deleted"
    )


@fm_delete_data.command("connector")
@with_appcontext
@click.option(
    "--connector",
    "slug",
    type=str,
    required=True,
    help="Slug of the registered connector, as in its page's address (/connectors/<slug>).",
)
def delete_connector(slug: str):
    """Revoke a registered connector: invalidate its tokens and deactivate its user.

    The registration is kept, as a record; installing the connector again takes a new registration.
    """
    from flexmeasures.data.services.connector_pairing import (
        registration_by_slug,
        revoke,
    )

    registration = registration_by_slug(slug)
    if registration is None:
        raise click.ClickException(f"No connector '{slug}' is registered.")
    revoke(registration)
    done(f"Revoked connector '{registration.name}'.")


app.cli.add_command(fm_delete_data)
