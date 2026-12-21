"""
Utils for FlexMeasures CLI
"""

from __future__ import annotations

import ast
import logging
from typing import Any
from datetime import datetime, timedelta

import os
import json
import click
from tabulate import tabulate
import pytz
from click_default_group import DefaultGroup
from marshmallow import fields, ValidationError

from flexmeasures.data.schemas.utils import MarshmallowClickMixin
from flexmeasures.data.services.plan_quotas import (
    PLAN_QUOTA_CHANGE_EFFECT,
    PlanQuotaExceeded,
)
from flexmeasures.utils.time_utils import get_most_recent_hour, get_timezone
from flexmeasures.utils.validation_utils import (
    validate_color_hex,
    validate_rate_limit,
    validate_url,
)
from flexmeasures import Sensor


class MsgStyle(object):
    """Stores the text styles for the different events

    Styles options are the attributes of the `click.style` which can be found
    [here](https://click.palletsprojects.com/en/8.1.x/api/#click.style).

    """

    SUCCESS: dict[str, Any] = {"fg": "green"}
    WARN: dict[str, Any] = {"fg": "yellow"}
    ERROR: dict[str, Any] = {"fg": "red"}


def warn_plan_quota_restrictions(*, editing: bool) -> None:
    """Explain the effect of assigning or tightening a plan's quotas."""
    prefix = (
        "Tightening this plan affects organisations already on it immediately."
        if editing
        else "Assigning this plan can put an organisation at or above its quotas."
    )
    click.secho(
        f"Warning: {prefix} {PLAN_QUOTA_CHANGE_EFFECT}",
        **MsgStyle.WARN,
    )


class LogsClickExceptions:
    """Mixin that logs a Click error before Click reports it on stderr.

    Click writes usage errors to stderr only, so a cron job that captures just the log file records nothing about why a command failed.
    A single line goes to the app logger instead, which reaches the handlers the host has configured.
    The exception is re-raised untouched, so Click's own output and its exit code are unchanged.

    One line, rather than the usage block Click prints, keeps a command that fails on every run from filling the log.
    """

    def _log_click_exception(self, ctx: click.Context, exc: click.ClickException):
        # A command's error passes through its group on the way out, so each exception is logged by the first handler to see it, and skipped by the rest.
        if getattr(exc, "_flexmeasures_logged", False):
            return
        exc._flexmeasures_logged = True  # type: ignore[attr-defined]

        from flask import current_app, has_app_context

        logger = (
            current_app.logger if has_app_context() else logging.getLogger(__name__)
        )
        # An error raised while resolving a subcommand names that subcommand's context, which is the path worth reporting.
        error_ctx = getattr(exc, "ctx", None) or ctx
        logger.error(
            "Click error in `%s`: %s",
            error_ctx.command_path,
            exc.format_message(),
        )

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        try:
            return super().parse_args(ctx, args)  # type: ignore[misc]
        except click.ClickException as exc:
            self._log_click_exception(ctx, exc)
            raise

    def invoke(self, ctx: click.Context):
        try:
            return super().invoke(ctx)  # type: ignore[misc]
        except PlanQuotaExceeded as exc:
            error = click.ClickException(str(exc))
            self._log_click_exception(ctx, error)
            raise error from exc
        except click.ClickException as exc:
            self._log_click_exception(ctx, exc)
            raise


class LoggedClickExceptionGroup(LogsClickExceptions, click.Group):
    """A group whose own errors, and those of every command in it, are logged before Click reports them.

    A command's error passes through its group on the way out, so putting this on the group covers every command in it,
    including the ones that pass a ``cls`` of their own, and any group nested inside it.
    """


class DeprecatedOption(click.Option):
    """A custom option that can be used to mark an option as deprecated.

    References
    ----------------

    Copied from  https://stackoverflow.com/a/50402799/13775459
    """

    def __init__(self, *args, **kwargs):
        deprecated = kwargs.pop("deprecated", ())
        # Keep our aliases in a separate attribute to avoid colliding with Click's
        # own `deprecated` option argument (introduced in Click 8.2+).
        if isinstance(deprecated, (list, tuple, set)):
            self.deprecated_options = tuple(deprecated)
        elif isinstance(deprecated, str):
            self.deprecated_options = (deprecated,)
        else:
            self.deprecated_options = ()
        self.preferred = kwargs.pop("preferred", args[0][-1])
        super(DeprecatedOption, self).__init__(*args, **kwargs)


