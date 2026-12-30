"""Registered automation handlers and the worker for plugin data generators."""

from __future__ import annotations

from copy import copy
from dataclasses import dataclass
from datetime import timedelta
import re

from flask import current_app
from marshmallow import RAISE, ValidationError, Schema
from rq.job import Job
from packaging.version import Version
from werkzeug.exceptions import Forbidden

from flexmeasures.data import db
from flexmeasures.data.models.data_sources import DataGenerator
from flexmeasures.data.services.automations import (
    record_outcome_on_automation_run,
    _via,
)
from flexmeasures.utils.job_utils import KNOWN_JOB_QUEUES, job_result_ttl


class AutomationPayloadValidationError(ValidationError):
    """A plugin payload error that identifies configuration versus run parameters."""


def load_automation_payload(schema: Schema, payload: dict, field: str) -> dict:
    """Load a strict plugin schema and retain the payload's field in errors."""
    try:
        return schema.load(payload, unknown=RAISE)
    except ValidationError as exc:
        raise AutomationPayloadValidationError({field: exc.messages}) from exc


@dataclass(frozen=True)
class AutomationHandler:
    """Declare a type backed by a generator with configuration and parameter schemas.

    Plugins expose instances in ``__automation_types__``.
    Generator sensor properties must enumerate every sensor read or written by the computation.
    Credentials belong in server settings, never configuration or parameters persisted by this handler.

    Set ``safe_to_retry`` if a job of this type that failed can be run again without harm, also when it failed halfway,
    which lets its automations retry failed jobs (see ``max-job-retries``), and always retries a job that the platform failed, such as by losing its worker.
    A job that only fetches data and records it is safe to run again, as its results are saved all together or not at all.
    A job that acts on the outside world, such as by sending a command to a device, may not be, so this is off by default.

    Set ``safe_to_requeue`` if a run of this type can be queued again after queueing it failed,
    which lets its automations retry that (see ``max-dispatch-attempts``).
    The handler's own ``run`` queues the run's job under an ID derived from the run, so a second attempt queues it only if the first one did not.
    A handler that overrides ``run`` to queue its jobs in a way of its own may queue the same work twice, so this is off by default.
    """

    type_id: str
    display_name: str
    generator_class: type[DataGenerator] | None = None
    queue: str = "ingestion"
    result_noun: str = "result"
    safe_to_retry: bool = False
    safe_to_requeue: bool = False

    def _generator_from_source(
        self, source, check_permissions: bool, config_given: bool
    ) -> DataGenerator:
        """Set up this type's data generator from an existing data source, as the user named it.

        The built-in types do this in `_prepare_builtin_automation`, and a type registered by a plugin is held to the same rules.
        """
        # Naming a source hands its configuration over and records the automation's results under it,
        # so it takes more than being allowed to read what it computed: it has to be a source the user may work with.
        if check_permissions:
            from flexmeasures.data.services.data_sources import user_may_use_source

            if not user_may_use_source(source):
                exception = Forbidden()
                exception.api_message = f"You cannot define an automation on data source {source.id}, which is not yours to work with."
                raise exception
        try:
            generator = copy(source.data_generator)
        except NotImplementedError as exc:
            raise ValidationError(
                f"The source stores no data generator this server can set up: {exc}"
            ) from exc
        if type(generator) is not self.generator_class:
            raise ValidationError("The source does not belong to this automation type.")
        installed_version = self.installed_generator_version()
        if source.version != installed_version:
            # Every run checks this too (see `resolve_plugin_generator`),
            # so an automation which cannot pass it is refused here rather than at every run it will ever have.
            raise ValidationError(
                f"The source stores generator version {source.version},"
                f" while version {installed_version} is installed."
            )
        load_automation_payload(
            self.generator_class._config_schema,
            source.attributes.get("data_generator", {}).get("config", {}),
            "config",
        )
        if config_given:
            raise ValidationError("Use either a source or configuration, not both.")
        return generator

    def prepare(
        self,
        asset,
        cronstr: str,
        timezone: str | None = None,
        parameters: dict | None = None,
        generator_class: str | None = None,
        config: dict | None = None,
        source=None,
        check_permissions: bool = False,
        source_is_kept: bool = False,
        kept_sensor_ids: dict[str, set[int]] | None = None,
    ):
        """Validate an automation's definition, and look up or create the data source storing its generator config.

        Creating an automation and editing one both go through here, so an edit is held to the same rules as a creation.
        See `_prepare_builtin_automation` for the parameters.

        :returns: a `PreparedAutomation`.
        """
        from flexmeasures.data.models.automations import (
            get_default_automation_timezone,
        )
        from flexmeasures.data.services.automations import (
            PreparedAutomation,
            _prepare_builtin_automation,
            check_edited_sensor_access,
        )
        from flexmeasures.data.services.data_generators import (
            annotation_sources,
            check_annotation_source_access,
            check_sensor_access,
            resolve_data_generator_sensors,
        )

        if self.generator_class is None:
            if self.type_id == "forecasting":
                generator_class = generator_class or "TrainPredictPipeline"
            return _prepare_builtin_automation(
                asset,
                cronstr=cronstr,
                timezone=timezone,
                automation_type=self.type_id,
                parameters=parameters,
                generator_class=generator_class,
                config=config,
                source=source,
                check_permissions=check_permissions,
                source_is_kept=source_is_kept,
                kept_sensor_ids=kept_sensor_ids,
            )
        if generator_class not in (None, self.generator_class.__name__):
            raise ValidationError("This automation type determines its data generator.")
        if source is not None:
            generator = self._generator_from_source(
                source,
                check_permissions=check_permissions and not source_is_kept,
                config_given=bool(config),
            )
        else:
            loaded_config = load_automation_payload(
                self.generator_class._config_schema,
                config or {},
                "config",
            )
            generator = self.generator_class(
                config=self.generator_class._config_schema.dump(loaded_config)
            )
        parameters = parameters or {}
        loaded = load_automation_payload(
            generator._parameters_schema, parameters, "parameters"
        )
        sensors = resolve_data_generator_sensors(generator, loaded)
        if check_permissions:
            if kept_sensor_ids is not None:
                check_edited_sensor_access(**sensors, kept_sensor_ids=kept_sensor_ids)
            else:
                check_sensor_access(**sensors)
            check_annotation_source_access(annotation_sources(generator))
        validate_output_scope(asset.id, sensors["output_sensors"])
        if source is None:
            from flexmeasures.data.services.data_sources import get_or_create_source

            source_info = generator.get_data_source_info()
            source_info["version"] = str(
                Version(str(getattr(self.generator_class, "__version__", "0.1")))
            )
            source_info["attributes"] = {
                "data_generator": {
                    "config": generator._config_schema.dump(generator._config)
                }
            }
            # As for the built-in types, the source belongs to the organisation whose asset the automation hangs off.
            # On a public asset, it goes by the sensors written to, and then by the organisation the plugin says provides the data.
            generator._data_source = get_or_create_source(
                **source_info,
                account=asset.owner
                or generator.derive_source_account(sensors["output_sensors"]),
            )
        return PreparedAutomation(
            generator=generator.data_source,
            parameters=parameters,
            timezone=timezone or get_default_automation_timezone(asset),
            warnings=[],
            data_generator=generator,
            input_sensors=sensors["input_sensors"],
            output_sensors=sensors["output_sensors"],
        )

    def create(self, **kwargs):
        """Validate and create the automation without committing it."""
        from flexmeasures.data.models.automations import Automation
        from flexmeasures.data.models.audit_log import AssetAuditLog
        from flexmeasures.data.services.automations import _create_builtin_automation

        if self.generator_class is None:
            if self.type_id == "forecasting":
                kwargs["generator_class"] = (
                    kwargs.get("generator_class") or "TrainPredictPipeline"
                )
            return _create_builtin_automation(**kwargs)
        asset = kwargs["asset"]
        prepared = self.prepare(
            asset,
            cronstr=kwargs["cronstr"],
            timezone=kwargs.get("timezone"),
            parameters=kwargs.get("parameters"),
            generator_class=kwargs.get("generator_class"),
            config=kwargs.get("config"),
            source=kwargs.get("source"),
            check_permissions=bool(kwargs.get("check_permissions")),
        )
        automation = Automation(
            asset_id=asset.id,
            type=self.type_id,
            name=kwargs["name"],
            cronstr=kwargs["cronstr"],
            active=kwargs.get("active", True),
            critical=kwargs.get("critical", False),
            generator=prepared.generator,
            parameters=prepared.parameters,
            timezone=prepared.timezone,
        )
        db.session.add(automation)
        db.session.flush()
        AssetAuditLog.add_record(
            asset,
            f"Created automation '{automation.name}' ({automation.id}) via {_via(kwargs.get('origin', 'API'))}.",
        )
        return automation, prepared.warnings

    def installed_generator_version(self) -> str:
        """The version of the generator class this server has, as a data source records it."""
        return str(Version(str(getattr(self.generator_class, "__version__", "0.1"))))

    def run(self, automation, automation_run=None, scheduled_at=None):
        """Queue work using only registered code and committed identifiers.

        A durable run (see `dispatch_automation_run`) carries the parameters and the jobs its run was planned with,
        which the built-in types read to pick up where an earlier attempt at the same run stopped.
        A plugin type's run is dispatched with the parameters its run was planned with,
        and records its one job before queueing it, so that a later attempt does not queue it again, and the run follows how the job ends.
        """
        if self.generator_class is None:
            from flexmeasures.data.services.automations import (
                _run_forecast_automation,
                _run_report_automation,
                _run_schedule_automation,
            )

            if self.type_id == "reporting":
                return _run_report_automation(
                    automation, automation_run, scheduled_at=scheduled_at
                )
            runner = {
                "forecasting": _run_forecast_automation,
                "scheduling": _run_schedule_automation,
            }[self.type_id]
            return runner(automation, automation_run, scheduled_at=scheduled_at)
        planned_parameters = (
            dict(automation_run.parameters)
            if automation_run is not None
            else dict(automation.parameters or {})
        )
        from flexmeasures.data.services.automations import (
            automation_run_job_id,
            generator_of_run,
            queue_single_job_of_run,
        )

        generator, sensors = resolve_plugin_generator(
            automation,
            self,
            parameters=planned_parameters,
            source=generator_of_run(automation, automation_run),
        )
        validate_output_scope(automation.asset_id, sensors["output_sensors"])
        source_id = generator.data_source.id
        parameters = planned_parameters
        db.session.commit()
        queue = current_app.queues[self.queue]
        trigger = {"origin": "automation", "automation_id": automation.id}
        if automation_run is not None:
            trigger["automation_run_id"] = automation_run.id
        logical_job_key = "job"

        def queue_job() -> dict:
            job = Job.create(
                execute_automation_job,
                id=(
                    automation_run_job_id(automation_run.id, logical_job_key)
                    if automation_run is not None
                    else None
                ),
                kwargs={
                    "automation_id": automation.id,
                    "data_source_id": source_id,
                    "parameters": parameters,
                },
                connection=queue.connection,
                timeout=queue._default_timeout,
                ttl=int(
                    current_app.config.get(
                        "FLEXMEASURES_JOB_TTL", timedelta(-1)
                    ).total_seconds()
                ),
                result_ttl=job_result_ttl(self.queue),
                meta={
                    "trigger": trigger,
                    "data_source_info": {"id": source_id},
                    "asset_id": automation.asset_id,
                    "asset_or_sensor": {"class": "Asset", "id": automation.asset_id},
                },
            )
            queue.enqueue_job(job)
            index_job(job.id)
            return {"job_id": job.id, "n_jobs": 1}

        def index_job(job_id: str) -> None:
            current_app.job_map.add(
                automation.asset_id,
                job_id=job_id,
                queue=self.queue,
                asset_or_sensor_type="asset",
            )

        if automation_run is None:
            return queue_job()
        return queue_single_job_of_run(
            automation_run,
            queue_job,
            logical_job_key=logical_job_key,
            kind=self.type_id,
            queue=self.queue,
            index_job=index_job,
        )


