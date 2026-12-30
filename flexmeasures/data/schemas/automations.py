from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter
from croniter.croniter import CroniterBadDateError
from marshmallow import (
    fields,
    validate,
    validates,
    validates_schema,
    Schema,
    ValidationError,
)

from flexmeasures.data import db, ma
from flexmeasures.data.automations import validate_automation_type
from flexmeasures.data.models.automations import Automation
from flexmeasures.data.schemas.sources import DataSourceIdField
from flexmeasures.data.schemas.times import DurationField, TimezoneField
from flexmeasures.data.schemas.utils import (
    get_by_id,
    FMValidationError,
    MarshmallowClickMixin,
    with_appcontext_if_needed,
)

# The longest an automation may wait before retrying, which keeps a retry close to the run it belongs to.
MAX_RETRY_DELAY = timedelta(days=1)
MAX_DISPATCH_ATTEMPTS = 20
MAX_JOB_RETRIES = 10


class RetryDelayField(DurationField):
    """A positive ISO 8601 duration of at most a day, in whole minutes, such as PT10M, to wait before a retry."""

    def _deserialize(self, value, attr, data, **kwargs) -> timedelta:
        delay = super()._deserialize(value, attr, data, **kwargs)
        if not isinstance(delay, timedelta):
            raise ValidationError(
                f"{value} is not a fixed duration; give one in days, hours and minutes, such as PT10M."
            )
        if not timedelta(0) < delay <= MAX_RETRY_DELAY:
            raise ValidationError(
                f"A retry delay has to be longer than zero and at most {MAX_RETRY_DELAY.days} day."
            )
        return delay

    def _serialize(self, value, attr, obj, **kwargs):
        if value is None:
            return None
        return super()._serialize(value, attr, obj, **kwargs)


RETRY_SETTING_DESCRIPTIONS = {
    "max_dispatch_attempts": "How often a runner may try to queue the jobs of one scheduled run, the first try included,"
    f" before giving up on it (1 to {MAX_DISPATCH_ATTEMPTS}). Null keeps the default of 5."
    " An automation of a plugin's type can only set this if the plugin declares its runs safe to queue again.",
    "dispatch_retry_delay": "How long to wait before trying again to queue the jobs of a run, after a try that failed, as an ISO 8601 duration of at most a day, such as PT10M."
    " Null waits longer after each try: not at all after the first, then 1, 2, 4 minutes, and so on, up to an hour."
    " An automation of a plugin's type can only set this if the plugin declares its runs safe to queue again.",
    "max_job_retries": "How often a failed job of a scheduled run is queued again, before the run counts as failed"
    f" (0 to {MAX_JOB_RETRIES}). Defaults to 0, which does not retry jobs that failed by themselves."
    " A job that lost its worker is retried once in any case, and one that lost its connection to the database or Redis twice."
    " Only failed jobs and the jobs waiting for them are queued again, and only until the automation's next run is due."
    " An automation of a plugin's type can only set this if the plugin declares its jobs safe to retry.",
    "job_retry_delay": "How long a failed job waits before it is queued again, as an ISO 8601 duration of at most a day, such as PT10M."
    " Null waits 1 minute.",
}


RETRY_SETTING_EXAMPLES = {
    "max_dispatch_attempts": 5,
    "dispatch_retry_delay": "PT5M",
    "max_job_retries": 2,
    "job_retry_delay": "PT10M",
}


def retry_setting_field(name: str, for_update: bool = False) -> fields.Field:
    """A field setting how an automation retries, for a request schema.

    On creation, a field left out takes its default; on an update, a field left out keeps the current value, and null restores the default.
    """
    kwargs: dict = dict(
        data_key=name.replace("_", "-"),
        allow_none=True,
        metadata={
            "description": RETRY_SETTING_DESCRIPTIONS[name],
            "example": RETRY_SETTING_EXAMPLES[name],
        },
    )
    if not for_update:
        kwargs["load_default"] = 0 if name == "max_job_retries" else None
    if name == "max_dispatch_attempts":
        return fields.Int(
            validate=validate.Range(min=1, max=MAX_DISPATCH_ATTEMPTS), **kwargs
        )
    if name == "max_job_retries":
        return fields.Int(validate=validate.Range(min=0, max=MAX_JOB_RETRIES), **kwargs)
    return RetryDelayField(**kwargs)