class DeprecatedOptionsCommand(click.Command):
    """A custom command that can be used to mark options as deprecated.

    References
    ----------------

    Adapted from  https://stackoverflow.com/a/50402799/13775459
    """

    def make_parser(self, ctx):
        """Hook 'make_parser' and during processing check the name
        used to invoke the option to see if it is preferred"""

        parser = super(DeprecatedOptionsCommand, self).make_parser(ctx)

        # get the parser options
        options = set(parser._short_opt.values())
        options |= set(parser._long_opt.values())

        for option in options:
            if not isinstance(option.obj, DeprecatedOption):
                continue

            def make_process(an_option):
                """Construct a closure to the parser option processor"""

                orig_process = an_option.process
                deprecated = getattr(an_option.obj, "deprecated_options", None)
                preferred = getattr(an_option.obj, "preferred", None)
                msg = "Expected `deprecated` value for `{}`"
                assert deprecated is not None, msg.format(an_option.obj.name)

                def process(value, state):
                    """The function above us on the stack used 'opt' to
                    pick option from a dict, see if it is deprecated"""

                    # reach up the stack and get 'opt'
                    import inspect

                    frame = inspect.currentframe()
                    try:
                        opt = frame.f_back.f_locals.get("opt")
                    finally:
                        del frame

                    if opt in deprecated:
                        click.secho(
                            f"Option '{opt}' will be replaced by '{preferred}'.",
                            **MsgStyle.WARN,
                        )
                    return orig_process(value, state)

                return process

            option.process = make_process(option)

        return parser


class DeprecatedDefaultGroup(DefaultGroup):
    """Invokes a default subcommand, *and* shows a deprecation message.

    Also adds the `invoked_default` boolean attribute to the context.
    A group callback can use this information to figure out if it's being executed directly
    (invoking the default subcommand) or because the execution flow passes onwards to a subcommand.
    By default it's None, but it can be the name of the default subcommand to execute.

    .. sourcecode:: python

        import click
        from flexmeasures.cli.utils import DeprecatedDefaultGroup

        @click.group(cls=DeprecatedDefaultGroup, default="bar", deprecation_message="renamed to `foo bar`.")
        def foo(ctx):
            if ctx.invoked_default:
                click.echo("foo")

        @foo.command()
        def bar():
            click.echo("bar")

    .. sourcecode:: console

        $ flexmeasures foo
        DeprecationWarning: renamed to `foo bar`.
        foo
        bar
        $ flexmeasures foo bar
        bar
    """

    def __init__(self, *args, **kwargs):
        self.deprecation_message = "DeprecationWarning: " + kwargs.pop(
            "deprecation_message", ""
        )
        super().__init__(*args, **kwargs)

    def get_command(self, ctx, cmd_name):
        ctx.invoked_default = None
        if cmd_name not in self.commands:
            click.echo(click.style(self.deprecation_message, fg="red"), err=True)
            ctx.invoked_default = self.default_cmd_name
        return super().get_command(ctx, cmd_name)


def get_timerange_from_flag(
    last_hour: bool = False,
    last_day: bool = False,
    last_7_days: bool = False,
    last_month: bool = False,
    last_year: bool = False,
    timezone: pytz.BaseTzInfo | None = None,
) -> tuple[datetime, datetime]:
    """This function returns a time range [start,end] of the last-X period.
    See input parameters for more details.

    :param bool last_hour: flag to get the time range of the last finished hour.
    :param bool last_day: flag to get the time range for yesterday.
    :param bool last_7_days: flag to get the time range of the previous 7 days.
    :param bool last_month: flag to get the time range of last calendar month
    :param bool last_year: flag to get the last completed calendar year
    :param timezone: timezone object to represent
    :returns: start:datetime, end:datetime
    """

    if timezone is None:
        timezone = get_timezone()

    current_hour = get_most_recent_hour().astimezone(timezone)

    if last_hour:  # last finished hour
        end = current_hour
        start = current_hour - timedelta(hours=1)

    if last_day:  # yesterday
        end = current_hour.replace(hour=0)
        start = end - timedelta(days=1)

    if last_7_days:  # last finished 7 day period.
        end = current_hour.replace(hour=0)
        start = end - timedelta(days=7)

    if last_month:
        end = current_hour.replace(
            hour=0, day=1
        )  # get the first day of the current month
        start = (end - timedelta(days=1)).replace(
            day=1
        )  # get first day of the previous month

    if last_year:  # last calendar year
        end = current_hour.replace(
            month=1, day=1, hour=0
        )  # get first day of current year
        start = (end - timedelta(days=1)).replace(
            day=1, month=1
        )  # get first day of previous year

    return start, end