def initialize_automation_handlers(app):
    """Install built-in handlers in this application's registry."""
    app.automation_handlers = {
        "forecasting": AutomationHandler(
            "forecasting",
            "Forecasts",
            queue="forecasting",
            result_noun="forecast",
            safe_to_retry=True,
            safe_to_requeue=True,
        ),
        "scheduling": AutomationHandler(
            "scheduling",
            "Schedules",
            queue="scheduling",
            result_noun="schedule",
            safe_to_retry=True,
            safe_to_requeue=True,
        ),
        "reporting": AutomationHandler(
            "reporting",
            "Reports",
            queue="reporting",
            result_noun="report",
            safe_to_retry=True,
            safe_to_requeue=True,
        ),
    }


def register_automation_handler(app, handler: AutomationHandler):
    """Register trusted plugin code, rejecting ambiguous types and generators."""
    if not isinstance(handler, AutomationHandler):
        raise TypeError("Automation registrations must be AutomationHandler instances.")
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,79}", handler.type_id):
        raise ValueError(
            "Automation type identifiers must be lowercase letters, digits, underscores or hyphens, starting with a letter (maximum 80 characters)."
        )
    if handler.type_id in app.automation_handlers:
        raise ValueError(f"Automation type '{handler.type_id}' is already registered.")
    if handler.queue not in KNOWN_JOB_QUEUES:
        raise ValueError(f"Unknown automation queue '{handler.queue}'.")
    cls = handler.generator_class
    if (
        cls is None
        or not issubclass(cls, DataGenerator)
        or not cls.__data_generator_base__
    ):
        raise ValueError(
            "A plugin automation must declare a DataGenerator class and its __data_generator_base__."
        )
    if cls._config_schema is None or cls._parameters_schema is None:
        raise ValueError(
            "Automation generators must declare configuration and parameter schemas."
        )
    version = str(Version(str(getattr(cls, "__version__", "0.1"))))
    if (
        len(version) > 17
        or len(cls.__name__) > 80
        or len(cls.__data_generator_base__) > 80
    ):
        raise ValueError("Generator identity exceeds the DataSource storage limits.")
    registry = app.data_generators.setdefault(cls.__data_generator_base__, {})
    if cls.__name__ in registry and registry[cls.__name__] is not cls:
        raise ValueError(f"Data generator '{cls.__name__}' is already registered.")
    registry[cls.__name__] = cls
    app.automation_handlers[handler.type_id] = handler