class CronField(MarshmallowClickMixin, fields.Str):
    """Field that validates a cron string (e.g. ``"0 6 * * *"``)."""

    def _deserialize(self, value, attr, obj, **kwargs) -> str:
        value = super()._deserialize(value, attr, obj, **kwargs)
        if len(value.split()) != 5:
            raise FMValidationError(
                "Automation cron expressions must contain exactly five fields "
                "(minute, hour, day of month, month, and day of week)."
            )
        if not croniter.is_valid(value):
            raise FMValidationError(f"'{value}' is not a valid cron string.")
        try:
            croniter(value, datetime(2000, 1, 1, tzinfo=timezone.utc)).get_next(
                datetime
            )
        except CroniterBadDateError as exc:
            raise FMValidationError(
                f"'{value}' does not match any possible date."
            ) from exc
        return value


class AutomationIdField(MarshmallowClickMixin, fields.Int):
    """Field that deserializes to an Automation and serializes back to an integer."""

    @with_appcontext_if_needed()
    def _deserialize(self, value, attr, obj, **kwargs) -> Automation:
        """Turn an automation id into an Automation."""
        value = super()._deserialize(value, attr, obj, **kwargs)
        automation = get_by_id(Automation, value)
        if automation is None:
            raise FMValidationError(f"No automation found with id {value}.")
        return automation

    def _serialize(self, automation, attr, data, **kwargs):
        """Turn an Automation into an automation id."""
        return automation.id


class ReadableAutomationIdField(AutomationIdField):
    """Field that only finds an automation the current user may read.

    One they may not read gets the answer of one that does not exist, so that trying IDs does not reveal which ones do.
    Nobody is logged in on the command line, where this makes no difference.
    """

    def _deserialize(self, value, attr, obj, **kwargs) -> Automation:
        from flask_security import current_user
        from werkzeug.exceptions import Forbidden, Unauthorized

        from flexmeasures.auth.policy import check_access

        automation = super()._deserialize(value, attr, obj, **kwargs)
        if current_user and current_user.is_authenticated:
            try:
                check_access(automation, "read")
            except (Forbidden, Unauthorized):
                raise FMValidationError(f"No automation found with id {automation.id}.")
        return automation


class AutomationDependencySchema(Schema):
    """One automation whose runs another automation's runs wait for."""

    # The loaded names are the ones `set_automation_dependencies` takes.
    upstream = ReadableAutomationIdField(
        required=True,
        data_key="automation",
        metadata={
            "description": "ID of the automation to wait for. It may recur on another schedule.",
            "example": 4,
        },
    )
    allow_failure = fields.Bool(
        load_default=False,
        data_key="allow-failure",
        metadata={
            "description": "Whether a run goes ahead when the upstream run failed or did not happen, rather than being skipped.",
            "example": False,
        },
    )


DEPENDS_ON_DESCRIPTION = (
    "The automations whose runs each run of this automation waits for: their latest runs due at or before its own scheduled time."
    " A run queues its jobs once these have ended, and is skipped if one of them failed, unless its dependency allows for failure."
    " Upstream automations can be on any asset you can read, and may recur on another schedule."
    " A run on demand does not wait."
)