def validate_unique(ctx, param, value):
    """Callback function to ensure multiple values are unique."""
    if value is not None:
        # Check if all values are unique
        if len(value) != len(set(value)):
            raise click.BadParameter("Values must be unique.")
    return value


def assemble_automation_dependencies(
    depends_on: tuple, allow_failure_of: tuple
) -> list[dict[str, Any]]:
    """Combine the automations given with --depends-on and --allow-failure-of into the dependencies an automation is given.

    :raises click.UsageError: if --allow-failure-of names an automation that --depends-on does not.
    """
    upstream_ids = {upstream.id for upstream in depends_on}
    stray_ids = sorted({upstream.id for upstream in allow_failure_of} - upstream_ids)
    if stray_ids:
        raise click.UsageError(
            f"--allow-failure-of names {'automation' if len(stray_ids) == 1 else 'automations'} {', '.join(map(str, stray_ids))}, which --depends-on does not."
        )
    allowed_ids = {upstream.id for upstream in allow_failure_of}
    return [
        {"upstream": upstream, "allow_failure": upstream.id in allowed_ids}
        for upstream in depends_on
    ]


def echo_upstream_warnings(automation_id: int, upstream_warnings: list[dict]):
    """Print the warnings about the automations an automation waits for (see `get_upstream_warnings`), and how to start the chain.

    Running the chain is only suggested, never done, as the user may first want to fix what the warnings point at.
    Only an upstream automation that has yet to succeed, or whose latest run failed, calls for running the chain:
    an inactive one would not run along, and one whose runs are refused would be refused again.
    """
    for warning in upstream_warnings:
        click.secho(f"Warning: {warning['message']}", **MsgStyle.WARN)
    if any(
        warning["problem"] in ("never-succeeded", "latest-run-failed")
        for warning in upstream_warnings
    ):
        click.secho(
            "To run the chain up to this automation now:"
            f" flexmeasures jobs run-automation --automation {automation_id} --with-upstream",
            **MsgStyle.WARN,
        )


def abort(message: str):
    click.secho(message, **MsgStyle.ERROR)
    raise click.Abort()


def list_validation_messages(messages: dict | list | str, at: str = "") -> list[str]:
    """Spell out marshmallow's (possibly nested) error messages one per line, each after the part of the definition it is about.

    For example, ``{"parameters": {"input": {0: {"sensor": ["Unknown field."]}}}}`` gives ``["parameters.input[0].sensor: Unknown field."]``.
    """
    if isinstance(messages, dict):
        return [
            line
            for key, value in messages.items()
            for line in list_validation_messages(
                value,
                # marshmallow files errors about a whole schema under "_schema"
                (
                    at
                    if key == "_schema"
                    else (
                        f"{at}[{key}]"
                        if isinstance(key, int)
                        else f"{at}.{key}" if at else str(key)
                    )
                ),
            )
        ]
    if isinstance(messages, list):
        return [
            line
            for message in messages
            for line in list_validation_messages(message, at)
        ]
    return [f"{at}: {messages}" if at else str(messages)]


def abort_on_invalid_definition(what: str, error: ValidationError):
    """Abort with each of the error's messages on a line of its own, after the part of the definition it is about."""
    click.secho(
        f"Invalid {what}:\n- " + "\n- ".join(list_validation_messages(error.messages)),
        **MsgStyle.ERROR,
    )
    raise click.Abort()


def done(message: str):
    click.secho(message, **MsgStyle.SUCCESS)


def path_to_str(path: list, separator: str = ">") -> str:
    """
    Converts a list representing a path to a string format, using a specified separator.
    """

    return separator.join(path)


def are_all_equal(paths: list[list[str]]) -> bool:
    """
    Checks if all given entity paths represent the same path.
    """
    return len(set(path_to_str(p) for p in paths)) == 1