def get_automation_types() -> dict[str, AutomationHandler]:
    """Return the handlers available in this application."""
    return current_app.automation_handlers


def get_automation_handler(type_id: str) -> AutomationHandler:
    """Resolve a trusted handler, failing safely when its plugin is unavailable."""
    try:
        return get_automation_types()[type_id]
    except KeyError as exc:
        raise AutomationTypeUnavailable(
            f"Automation type '{type_id}' is unavailable. Install or enable its plugin on the server and worker."
        ) from exc


def validate_automation_type(type_id: str):
    """Validate creation against the current registry, not a static type list."""
    if type_id not in get_automation_types():
        raise ValidationError(
            f"Automation type '{type_id}' is not supported (supported types: {list(get_automation_types())})."
        )


def validate_output_scope(asset_id, sensors):
    """Require plugin results to stay within the automation's asset subtree."""
    from flexmeasures.data.queries.generic_assets import asset_is_in_subtree

    for sensor in sensors:
        if not asset_is_in_subtree(asset_id, sensor.generic_asset_id):
            raise ValueError(
                f"Automation output sensor {sensor.id} must belong to asset {asset_id} or one of its descendants."
            )


def resolve_plugin_generator(automation, handler, parameters=None, source=None):
    """Resolve the declared generator and sensors without sharing mutable run state.

    :param source: the data source to compute with, such as the one a run was planned with; defaults to the automation's own.
    """
    from flexmeasures.data.services.data_generators import (
        resolve_data_generator_sensors,
    )

    source = source if source is not None else automation.generator
    if source is None:
        raise ValueError(f"Automation {automation.id} has no data source to run.")
    installed_version = handler.installed_generator_version()
    if source.version != installed_version:
        raise ValueError(
            f"Automation {automation.id} uses generator version {source.version},"
            f" but version {installed_version} is installed. Recreate the automation with the installed plugin version."
        )
    generator = copy(source.data_generator)
    if type(generator) is not handler.generator_class:
        raise ValueError(
            f"Data source {source.id} does not belong to automation type '{automation.type}'."
        )
    generator._parameters = None
    loaded = generator._parameters_schema.load(
        dict(automation.parameters or {}) if parameters is None else parameters,
        unknown=RAISE,
    )
    return generator, resolve_data_generator_sensors(generator, loaded)