class AutomationCreationSchema(Schema):
    """Request schema for creating an automation (the asset comes from the URL path).

    The parameters are validated separately, by the schema matching the automation type.
    """

    # The loaded names are the ones `create_automation` takes, so an endpoint can hand it the whole request.
    automation_type = fields.Str(
        data_key="type",
        load_default="forecasting",
        validate=validate_automation_type,
        metadata={
            "description": "Registered automation type: forecasting, scheduling, reporting, or a type provided by an installed plugin."
        },
    )
    name = fields.Str(required=True, validate=validate.Length(min=1, max=80))
    cronstr = CronField(required=True, data_key="cron")
    timezone = TimezoneField(
        load_default=None,
        metadata={
            "description": "IANA timezone in which the cron expression is interpreted. Defaults to the asset's own timezone, taken from its timezone attribute or one of its sensors, and to the server's FLEXMEASURES_TIMEZONE if the asset has neither.",
            "example": "Europe/Amsterdam",
        },
    )
    active = fields.Bool(load_default=True)
    critical = fields.Bool(
        load_default=False,
        metadata={
            "description": "Whether this automation is critical to the organisation."
            " It changes nothing about how the automation runs or how its failures are retried;"
            " it decides whether a failed run is handed to the host's critical-automation-failure hooks."
        },
    )
    monitored = fields.Bool(
        load_default=True,
        metadata={
            "description": "Whether `flexmeasures monitor automations` reports this automation's failed runs. Runs that failed while it was not monitored are reported once it is monitored again. Only the host's admins and the account-admins of the asset's organisation may create an unmonitored automation.",
            "example": True,
        },
    )
    max_dispatch_attempts = retry_setting_field("max_dispatch_attempts")
    dispatch_retry_delay = retry_setting_field("dispatch_retry_delay")
    max_job_retries = retry_setting_field("max_job_retries")
    job_retry_delay = retry_setting_field("job_retry_delay")
    parameters = fields.Dict(keys=fields.Str(), load_default=dict)
    generator_class = fields.Str(
        data_key="data-generator",
        load_default=None,
        allow_none=True,
        metadata={
            "description": "Class of the data generator that computes this automation's results, reported back as the automation's `source`."
            " A forecast automation defaults to TrainPredictPipeline, a report automation has to name its reporter (such as PandasReporter),"
            " a plugin type declares its generator, and a schedule automation's generator follows from the asset and the flex config.",
            "example": "TrainPredictPipeline",
        },
    )
    config = fields.Dict(
        keys=fields.Str(),
        load_default=dict,
        metadata={
            "description": "Configuration stored on the data generator, as opposed to the `parameters` it runs with. Used by forecast, report and plugin automation types.",
            "example": {},
        },
    )
    source = DataSourceIdField(
        required=False,
        # Leaving the source out and sending a null one both mean that the automation sets up its own data generator,
        # which is what a client sends when it fills in the rest of the form and leaves the source field empty.
        allow_none=True,
        metadata={
            "description": "ID of an existing data source to reuse, instead of naming a `data-generator` and its `config`.",
            "example": 6,
        },
    )
    dependencies = fields.List(
        fields.Nested(AutomationDependencySchema),
        data_key="depends-on",
        load_default=list,
        metadata={
            "description": DEPENDS_ON_DESCRIPTION,
            "example": [{"automation": 4, "allow-failure": False}],
        },
    )

    @validates_schema
    def validate_generator_is_named_once(self, data: dict, **kwargs):
        """A data source already determines the data generator and its config, so the two ways of naming one are exclusive."""
        if data.get("source") is None:
            return
        named_alongside = [
            data_key
            for data_key, value in (
                ("data-generator", data.get("generator_class")),
                ("config", data.get("config")),
            )
            if value
        ]
        if named_alongside:
            raise ValidationError(
                f"{' and '.join(named_alongside)} cannot be combined with source:"
                " a data source already stores the data generator and the configuration it runs under.",
                field_name="source",
            )
        if data.get("automation_type") == "scheduling":
            raise ValidationError(
                "A schedule automation cannot name a source:"
                " its data source follows from the asset and the flex config, and is resolved afresh on every run.",
                field_name="source",
            )