def reduce_entity_paths(asset_paths: list[list[str]]) -> list[list[str]]:
    """
    Simplifies a list of entity paths by trimming their common ancestor.

    Examples:
    >>> reduce_entity_paths([["Account1", "Asset1"], ["Account2", "Asset2"]])
    [['Account1', 'Asset1'], ['Account2', 'Asset2']]

    >>> reduce_entity_paths([["Asset1"], ["Asset2"]])
    [['Asset1'], ['Asset2']]

    >>> reduce_entity_paths([["Account1", "Asset1"], ["Account1", "Asset2"]])
    [['Asset1'], ['Asset2']]

    >>> reduce_entity_paths([["Asset1", "Asset2"], ["Asset1"]])
    [['Asset1', 'Asset2'], ['Asset1']]

    >>> reduce_entity_paths([["Account1", "Asset", "Asset1"], ["Account1", "Asset", "Asset2"]])
    [['Asset1'], ['Asset2']]
    """
    reduced_entities = 0

    # At least we need to leave one entity in each list
    max_reduced_entities = min([len(p) - 1 for p in asset_paths])

    # Find the common path
    while (
        are_all_equal([p[:reduced_entities] for p in asset_paths])
        and reduced_entities <= max_reduced_entities
    ):
        reduced_entities += 1

    return [p[reduced_entities - 1 :] for p in asset_paths]


def get_sensor_aliases(
    sensors: list[Sensor],
    reduce_paths: bool = True,
    separator: str = "/",
) -> dict:
    """
    Generates aliases for all sensors by appending a unique path to each sensor's name.

    Parameters:
    :param sensors:         A list of Sensor objects.
    :param reduce_paths:    Flag indicating whether to reduce each sensor's entity path. Defaults to True.
    :param separator:       Character or string used to separate entities within each sensor's path. Defaults to "/".

    :return: A dictionary mapping sensor IDs to their generated aliases.
    """

    entity_paths = [
        s.generic_asset.get_path(separator=separator).split(separator) for s in sensors
    ]
    if reduce_paths:
        entity_paths = reduce_entity_paths(entity_paths)
    entity_paths = [path_to_str(p, separator=separator) for p in entity_paths]

    aliases = {
        sensor.id: f"{sensor.name} ({path})"
        for path, sensor in zip(entity_paths, sensors)
    }

    return aliases


def validate_rate_limit_cli(ctx, param, value):
    """
    Optional parameter validation

    Validates that a given value is a rate limit Flask-Limiter can make sense of,
    like "10 per 5 minutes", or "unlimited".

    Parameters:
    :param ctx:     Click context.
    :param param:   Click parameter name.
    :param value:   The rate limit to validate.
    """

    try:
        validate_rate_limit(value)
    except ValueError as e:
        click.secho(str(e), **MsgStyle.ERROR)
        raise click.Abort()
    return value


def validate_color_cli(ctx, param, value):
    """
    Optional parameter validation

    Validates that a given value is a valid hex color code.

    Parameters:
    :param ctx:     Click context.
    :param param:   Click parameter name.
    :param value:   The color code to validate.
    """

    try:
        validate_color_hex(value)
    except ValueError as e:
        click.secho(str(e), **MsgStyle.ERROR)
        raise click.Abort()


def validate_url_cli(ctx, param, value):
    """
    Optional parameter validation

    Validates that a given value is a valid URL format using regex.

    Parameters:
    :param ctx:     Click context.
    :param param:   Click parameter name.
    :param value:   The URL to validate.
    """

    try:
        validate_url(value)
    except ValueError as e:
        click.secho(str(e), **MsgStyle.ERROR)
        raise click.Abort()


def tabulate_account_assets(assets):
    """
    Print a tabulated representation of the given assets.

    Args:
        assets: an iterable of GenericAsset objects

    """
    asset_data = [
        (
            asset.id,
            asset.name,
            asset.generic_asset_type.name,
            asset.parent_asset_id,
            asset.location,
        )
        for asset in assets
    ]
    click.echo(
        tabulate(asset_data, headers=["ID", "Name", "Type", "Parent ID", "Location"])
    )