def user_has_permission(user, entity, permission: str) -> bool:
    """Whether a given user, rather than the one making the request, holds a permission on an entity."""
    from flexmeasures.auth.policy import user_has_admin_access, user_matches_principals

    return user_has_admin_access(user, permission) or user_matches_principals(
        user, entity.__acl__().get(permission, [])
    )


class RunsRefused(Forbidden):
    """A run refused because the user whom the automation runs as may not run it.

    The refusal says why, without saying how to take the runs over, as the CLI, the API and the edit form each do that in their own way.
    Where the refusal is stored and shown later (the last error of a run), it stays without such a hint.
    The reason names the kind of refusal for machines, as an automation's status does (see `flexmeasures.data.services.automation_status`).
    The user's problem says the same about the user alone, without saying the automation runs as them,
    for a user named to run it, whom it does not run as as long as the edit naming them is refused.
    """

    def __init__(
        self,
        refusal: str,
        automation_id: int,
        reason: str = "run-user-lacks-access",
        user_problem: str = "",
    ):
        super().__init__(refusal)
        self.refusal = refusal
        self.automation_id = automation_id
        self.reason = reason
        self.user_problem = user_problem or refusal


class AutomationTypeUnavailable(NotImplementedError):
    """Raised when an automation's type is not registered here, because the plugin defining it is not installed or not enabled."""