class AutomationUpdateSchema(Schema):
    """Request schema for updating an automation.

    The parameters, data generator, config and data source are validated separately, as on creation, against the automation's type.
    """

    name = fields.Str(validate=validate.Length(min=1, max=80))
    cronstr = CronField(data_key="cron")
    timezone = TimezoneField(
        metadata={
            "description": "IANA timezone in which the cron expression is interpreted.",
            "example": "Europe/Amsterdam",
        }
    )
    active = fields.Bool()
    dependencies = fields.List(
        fields.Nested(AutomationDependencySchema),
        data_key="depends-on",
        metadata={
            "description": DEPENDS_ON_DESCRIPTION
            + " Replaces the automations it depended on; send an empty list to have its runs wait for none.",
            "example": [{"automation": 4, "allow-failure": True}],
        },
    )
    critical = fields.Bool()
    monitored = fields.Bool(
        metadata={
            "description": "Whether `flexmeasures monitor automations` reports this automation's failed runs. Runs that failed while it was not monitored are reported once it is monitored again. Only the host's admins and the account-admins of the asset's organisation may change it.",
            "example": True,
        },
    )
    max_dispatch_attempts = retry_setting_field(
        "max_dispatch_attempts", for_update=True
    )
    dispatch_retry_delay = retry_setting_field("dispatch_retry_delay", for_update=True)
    max_job_retries = retry_setting_field("max_job_retries", for_update=True)
    job_retry_delay = retry_setting_field("job_retry_delay", for_update=True)
    parameters = fields.Dict(
        keys=fields.Str(),
        metadata={
            "description": "New parameters, replacing the current ones as a whole.",
        },
    )
    generator_class = fields.Str(
        data_key="data-generator",
        metadata={
            "description": "Class of a new data generator. Leaving out the config keeps the current one.",
            "example": "TrainPredictPipeline",
        },
    )
    config = fields.Dict(
        keys=fields.Str(),
        metadata={
            "description": "New configuration for the data generator, replacing the current one as a whole."
            " The automation moves to the data source storing it, and the old data source is left as it is.",
            "example": {},
        },
    )
    source = DataSourceIdField(
        metadata={
            "description": "ID of an existing data source to move the automation to, instead of naming a `data-generator` and its `config`.",
            "example": 6,
        },
    )
    run_as_me = fields.Bool(
        data_key="run-as-me",
        metadata={
            "description": "Have the automation run as you from now on, so that every run checks your access,"
            " rather than that of the user it runs as now (its creator, at first)."
            " Without it, a change of what the automation computes has to pass the access checks of both you and that user."
            " Use this to take over an automation whose runs are refused, for instance because that user's account was deactivated, or they no longer have access to one of its sensors.",
            "example": True,
        },
    )
    run_as = fields.Int(
        data_key="run-as",
        metadata={
            "description": "ID of the user to have the automation run as from now on, so that every run checks their access."
            " Only admins and the account-admins of the asset's organisation may name someone else; naming yourself is the same as `run-as-me`."
            " The change is refused when that user could not run the automation, as every run would then be refused.",
            "example": 2,
        },
    )

    @validates_schema
    def validate_run_user_is_named_once(self, data: dict, **kwargs):
        """Running as yourself and running as someone else are two answers to the same question, so they are exclusive."""
        if data.get("run_as_me") and data.get("run_as") is not None:
            raise ValidationError(
                "run-as cannot be combined with run-as-me: name the user to run as, or have it run as you.",
                field_name="run-as",
            )

    @validates_schema
    def validate_generator_is_named_once(self, data: dict, **kwargs):
        """A data source already determines the data generator and its config, so the two ways of naming one are exclusive."""
        if data.get("source") is None:
            return
        named_alongside = [
            data_key
            for data_key, field_name in (
                ("data-generator", "generator_class"),
                ("config", "config"),
            )
            if field_name in data
        ]
        if named_alongside:
            raise ValidationError(
                f"{' and '.join(named_alongside)} cannot be combined with source:"
                " a data source already stores the data generator and the configuration it runs under.",
                field_name="source",
            )