class NestedDictParamType(click.ParamType):
    """Click parameter type that parses a JSON object or a Python-literal dict string.

    Accepts both JSON double-quoted syntax (``{"key": "value"}``) and Python-literal
    single-quoted syntax (``{'key': 'value'}``).  Used for CLI options whose Marshmallow
    field type is ``fields.List(fields.Nested(...))`` (one dict per occurrence) or
    ``fields.Dict`` (a single dict).
    """

    name = "DICT"

    def convert(self, value, param, ctx):
        if isinstance(value, dict):
            return value
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            try:
                parsed = ast.literal_eval(value)
            except (ValueError, SyntaxError):
                self.fail(
                    f"Cannot parse as a JSON object or Python-literal dict: {value!r}",
                    param,
                    ctx,
                )
        # A parsable non-object (e.g. a list or a number) would otherwise travel on,
        # only to be rejected further downstream by Marshmallow with "Not a valid mapping type".
        if not isinstance(parsed, dict):
            self.fail(
                f'Expected a mapping such as \'{{"key": "value"}}\', but got {type(parsed).__name__}: {value!r}',
                param,
                ctx,
            )
        return parsed


class JSONOrFile(click.ParamType):

    name = "JSON_OR_FILE"

    def convert(self, value, param, ctx):
        """
        Converts the input value to a Python dictionary.

        Args:
            value (str): The input string from the command line.
            param (click.Parameter): The parameter instance.
            ctx (click.Context): The context instance.

        Returns:
            dict: The parsed JSON data.

        Raises:
            click.BadParameter: If the input is not a valid file path or JSON string.
        """
        if not value:
            return None

        # Try to treat the value as a file path first.
        if os.path.isfile(value):
            try:
                with open(value, "r") as f:
                    return json.load(f)
            except (IOError, json.JSONDecodeError) as e:
                # If there's an issue reading the file or parsing its content,
                # raise an informative error.
                self.fail(
                    f"Could not read or parse JSON file '{value}': {e}", param, ctx
                )

        # If it's not a file, assume it's a JSON string.
        try:
            return json.loads(value)
        except json.JSONDecodeError as e:
            # If the string is not valid JSON, raise an error.
            self.fail(
                f"Invalid JSON string or file path. Got: '{value}'. JSON parsing error: {e}",
                param,
                ctx,
            )


def floor_to_resolution(dt: datetime, resolution: timedelta) -> datetime:
    delta_seconds = resolution.total_seconds()
    floored = dt.timestamp() - (dt.timestamp() % delta_seconds)
    return datetime.fromtimestamp(floored, tz=dt.tzinfo)


def split_commas(ctx, param, value):
    """Converge comma-separated lists of items with a list of unique items."""
    if not value:
        return []
    result = []
    for v in value:
        result.extend(v.split(","))
    return list(set([x.strip() for x in result if x.strip()]))


def add_cli_options_from_schema(
    schema,
    *,
    hidden: bool = False,
    force_optional: bool = False,
    exclude: tuple[str, ...] = (),
):
    """Decorator to add CLI options based on a Marshmallow schema's fields.

    Set hidden to keep the options out of the command's help text, which is useful for a command whose help should focus on its own options,
    while still accepting the schema's options.
    Set force_optional to let a field that the schema requires be omitted on the command line,
    so it can be supplied by another route (such as a parameters file) and be validated by the schema itself.
    Set exclude to leave out the fields with these names, such as a field the command declares an option for itself.
    """

    def decorator(command):
        for field_name, field in reversed(schema.fields.items()):
            if field_name in exclude:
                continue
            cli = field.metadata.get("cli")
            if not cli:
                continue

            option_names = cli["option"]
            option_aliases = cli.get("aliases", [])
            options = [option_names] + option_aliases

            # build help text from field description and example, and optionally extra help provided in the cli metadata
            help_text = field.metadata.get("description", "")

            extra_help = cli.get("extra_help")
            if extra_help:
                help_text += f"\n{extra_help}"

            example = field.metadata.get("example")
            if example is not None:
                help_text += f"\nExample: {example}"

            kwargs = {
                "help": help_text,
                "required": field.required and not force_optional,
                # "default": field.load_default,
            }
            if hidden:
                kwargs["hidden"] = True

            if cli.get("is_flag"):
                kwargs["is_flag"] = True

            # Transfer the original field type
            if isinstance(field, MarshmallowClickMixin):
                kwargs["type"] = str
            elif isinstance(field, fields.List):
                kwargs["multiple"] = True
                if isinstance(field.inner, fields.Nested):
                    # Each value is a dict string; parse it at the Click level.
                    kwargs["type"] = NestedDictParamType()
                else:
                    kwargs["type"] = str
            elif isinstance(field, fields.Dict):
                # The value is a single dict string; parse it at the Click level.
                kwargs["type"] = NestedDictParamType()

            command = click.option(*options, **kwargs)(command)

        return command

    return decorator