def check_execution_access(automation, sensors):
    """Recheck the current permissions of the user whom the automation runs as (its creator, unless taken over), for unattended execution.

    A null identity denotes trusted CLI creation or a legacy automation. A deleted
    identity remains stored and fails closed, rather than reverting to CLI trust.

    :raises RunsRefused: if that user is missing or inactive, or lacks a permission.
    """
    from flexmeasures.data.models.user import User

    if automation.execution_user_id is None:
        return
    from flexmeasures.data.services.automations import describe_run_user

    user = db.session.get(User, automation.execution_user_id, populate_existing=True)
    run_user = describe_run_user(automation.execution_user_id)
    if user is None or not user.active:
        raise RunsRefused(
            f"Automation {automation.id} runs as {run_user}, who is missing or inactive.",
            automation.id,
            reason="run-user-inactive",
            user_problem=f"{run_user} is missing or inactive.",
        )
    for entities, permission in (
        ([automation.asset], "read"),
        (sensors["input_sensors"], "read"),
        (sensors["output_sensors"], "create-children"),
    ):
        for entity in entities:
            if not user_has_permission(user, entity, permission):
                lacks = f"does not have '{permission}' permission on {_kind_of(automation, entity)} {entity.id}."
                raise RunsRefused(
                    f"Automation {automation.id} runs as {run_user}, who {lacks}",
                    automation.id,
                    user_problem=f"{run_user} {lacks}",
                )


def _kind_of(automation, entity) -> str:
    """Name the kind of entity a run checks access to: the automation's asset, a sensor, or an account or asset whose annotations it reads."""
    if entity is automation.asset:
        return "asset"
    return {"Account": "account", "GenericAsset": "asset"}.get(
        type(entity).__name__, "sensor"
    )


@record_outcome_on_automation_run
def execute_automation_job(
    automation_id: int, data_source_id: int, parameters: dict
) -> dict:
    """Compute and persist declared results with provenance in a plugin-enabled worker.

    The job computes with the data source and the parameters it was queued with,
    also when the automation has been edited since, the way a job of a built-in type does.
    Its sensors are still checked against the access of the user whose access the automation's runs check now.
    The job's result lists its outputs as a report job's result does (see `run_report_job`).
    """
    from flexmeasures.data.models.automations import Automation
    from flexmeasures.data.models.data_sources import DataSource
    from flexmeasures.data.services.generator_results import (
        check_generator_results,
        describe_generator,
        outputs_of_job_result,
        save_generator_results,
    )

    automation = db.session.get(Automation, automation_id, populate_existing=True)
    if automation is None:
        raise ValueError(f"Automation {automation_id} is missing.")
    handler = get_automation_handler(automation.type)
    source = db.session.get(DataSource, data_source_id)
    if source is None:
        raise ValueError(
            f"Data source {data_source_id}, which automation {automation_id} was queued with, is missing."
        )
    generator, sensors = resolve_plugin_generator(
        automation, handler, parameters, source=source
    )
    validate_output_scope(automation.asset_id, sensors["output_sensors"])
    check_execution_access(automation, sensors)
    output_ids = {sensor.id for sensor in sensors["output_sensors"]}
    results = generator.compute(parameters=parameters)
    # The declared outputs are the ones the automation was checked against, so judge every result by them before saving any.
    check_generator_results(
        results, output_ids, describe_generator(generator), automation.id
    )
    saved = save_generator_results(results)
    db.session.commit()
    return {"outputs": outputs_of_job_result(saved)}