class AutomationSchema(ma.SQLAlchemySchema):
    """Automation schema, with validations."""

    class Meta:
        model = Automation

    id = ma.auto_field(dump_only=True)
    created_at = ma.auto_field(dump_only=True, data_key="created-at")
    asset_id = ma.auto_field(data_key="asset")
    type = ma.auto_field()
    name = ma.auto_field(required=True)
    cronstr = CronField(required=True, data_key="cron")
    timezone = TimezoneField(
        metadata={
            "description": "IANA timezone in which the cron expression is interpreted.",
            "example": "Europe/Amsterdam",
        }
    )
    cursor = fields.Method(
        serialize="dump_cursor",
        dump_only=True,
        metadata={
            "description": "Time of the most recent run this automation committed to, in the automation's own timezone, as its recurrence is read there. Runs at or before it are never queued again. It advances just before queueing, so it does not indicate that queueing or the forecast itself succeeded.",
            "example": "2026-08-05T08:00:00+02:00",
        },
    )
    next_run = fields.Method(
        serialize="dump_next_run",
        data_key="next-run",
        dump_only=True,
        metadata={
            "description": "Time of the next scheduled run after the response was generated, in the automation's own timezone, so that it reads as the clock time the recurrence names. Null for an inactive automation. Pending catch-up runs are not included.",
            "example": "2026-08-05T08:00:00+02:00",
        },
    )
    revision = ma.auto_field(
        dump_only=True,
        metadata={
            "description": "Counts the edits that changed when the automation runs or what it computes, and its reactivations; it keeps the durable runs from before and after such a change apart.",
            "example": 2,
        },
    )
    active = ma.auto_field()
    depends_on = fields.Method(
        serialize="dump_depends_on",
        data_key="depends-on",
        dump_only=True,
        metadata={
            "description": DEPENDS_ON_DESCRIPTION
            + " Each upstream automation you may read comes with its `name`, `asset` and `asset-name`.",
            "example": [
                {
                    "automation": 4,
                    "allow-failure": False,
                    "name": "Pull meter data",
                    "asset": 2,
                    "asset-name": "Site",
                }
            ],
        },
    )
    critical = ma.auto_field(
        metadata={
            "description": "Whether a failed run of this automation is handed to the host's critical-automation-failure hooks."
        }
    )
    runs_as = fields.Method(
        serialize="dump_runs_as",
        data_key="runs-as",
        dump_only=True,
        metadata={
            "description": "The user whose access every run of the automation checks: its creator, unless someone took it over with `run-as-me`, or chose someone else with `run-as`."
            " Null for an automation set up through the CLI, which is trusted, so that its runs check nobody's access."
            " The name is null if that user no longer exists.",
            "example": {"id": 2, "name": "toy-user"},
        },
    )
    status = fields.Method(
        serialize="dump_status",
        dump_only=True,
        metadata={
            "description": "Whether the automation's runs can start, and whether they work."
            " The `state` is `ok`, `runs-refused`, `runs-failing`, or `unknown` until it was first checked."
            " Refused runs come with a `reason` (`run-user-inactive`, `run-user-lacks-access`, `plugin-unavailable` or `definition-invalid`) and a `message`."
            " Failing runs, whose jobs failed in the latest run that ended since the automation's definition or recurrence last changed, come with the reason `jobs-failed` and a `message` saying on what."
            " The list of reasons may grow."
            " `since` says when the state last changed."
            " It is updated after each run, and when the automation, the user it runs as, or a sensor it involves changes.",
            "example": {
                "state": "runs-refused",
                "reason": "run-user-inactive",
                "message": "Automation 6 runs as former-colleague (user 12), who is missing or inactive.",
                "since": "2026-12-01T09:00:00+00:00",
            },
        },
    )
    monitored = ma.auto_field(
        metadata={
            "description": "Whether `flexmeasures monitor automations` reports this automation's failed runs. Runs that failed while it was not monitored are reported once it is monitored again.",
            "example": True,
        },
    )
    max_dispatch_attempts = fields.Int(
        data_key="max-dispatch-attempts",
        dump_only=True,
        allow_none=True,
        metadata={
            "description": RETRY_SETTING_DESCRIPTIONS["max_dispatch_attempts"],
            "example": None,
        },
    )
    dispatch_retry_delay = RetryDelayField(
        data_key="dispatch-retry-delay",
        dump_only=True,
        allow_none=True,
        metadata={
            "description": RETRY_SETTING_DESCRIPTIONS["dispatch_retry_delay"],
            "example": None,
        },
    )
    max_job_retries = fields.Int(
        data_key="max-job-retries",
        dump_only=True,
        metadata={
            "description": RETRY_SETTING_DESCRIPTIONS["max_job_retries"],
            "example": 2,
        },
    )
    job_retry_delay = RetryDelayField(
        data_key="job-retry-delay",
        dump_only=True,
        allow_none=True,
        metadata={
            "description": RETRY_SETTING_DESCRIPTIONS["job_retry_delay"],
            "example": "PT10M",
        },
    )

    @staticmethod
    def _in_automation_timezone(
        automation: Automation, moment: datetime | None
    ) -> str | None:
        """Render a moment as a clock time in the automation's own timezone.

        A recurrence is written in that timezone,
        so reading the times it produces back in UTC asks whoever reads them to undo the conversion themselves.
        """
        if moment is None:
            return None
        try:
            return moment.astimezone(ZoneInfo(automation.timezone)).isoformat()
        except (ValueError, ZoneInfoNotFoundError):
            # A stale or invalid stored timezone should not break the listing API.
            return moment.isoformat()

    def dump_next_run(self, automation: Automation) -> str | None:
        """Render the next scheduled run in the automation's own timezone."""
        return self._in_automation_timezone(automation, automation.next_run)

    def dump_cursor(self, automation: Automation) -> str | None:
        """Render the cursor in the automation's own timezone."""
        return self._in_automation_timezone(automation, automation.cursor)

    def dump_depends_on(self, automation: Automation) -> list[dict]:
        """Render the automations this automation's runs wait for."""
        from flexmeasures.data.services.automations import (
            serialize_automation_dependencies,
        )

        return serialize_automation_dependencies(automation)

    def dump_status(self, automation: Automation) -> dict:
        """Say whether the automation's runs can start, as stored on it."""
        from flexmeasures.data.services.automation_status import (
            serialize_automation_status,
        )

        return serialize_automation_status(automation)

    def dump_runs_as(self, automation: Automation) -> dict | None:
        """Name the user whom the automation runs as, as nothing else shows it."""
        from flexmeasures.data.models.user import User

        if automation.execution_user_id is None:
            return None
        user = db.session.get(User, automation.execution_user_id)
        return {
            "id": automation.execution_user_id,
            "name": user.username if user is not None else None,
        }

    @validates("type")
    def validate_type(self, type: str, **kwargs):
        validate_automation_type(type)
