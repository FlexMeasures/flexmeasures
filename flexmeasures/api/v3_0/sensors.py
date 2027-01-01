from __future__ import annotations

from http import HTTPStatus
import json
import math

import isodate
import numpy as np
import pandas as pd
from timely_beliefs import NominalDuration
from timely_beliefs.utils import add_resolution, fits_in, subtract_resolution
from datetime import datetime, timedelta

from flexmeasures.data.services.attribute_namespaces import attribute_namespace_changes
from flexmeasures.data.services.sensors import (
    serialize_sensor_status_data,
)

from werkzeug.exceptions import Forbidden, Unauthorized
from flask import current_app, url_for, request
from flask_classful import FlaskView, route
from flask_json import as_json
from flask_security import auth_required, current_user
from marshmallow import fields, Schema, ValidationError, validates_schema
import marshmallow.validate as validate
from rq.job import Job, JobStatus, NoSuchJobError
from webargs.flaskparser import use_args, use_kwargs
from sqlalchemy import delete, exists, select, or_

from flexmeasures.api.common.responses import (
    request_accepted_for_processing,
    request_processed,
    unrecognized_event,
    unknown_forecast,
    unknown_schedule,
    unprocessable_entity,
    fallback_schedule_redirect,
)
from flexmeasures.api.common.schemas.utils import (
    make_openapi_compatible,
    SupportsLegacyFieldAliases,
)
from flexmeasures.api.common.schemas.sensor_data import (  # noqa F401
    SensorDataDescriptionSchema,
    GetSensorDataSchema,
    GetSensorDataQuerySchema,
    PostSensorDataSchema,
    PostSensorDataRequestSchema,
)
from flexmeasures.api.common.schemas.sensors import SensorId  # noqa F401
from flexmeasures.api.common.schemas.users import AccountIdField
from flexmeasures.api.common.rate_limiting import limit_triggers
from flexmeasures.api.common.utils.args_parsing import load_optional_filters
from flexmeasures.api.common.utils.attribute_etags import (
    check_if_match,
    etag_header,
    namespace_response,
    patch_namespace,
    requested_namespace,
)
from flexmeasures.api.common.utils.api_utils import (
    process_sensor_data_ingestion,
    refuse_annotation_end_change,
)
from flexmeasures.api.v3_0.utils import (
    CLIENT_VERSION_HEADER,
    MIN_CLIENT_VERSION_FOR_GROUP_SHARES,
    client_ignores_group_shares,
    use_legacy_job_responses,
)
from flexmeasures.data.services.utils import job_status_description
from flexmeasures.api.common.utils.deprecation_utils import (
    _add_headers as add_deprecation_header,
)
from flexmeasures.auth.policy import check_access
from flexmeasures.api.v3_0.jobs import check_job_read_access
from flexmeasures.auth.decorators import permission_required_for_context
from flexmeasures.auth.loaders import (
    flex_context_loader,
    flex_context_output_loader,
    flex_model_loader,
    flex_model_output_loader,
)
from flexmeasures.data import db
from flexmeasures.data.models.annotations import (
    AccountAnnotationRelationship,
    Annotation,
    GenericAssetAnnotationRelationship,
    SensorAnnotationRelationship,
    get_or_create_annotation,
)
from flexmeasures.data.models.audit_log import AssetAuditLog
from flexmeasures.data.models.user import Account
from flexmeasures.data.models.generic_assets import GenericAsset
from flexmeasures.data.models.time_series import Sensor, TimedBelief
from flexmeasures.data.models.planning.utils import evaluate_curve
from flexmeasures.data.queries.utils import id_prefix_filter, simplify_index
from flexmeasures.data.schemas.annotations import AnnotationSchema
from flexmeasures.data.schemas.attributes import validate_cell_method_fits_resolution
from flexmeasures.data.schemas.sensors import (  # noqa F401
    SensorReference,
    SensorSchema,
    SensorIdField,
    SensorDataFileSchema,
    SensorDataFileRequestSchema,
)
from flexmeasures.data.schemas.times import (
    AwareDateTimeField,
    PlanningDurationField,
    ResolutionField,
)
from flexmeasures.data.schemas import AssetIdField, SourceIdField
from flexmeasures.api.common.schemas.search import SearchFilterField
from flexmeasures.data.schemas.scheduling import (
    GetScheduleSchema,
    ScheduleSignConvention,
)
from flexmeasures.data.schemas.units import UnitField
from flexmeasures.data.schemas.utils import FMValidationError
from flexmeasures.data.services.sensors import get_sensor_stats
from flexmeasures.data.services.automation_status import (
    commit_refreshed_automation_statuses,
)
from flexmeasures.data.services.automations import get_automations_involving_sensor
from flexmeasures.data.services.sensors import delete_sensor as delete_sensor_and_data
from flexmeasures.data.services.sensors import sensor_contains_data, timezone_is_fixed
from flexmeasures.data.services.scheduling import (
    create_scheduling_job,
    find_sequential_subjob,
    get_data_source_for_job,
    is_sequential_wrap_up_job,
)
from flexmeasures.utils.time_utils import (
    duration_isoformat,
    server_now,
    to_scheduling_resolution,
    typical_length,
)
from flexmeasures.utils.flexmeasures_inflection import join_words_into_a_list
from flexmeasures.utils.unit_utils import convert_units, unit_fits
from flexmeasures.data.models.forecasting import Forecaster
from flexmeasures.data.services.data_sources import get_data_generator
from flexmeasures.data.services.data_generators import (
    annotation_sources,
    check_annotation_source_access,
)
from flexmeasures.data.schemas.forecasting.pipeline import (
    ForecastingTriggerSchema,
)

# Instantiate schemes outside of endpoint logic to minimize response time
sensors_schema = SensorSchema(many=True)
sensor_schema = SensorSchema()
partial_sensor_schema = SensorSchema(partial=True, exclude=["generic_asset_id"])
annotation_schema = AnnotationSchema()


def _may_read_stock(stock: dict) -> bool:
    """Whether the user making the request may read the storage that an entry of ``stock-values`` is about.

    The devices of a site can belong to other organisations than the site itself.

    :param stock: An entry of ``stock-values`` in the scheduler info, with its ``asset`` and its ``state-of-charge`` sensor, if any.
    """
    references = [
        (GenericAsset, stock["asset"]),
        (Sensor, (stock["state-of-charge"] or {}).get("sensor")),
    ]
    for model, id_ in references:
        if id_ is None:
            continue
        asset_or_sensor = db.session.get(model, id_)
        if asset_or_sensor is None:
            # Since deleted, so there is no telling whose it was.
            return False
        try:
            check_access(asset_or_sensor, "read")
        except (Forbidden, Unauthorized):
            return False
    return True


def _has_group_shares(reaction_meta: dict) -> bool:
    """Whether the device belongs to a group of which a member (the device itself or another one) counts for a share of its power only."""
    return any(
        "share" in member
        for groups in reaction_meta.get("groups") or []
        for group in groups or []
        for member in group["members"]
    )


def _without_reaction(reaction_meta: dict) -> dict:
    """The reaction rules of a device that keeps to its plan: a flat curve in every slot, and no groups.

    The device still counts among those that react, as the references of the other devices leave out its power.
    """
    return {
        **reaction_meta,
        "curve": [None] * len(reaction_meta["reference"]),
        "groups": None,
    }


def _build_reaction_response(  # noqa: C901
    reaction_meta: dict,
    values: pd.Series,
    resolution: timedelta,
    to_unit: str,
    sign: int,
    device: str,
) -> list[dict]:
    """Serialize the per-slot reaction curves of one device (stored in the job meta) for the schedule response.

    Each served slot gets ``reference`` and ``curve``: the setpoint per deviation from the reference, as ``[deviation, setpoint]`` pairs with ascending deviations (see :ref:`reaction_rules`).
    A slot where the device does not react gets a flat curve at the served value.

    The curves are stored at the scheduling resolution, while the values are served at the sensor's resolution.
    Per served slot, the curves whose slots overlap it are gathered.
    Where they all agree (the same reference and the same curve) and the curve gives the served value at zero deviation, that curve is served,
    with any setpoint within the rounding tolerance of the served value set to that value, so the curve gives the served value exactly;
    otherwise the slot gets the mean of the gathered references, and a flat curve at the served value, since a mean of sub-slot plans has no single curve.
    Power values are converted from the stored unit to the unit of the served values, with their sign convention;
    a production-positive convention negates the deviations and setpoints, and reverses the order of the points, so the deviations stay ascending.

    :param reaction_meta:  Reaction rules of one device, as stored in the job meta.
    :param values:         The served schedule values, indexed by slot start.
    :param resolution:     Event resolution of the served schedule values.
    :param to_unit:        Unit of the served schedule values.
    :param sign:           Sign multiplier applied to power values (1 or -1).
    :param device:         Name of the device, for the error raised on a non-finite value.
    :returns:              One reaction object per served schedule value.
    :raises ValueError:    When a stored value is not finite, or a served slot has no rule, which would be a scheduler bug.
    """
    rule_resolution = pd.Timedelta(isodate.parse_duration(reaction_meta["resolution"]))
    rule_index = pd.date_range(
        start=pd.Timestamp(reaction_meta["start"]),
        periods=len(reaction_meta["reference"]),
        freq=rule_resolution,
    )
    rules = pd.DataFrame(
        {
            "reference": reaction_meta["reference"],
            "curve": pd.Series(reaction_meta["curve"], index=rule_index, dtype=object),
            "groups": pd.Series(
                reaction_meta.get("groups") or [None] * len(rule_index),
                index=rule_index,
                dtype=object,
            ),
        },
        index=rule_index,
    )
    from_unit = reaction_meta.get("unit", "MW")

    def convert(power_values: list[float], slot: pd.Timestamp) -> list[float]:
        """Convert a list of power values to the served unit and sign."""
        converted = convert_units(
            pd.Series(power_values, dtype=float),
            from_unit=from_unit,
            to_unit=to_unit,
            event_resolution=(
                resolution.anchor(slot)
                if isinstance(resolution, NominalDuration)
                else resolution
            ),
        )
        for value in converted:
            if not math.isfinite(value):
                raise ValueError(
                    f"The reaction rule of {device} holds a non-finite value ({value}) for the slot starting at {slot}."
                )
        return [sign * float(value) + 0.0 for value in converted]

    def served(
        reference: float,
        curve: list[list[float]],
        groups: list[dict] | None = None,
    ) -> dict:
        """A reaction object, with the device's groups where it belongs to any."""
        response_object: dict = {"reference": reference, "curve": curve}
        if groups:
            response_object["groups"] = groups
        return response_object

    def served_groups(groups: list[dict] | None, slot: pd.Timestamp) -> list[dict]:
        """The device's groups, with reference and range in the served unit and sign; a side without a limit stays None."""
        result = []
        for group in groups or []:
            reference = convert([group["reference"]], slot)[0]
            sides = [
                None if side is None else convert([side], slot)[0]
                for side in group["range"]
            ]
            if sign < 0:
                sides = sides[::-1]
            served = {
                "group": group["group"],
                "members": list(group["members"]),
                "reference": reference,
                "range": sides,
            }
            if group.get("curve"):
                # A breach-priced limit: how far the group pays to go past the range per deviation of the uncontrolled power, never past its hard power capacity.
                deviations = convert([point[0] for point in group["curve"]], slot)
                moves = convert([point[1] for point in group["curve"]], slot)
                curve = [list(point) for point in zip(deviations, moves)]
                if sign < 0:
                    curve = curve[::-1]
                served["curve"] = curve
            result.append(served)
        return result

    response_objects = []
    for slot, value in values.items():
        value = float(value)
        # The scheduler rounds the stored plan (to 6 decimals in the sensor's unit), while the curves keep full precision,
        # so the served value may sit a rounding step off the curve's setpoint at zero deviation; 1e-6 MW covers that step for power units down to kW.
        tolerance = abs(convert([1e-6], slot)[0])
        slot_start = pd.Timestamp(slot).tz_convert(rules.index.tz)
        window = rules[
            (rules.index < slot + resolution)
            & (rules.index + rule_resolution > slot_start)
        ]
        if window.empty:
            raise ValueError(
                f"The reaction rules of {device} do not cover the slot starting at {slot}."
            )
        first = window.iloc[0]
        agree = (
            bool(np.allclose(window["reference"], first["reference"]))
            and all(curve == first["curve"] for curve in window["curve"])
            and all(groups == first["groups"] for groups in window["groups"])
        )
        if agree and first["curve"] is not None:
            deviations = convert([point[0] for point in first["curve"]], slot)
            setpoints = convert([point[1] for point in first["curve"]], slot)
            curve = [list(point) for point in zip(deviations, setpoints)]
            if sign < 0:
                curve = curve[::-1]
            # Reversing the curve also reverses a jump at exactly zero deviation, so at zero the curve gives the plan, whichever of the jump's points comes first.
            if abs(evaluate_curve(curve, 0.0, plan=value) - value) <= tolerance:
                # Snap setpoints within the rounding tolerance onto the served value, so the curve gives the plan exactly.
                curve = [
                    [
                        deviation,
                        value if abs(setpoint - value) <= tolerance else setpoint,
                    ]
                    for deviation, setpoint in curve
                ]
                response_objects.append(
                    served(
                        convert([first["reference"]], slot)[0],
                        curve,
                        served_groups(first["groups"], slot),
                    )
                )
                continue
        if agree:
            reference = convert([first["reference"]], slot)[0]
        else:
            reference = convert([float(window["reference"].mean())], slot)[0]
        response_objects.append(served(reference, [[0.0, value]]))
    return response_objects


def sensor_search_term_filter(term: str):
    filters = [
        Sensor.name.ilike(f"%{term}%"),
        Account.name.ilike(f"%{term}%"),
        GenericAsset.name.ilike(f"%{term}%"),
    ]
    if term.isdecimal():
        filters.append(id_prefix_filter(Sensor.id, term))
    return or_(*filters)


REGRESSOR_CONFIG_FIELDS = {
    "future-regressors": {
        "schema_field_name": "future_regressors",
        "label": "{'json': {'config': 'future-regressors'}}",
    },
    "past-regressors": {
        "schema_field_name": "past_regressors",
        "label": "{'json': {'config': 'past-regressors'}}",
    },
    "regressors": {
        "schema_field_name": "regressors",
        "label": "{'json': {'config': 'regressors'}}",
    },
}


def _regressor_sensor(regressor: Sensor | SensorReference) -> Sensor:
    """Return the sensor wrapped by a forecasting regressor reference."""
    return regressor.sensor if isinstance(regressor, SensorReference) else regressor


def _requested_sensor_id(regressor) -> int | None:
    """Return the sensor id a regressor in the request JSON refers to, as an int.

    The config schema accepts ids as ints or digit strings, alone or as ``{"sensor": <id>}``,
    so all of these must be matched to the deserialized sensors.
    """
    if isinstance(regressor, dict):
        regressor = regressor.get("sensor")
    if isinstance(regressor, bool):
        return None
    if isinstance(regressor, int):
        return regressor
    if isinstance(regressor, str) and regressor.strip().isdigit():
        return int(regressor.strip())
    return None


def regressors_loader(config: dict | None) -> dict[str, list[Sensor]]:
    """Extract regressor sensors from the forecasting config for permission checking.

    The request JSON is only used to report each sensor under the field it was named in.
    Every sensor in the deserialized config is returned, also one that cannot be matched to the request.

    :param config:  Deserialized forecasting config (output of TrainPredictPipelineConfigSchema),
                    which already contains resolved Sensor objects for regressor fields.
    :returns:       Mapping of request field name to referenced Sensor objects, or an empty
                    dict if no config or no regressors are specified.
    """
    if not config:
        return {}

    sensors_by_id = {
        sensor.id: sensor
        for regressor_list in [
            config.get("future_regressors", []),
            config.get("past_regressors", []),
            config.get("regressors", []),
        ]
        for sensor in [_regressor_sensor(regressor) for regressor in regressor_list]
    }
    request_config = (request.get_json(silent=True) or {}).get("config", {})
    if not isinstance(request_config, dict):
        request_config = {}

    regressors_by_field = {}
    for request_field_name, field_info in REGRESSOR_CONFIG_FIELDS.items():
        if request_config:
            requested = request_config.get(request_field_name, [])
            if not isinstance(requested, list):
                requested = [requested]
            field_sensor_ids = [
                _requested_sensor_id(regressor) for regressor in requested
            ]
            field_sensors = [
                sensors_by_id[sensor_id]
                for sensor_id in field_sensor_ids
                if sensor_id in sensors_by_id
            ]
        else:
            field_sensors = [
                _regressor_sensor(regressor)
                for regressor in config.get(field_info["schema_field_name"], [])
            ]
        if field_sensors:
            regressors_by_field[field_info["label"]] = field_sensors

    # Any deserialized regressor that was not matched to the request above is checked, too.
    matched_ids = {
        sensor.id for sensors in regressors_by_field.values() for sensor in sensors
    }
    unmatched = [
        sensor
        for sensor_id, sensor in sensors_by_id.items()
        if sensor_id not in matched_ids
    ]
    if unmatched:
        label = REGRESSOR_CONFIG_FIELDS["regressors"]["label"]
        regressors_by_field[label] = regressors_by_field.get(label, []) + unmatched
    return regressors_by_field


# Create ForecasterParametersSchema OpenAPI compatible schema
EXCLUDED_FORECASTING_FIELDS = [
    # todo: hide these in the config schema instead
    # "train_period",
    # "max_training_period",
    "sensor_to_save",
]
forecasting_trigger_schema_openAPI = make_openapi_compatible(ForecastingTriggerSchema)(
    # partial=True,
    exclude=EXCLUDED_FORECASTING_FIELDS
    + ["sensor"],
)


class DeleteSensorAnnotationsSchema(Schema):
    """Schema for the request body of the DELETE /sensors/<id>/annotations endpoint."""

    source = SourceIdField(
        required=False,
        metadata=dict(
            description="ID of the data source whose annotations to delete. If not provided, annotations from all sources are deleted.",
        ),
    )
    start = AwareDateTimeField(
        required=False,
        metadata=dict(
            description="Only delete annotations starting at or after this datetime (ISO 8601).",
        ),
    )
    end = AwareDateTimeField(
        required=False,
        metadata=dict(
            description="Only delete annotations ending at or before this datetime (ISO 8601).",
        ),
    )

    @validates_schema
    def validate_time_window(self, data, **kwargs):
        """Validate that ``end`` is not before ``start``."""
        start = data.get("start")
        end = data.get("end")
        if start is not None and end is not None and end < start:
            raise ValidationError({"end": ["'end' must not be before 'start'."]})


class DeleteSensorDataSchema(SupportsLegacyFieldAliases, Schema):
    """Schema for the request body of the DELETE /sensors/<id>/data endpoint.

    Validates that ``end`` is not before ``start``, and for non-instantaneous sensors,
    that ``end`` is at least one sensor resolution later than ``start``.
    The sensor must be provided via schema context (``context["sensor"]``).
    ``until`` is still accepted in place of ``end``, as it was the name until v1.1.0.
    """

    legacy_field_aliases = {"until": "end"}

    source = SourceIdField(
        required=False,
        metadata=dict(
            description="ID of the data source to delete data for. If not provided, data from all sources is deleted.",
        ),
    )
    start = AwareDateTimeField(
        required=False,
        metadata=dict(
            description="Only delete data with event start at or after this datetime (ISO 8601).",
        ),
    )
    end = AwareDateTimeField(
        required=False,
        metadata=dict(
            description="Only delete data with event end at or before this datetime (ISO 8601). Formerly called `until`, which is still accepted.",
        ),
    )

    @validates_schema
    def validate_time_window(self, data, **kwargs):
        """Validate start/end consistency against each other and the sensor resolution."""
        start = data.get("start")
        end = data.get("end")
        if start is None or end is None:
            return
        if end < start:
            raise ValidationError({"end": ["'end' must not be before 'start'."]})
        sensor = self.context.get("sensor")
        if sensor is not None:
            resolution = sensor.event_resolution
            if resolution > timedelta(0) and end < add_resolution(
                start, resolution, sensor.timezone
            ):
                raise ValidationError(
                    {
                        "end": [
                            f"For a sensor with resolution {resolution}, 'end' must be"
                            f" at least one resolution step ({resolution}) after 'start'."
                        ]
                    }
                )


class SensorKwargsSchema(SupportsLegacyFieldAliases, Schema):
    legacy_field_aliases = {
        "account_id": "account",
        "asset_id": "asset",
        "per_page": "per-page",
    }

    account = AccountIdField(data_key="account", required=False)
    asset = AssetIdField(data_key="asset", required=False)
    include_consultancy_clients = fields.Boolean(required=False, load_default=False)
    include_public_assets = fields.Boolean(required=False, load_default=False)
    page = fields.Int(required=False, validate=validate.Range(min=1))
    per_page = fields.Int(
        data_key="per-page",
        required=False,
        validate=validate.Range(min=1),
        load_default=10,
    )
    filter = SearchFilterField(
        required=False,
        metadata=dict(
            description="Return only sensors where a search term is present in the sensor name, account name, asset name, or is a prefix of the sensor ID.",
        ),
    )
    unit = UnitField(required=False)
    compatible_unit = UnitField(
        data_key="compatible-unit",
        required=False,
        metadata=dict(
            description="Return only sensors whose unit converts to this unit: for instance, kW also returns sensors in MW or in kWh. A sensor without a unit counts as dimensionless.",
        ),
    )
    unit_dimension = fields.Str(
        data_key="unit-dimension",
        required=False,
        metadata=dict(
            description="Return only sensors whose unit has this dimension, such as power, energy, energy price, currency or percentage.",
        ),
    )


class TriggerScheduleKwargsSchema(SupportsLegacyFieldAliases, Schema):
    legacy_field_aliases = {
        "force_new_job_creation": "force-new-job-creation",
    }

    start_of_schedule = AwareDateTimeField(
        data_key="start",
        format="iso",
        required=True,
        metadata=dict(
            description="Start time of the schedule, in ISO 8601 datetime format.",
            example="2026-01-15T10:00+01:00",
        ),
    )
    duration = PlanningDurationField(
        load_default=PlanningDurationField.load_default,
        metadata=dict(
            description="The duration for which to create the schedule, also known as the planning horizon, in ISO 8601 duration format.",
            example="PT24H",
        ),
    )
    resolution = ResolutionField(
        metadata=dict(
            description="The resolution of the requested schedule in ISO 8601 duration format. "
            "This governs how often setpoints are allowed to change. "
            "Note that the resulting schedule is still saved in the sensor resolution.",
            example="PT2H",
        )
    )
    belief_time = AwareDateTimeField(
        format="iso",
        data_key="prior",
        metadata=dict(
            description="The scheduler is only allowed to take into account sensor data that has been recorded prior to this [belief time](https://flexmeasures.readthedocs.io/latest/concepts/time-series-and-beliefs.html#beliefs-and-their-recording-time). "
            "By default, the most recent sensor data is used. This field is especially useful for running simulations.",
            example="2026-01-15T10:00+01:00",
        ),
    )
    flex_model = fields.Dict(
        data_key="flex-model",
        load_default={},
        metadata=dict(
            description="The flex-model is validated according to the scheduler's `FlexModelSchema`.",
        ),
    )
    flex_context = fields.Dict(
        required=False,
        data_key="flex-context",
        load_default={},
        metadata=dict(
            description="The flex-context is validated according to the scheduler's `FlexContextSchema`.",
        ),
    )
    force_new_job_creation = fields.Boolean(
        data_key="force-new-job-creation",
        required=False,
        metadata=dict(
            description="If True, this bypasses the cache that the server keeps for results of scheduling jobs. This cache helps prevents redundant computation when schedules with the exact same request parameters are triggered.",
        ),
    )


def regular_series(
    values: pd.Series, resolution: timedelta | NominalDuration
) -> list[dict]:
    """Split values indexed by event start into regular series, in the shape of posted sensor data.

    A new series starts wherever two events are not one resolution apart in absolute time,
    such as around a clock change that values on their local time cannot follow in fixed steps.
    Slots without a value are given as null.
    """
    if values.empty:
        return []
    if resolution == timedelta(0):
        breaks = [0, len(values)]
    elif isinstance(resolution, NominalDuration) and resolution.months:
        # Months do not follow each other up in fixed steps, so go by the calendar
        starts = values.index
        breaks = [0] + [
            i for i in range(1, len(starts)) if starts[i - 1] + resolution != starts[i]
        ]
        breaks.append(len(values))
    else:
        steps = values.index.to_series().diff().iloc[1:]
        step_of_series = typical_length(resolution)
        breaks = [0] + [i + 1 for i, step in enumerate(steps) if step != step_of_series]
        breaks.append(len(values))
    chunks = []
    for first, last in zip(breaks[:-1], breaks[1:]):
        chunk = values.iloc[first:last]
        chunks.append(
            dict(
                start=isodate.datetime_isoformat(chunk.index[0]),
                duration=duration_isoformat(len(chunk) * resolution),
                values=chunk.astype(object).where(chunk.notna(), None).tolist(),
            )
        )
    return chunks


def _only_sensors_in_fitting_units(
    sensor_query, compatible_unit: str | None, unit_dimension: str | None
):
    """Narrow a sensor query to the sensors whose unit converts to the compatible unit, and has the unit dimension, for whichever is given.

    Units are free text, which the database cannot convert between, so the units in use are checked here, each once.
    """
    if compatible_unit is None and unit_dimension is None:
        return sensor_query
    units_in_use = db.session.scalars(
        sensor_query.with_only_columns(Sensor.unit).distinct().order_by(None)
    ).all()
    fitting_units = [
        unit
        for unit in units_in_use
        if unit_fits(unit, compatible_unit=compatible_unit, dimension=unit_dimension)
    ]
    return sensor_query.filter(Sensor.unit.in_(fitting_units))


def update_sensor(sensor: Sensor, sensor_data: dict):
    """Set the sensor's new field values, auditing each change (changes to its attributes per namespace).

    Does not commit the session.

    :raises FMValidationError: if the timezone would change while the sensor holds data per calendar day, month or year,
                               or if the cell method or resolution would change into ``cell-method: point`` with a resolution other than zero.
    """
    timezone = sensor_data.get("timezone", sensor.timezone)
    if timezone != sensor.timezone and timezone_is_fixed(sensor):
        raise FMValidationError(
            {
                "json": {
                    "timezone": [
                        f"The timezone of this sensor cannot be changed from {sensor.timezone} to {timezone}, as it already has data per day, month or year in {sensor.timezone}. "
                        "To record data in another timezone, create a new sensor."
                    ]
                }
            }
        )

    event_resolution = sensor_data.get("event_resolution", sensor.event_resolution)
    attributes = sensor_data.get("attributes", sensor.attributes)
    if event_resolution != sensor.event_resolution or (attributes or {}).get(
        "cell-method"
    ) != sensor.attributes.get("cell-method"):
        try:
            validate_cell_method_fits_resolution(attributes, event_resolution)
        except ValidationError as e:
            field = "attributes" if "attributes" in sensor_data else "event_resolution"
            raise FMValidationError({"json": {field: e.messages}})

    audit_log_data = list()
    attribute_changes = list()
    for k, v in sensor_data.items():
        if getattr(sensor, k) == v:
            continue
        if k == "attributes":
            # One entry per namespace (top-level key) added, changed or removed
            attribute_changes = attribute_namespace_changes(sensor.attributes, v)
            continue
        audit_log_data.append(
            f"Field name: {k}, Old value: {getattr(sensor, k)}, New value: {v}"
        )
    prefix = f"Updated sensor '{sensor.name}': {sensor.id}."
    if audit_log_data or not attribute_changes:
        AssetAuditLog.add_record(
            sensor.generic_asset,
            f"{prefix} Updated fields: {'; '.join(audit_log_data)}",
        )
    for change in attribute_changes:
        AssetAuditLog.add_record(sensor.generic_asset, f"{prefix} {change}")

    for k, v in sensor_data.items():
        setattr(sensor, k, v)
    db.session.add(sensor)


class SensorAPI(FlaskView):
    route_base = "/sensors"
    trailing_slash = False
    decorators = [auth_required()]

    @route("", methods=["GET"])
    @use_kwargs(SensorKwargsSchema, location="query")
    @as_json
    def index(
        self,
        account: Account | None = None,
        asset: GenericAsset | None = None,
        include_consultancy_clients: bool = False,
        include_public_assets: bool = False,
        page: int | None = None,
        per_page: int | None = None,
        filter: list[str] | None = None,
        unit: str | None = None,
        compatible_unit: str | None = None,
        unit_dimension: str | None = None,
    ):
        """
        .. :quickref: Sensors; Get list of sensors
        ---
        get:
          summary: Get list of sensors
          description: |
            This endpoint returns all accessible sensors.
            By default, "accessible sensors" means all sensors in the same account as the current user (if they have read permission to the account).

            You can also specify an `account` (an ID parameter), if the user has read access to that account. In this case, all assets under the
            specified account will be retrieved, and the sensors associated with these assets will be returned.

            Alternatively, you can filter by asset hierarchy by providing the `asset` parameter (ID). When this is set, all sensors on the specified
            asset and its sub-assets are retrieved, provided the user has read access to the asset.

            > **Note:** You can't set both account and asset at the same time, you can only have one set. The only exception is if the asset being specified is
            > part of the account that was set, then we allow to see sensors under that asset but then ignore the account (account = None).

            Finally, you can use the `include_consultancy_clients` parameter to include sensors from accounts for which the current user account is a consultant.
            This is only possible if the user has the role of a consultant.

            Only admins can use this endpoint to fetch sensors from a different account (by using the `account` query parameter, legacy alias: `account_id`).

            The `filter` parameter allows you to search for sensors by name, account name, asset name, or sensor ID prefix.
            The `unit` parameter allows you to filter by unit.
            The `compatible-unit` parameter returns only sensors whose unit converts to the given unit (for instance, `kW` also returns sensors in `MW` or `kWh`),
            and the `unit-dimension` parameter only those whose unit has the given dimension, such as `energy price`.

            For the pagination of the sensor list, you can use the `page` and `per-page` query parameters (legacy alias: `per_page`). If `page` is omitted,
            all accessible sensors are returned, without pagination. If `page` is provided, the response is paginated, using `per-page` (default 10) to
            specify the number of records per page.

          security:
            - ApiKeyAuth: []
          parameters:
            - in: query
              schema: SensorKwargsSchema
          responses:
            200:
              description: PROCESSED - List of sensors (paginated or direct list)
              content:
                application/json:
                  schema:
                    oneOf:
                      - type: array
                        description: Direct list when no pagination requested
                        items: Sensor
                      - type: object
                        description: Paginated response
                        properties:
                          data:
                            type: array
                            items: Sensor
                          num-records:
                            type: integer
                            description: Total number of records in query result
                          filtered-records:
                            type: integer
                            description: Total number of records after filtering and pagination
                        required:
                          - data
                          - num-records
                          - filtered-records
                  examples:
                    direct_list:
                      summary: Direct sensor list
                      description: Example of direct response with one sensor
                      value:
                        data:
                          - entity_address: "ea1.2021-01.io.flexmeasures.company:fm1.42"
                            event_resolution: "PT15M"
                            generic_asset_id: 1
                            name: "Gas demand"
                            timezone: "Europe/Amsterdam"
                            unit: "m³/h"
                            id: 2
                    paginated_response:
                      summary: Paginated sensor list
                      description: Example of paginated response with one sensor
                      value:
                        data:
                          - entity_address: "ea1.2021-01.io.flexmeasures.company:fm1.42"
                            event_resolution: "PT15M"
                            generic_asset_id: 1
                            name: "Gas demand"
                            timezone: "Europe/Amsterdam"
                            unit: "m³/h"
                            id: 2
                        num-records: 1
                        filtered-records: 1
            400:
              description: INVALID_REQUEST
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Sensors
        """
        if account is None and asset is None:
            if current_user.is_anonymous:
                raise Unauthorized
            account = current_user.account

        if account is not None and asset is not None:
            if asset.account_id != account.id:
                return {
                    "message": "Please provide either an account or an asset ID, not both"
                }, 422
            else:
                account = None

        if asset is not None:
            check_access(asset, "read")

            asset_tree = (
                db.session.query(GenericAsset.id, GenericAsset.parent_asset_id)
                .filter(GenericAsset.id == asset.id)
                .cte(name="asset_tree", recursive=True)
            )

            recursive_part = db.session.query(
                GenericAsset.id, GenericAsset.parent_asset_id
            ).join(asset_tree, GenericAsset.parent_asset_id == asset_tree.c.id)

            asset_tree = asset_tree.union(recursive_part)

            child_assets = db.session.query(asset_tree).all()

            filter_statement = GenericAsset.id.in_(
                [asset.id] + [a.id for a in child_assets]
            )
        elif account is not None:
            check_access(account, "read")

            account_ids: list = [account.id]

            if include_consultancy_clients:
                if current_user.has_role("consultant"):
                    account_ids.extend(
                        client.id for client in account.get_all_client_accounts()
                    )

            filter_statement = GenericAsset.account_id.in_(account_ids)
        else:
            filter_statement = None

        if include_public_assets:
            filter_statement = or_(
                filter_statement,
                GenericAsset.account_id.is_(None),
            )

        sensor_query = (
            select(Sensor)
            .join(GenericAsset, Sensor.generic_asset_id == GenericAsset.id)
            .outerjoin(Account, GenericAsset.owner)
            .filter(filter_statement)
            .order_by(Sensor.id)
        )

        if filter is not None:
            sensor_query = sensor_query.filter(
                or_(*(sensor_search_term_filter(term) for term in filter))
            )

        if unit:
            sensor_query = sensor_query.filter(Sensor.unit == unit)

        sensor_query = _only_sensors_in_fitting_units(
            sensor_query, compatible_unit, unit_dimension
        )

        sensors = (
            db.session.scalars(sensor_query).all()
            if page is None
            else db.paginate(sensor_query, per_page=per_page, page=page).items
        )

        sensors = [sensor for sensor in sensors if check_access(sensor, "read") is None]

        sensors_response = sensors_schema.dump(sensors)

        # Return appropriate response for paginated or non-paginated data
        if page is None:
            return sensors_response, 200
        else:
            num_records = len(db.session.execute(sensor_query).scalars().all())
            select_pagination = db.paginate(sensor_query, per_page=per_page, page=page)
            response = {
                "data": sensors_response,
                "num-records": num_records,
                "filtered-records": select_pagination.total,
            }
            return response, 200

    @route("<id>/data/upload", methods=["POST"])
    @use_args(
        SensorDataFileRequestSchema(),
        location="combined_sensor_data_upload",
        as_kwargs=True,
    )
    @permission_required_for_context(
        "post-data",
        ctx_arg_name="sensor",
    )
    def upload_data(
        self,
        sensor: Sensor,
        uploaded_files: list,
        filenames: list[str],
        unit: str | None = None,
        belief_time_measured_instantly: bool | None = None,
        prior: datetime | None = None,
        **kwargs,
    ):
        """
        .. :quickref: Data; Upload sensor data by file
        ---
        post:
          summary: Upload sensor data by file
          description: |
            The file should have columns for a timestamp (event_start) and a value (event_value).
            The timestamp should be in ISO 8601 format.
            The value should be a numeric value.

            By default, FlexMeasures records the data at the time of upload.
            Set belief-time-measured-instantly to record each value when its event ended,
            or set prior to record all values at that belief time (e.g. their original recording time, when moving historical data from another system).

            The unit has to be convertible to the sensor's unit.
            The resolution of the data has to match the sensor's required resolution, but
            FlexMeasures will attempt to resample compatible resolutions.
            The list of values may include null values.
            The request body is limited by FLEXMEASURES_MAX_SENSOR_DATA_INGESTION_BYTES
            (3 MiB by default).

          security:
            - ApiKeyAuth: []
          parameters:
            - name: id
              in: path
              required: true
              schema: SensorId
          requestBody:
            content:
              multipart/form-data:
                schema: SensorDataFileDescriptionSchema
                encoding:
                  uploaded-files:
                    contentType: application/octet-stream
          responses:
            202:
              description: ACCEPTED
            200:
              description: PROCESSED
              content:
                application/json:
                  schema:
                    type: object
                  examples:
                    new_data:
                      summary: New data
                      description: |
                        If the data sent is new and is not already processed by FlexMeasures, the response will be as above.
                      value:
                        message: "Request has been processed."
                        status: "PROCESSED"
                    processed_previously_received:
                      summary: Previously received data
                      description: |
                        If some of the data sent was already received and successfully processed by FlexMeasures, the response will be as above.
                        Note that in this case, the data is still processed, but the already received data points are ignored.
                      value:
                        message: "Some of the data has already been received and successfully processed."
                        results: "PROCESSED"
                        status: "ALREADY_RECEIVED_AND_SUCCESSFULLY_PROCESSED"
                    returned_graph_data:
                      summary: Returned graph data
                      description: |
                        Example of how the processed data may be returned.
                      value:
                        data:
                          - ts: 1759669200000
                            sid: 3
                            val: 12.4
                            sf: 1.0
                            src: 1
                            bh: -427962881
                        sensors:
                          "3":
                            name: "TempSensor_A1X"
                            unit: "°C"
                            description: "TempSensor_A1X (toy-account)"
                            asset_id: 1
                            asset_description: "toy-account"
                        sources:
                          "1":
                            name: "toy-user"
                            model: ""
                            type: "other"
                            description: "toy-user"
            400:
              description: INVALID_REQUEST
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            413:
              description: PAYLOAD_TOO_LARGE
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Sensors
        """
        AssetAuditLog.add_record(
            sensor.generic_asset,
            f"Data from {join_words_into_a_list(filenames)} uploaded to sensor '{sensor.name}': {sensor.id}",
        )
        files_for_job = []
        for file in uploaded_files:
            files_for_job.append(
                dict(
                    filename=file.filename,
                    content_type=file.content_type,
                    content=file.read(),
                )
            )
        upload_data = {
            "belief-time-measured-instantly": (
                "on" if belief_time_measured_instantly else "off"
            ),
        }
        if not belief_time_measured_instantly:
            # Fix the belief time now, so data processed by a queued job is not believed later than its upload
            upload_data["prior"] = (prior or server_now()).isoformat()
        if unit is not None:
            upload_data["unit"] = unit
        response, code = process_sensor_data_ingestion(
            sensor_id=sensor.id,
            user_id=current_user.id,
            uploaded_files=files_for_job,
            upload_data=upload_data,
            force_synchronous=use_legacy_job_responses(sensor.generic_asset),
        )
        return response, code

    @route("/<id>/data", methods=["POST"])
    @use_args(
        PostSensorDataRequestSchema(),
        location="combined_sensor_data_description",
        as_kwargs=True,
    )
    @permission_required_for_context(
        "post-data",
        ctx_arg_name="sensor",
    )
    def post_data(
        self,
        id: int,
        sensor: Sensor,
        sensor_data: dict,
        dry_run: bool = False,
        expanded: dict | None = None,
    ):
        """
        .. :quickref: Data; Post sensor data
        ---
        post:
          summary: Post sensor data
          description: |
            Send data values via JSON, where the duration and number of values determine the resolution.

            The example request posts four values for a duration of one hour, where the first
            event start is at the given start time, and subsequent events start in 15 minute intervals throughout the one hour duration.

            The sensor is the one with ID=1.
            The unit has to be convertible to the sensor's unit.
            The resolution of the data has to match the sensor's required resolution, but
            FlexMeasures will attempt to resample compatible resolutions.
            The list of values may include null values.
            The request body is limited by FLEXMEASURES_MAX_SENSOR_DATA_INGESTION_BYTES
            (3 MiB by default).

            **Repeating values.**
            With `repeat` and `until`, the values are a pattern (such as one day of SoC limits) that is saved, and then repeated daily, on the same weekday only, on workdays or on weekends, until the given date.
            The pattern itself is saved too, unless the repeat days leave out the day it starts on (such as a Saturday pattern repeated on workdays).
            The pattern may be at most one day long when repeated daily, on workdays or on weekends, or one week long when repeated on the same weekday,
            it may not be finer than the sensor's resolution, and the sensor may not record instantaneous values.
            Each repeat lands on the same local time in the sensor's timezone, also across daylight saving time transitions (¹).
            The response then includes a `report`, which counts the values saved, lists the clock changes that left out, repeated or moved a value, and counts the clock changes checked.
            Repeating is limited to one year after the pattern starts, and to FLEXMEASURES_MAX_REPEATED_SENSOR_VALUES values (100,000 by default).

            **Dry run.**
            With `dry-run`, nothing is saved, and the response holds the values that would be saved (`data`), in the sensor's unit and at its resolution, plus the `report` when repeating.
            A dry run is always answered directly, rather than as a job.
            `data` lists the values in the shape of posted sensor data, as regular series in time order (¹), with null values filling the gaps between repeats.

            (¹) On a clock change, repeats stay on the local wall-clock time.
            On fall-back, the repeated hour gets an extra event (reported under `duplicated`).
            On spring-forward, a value whose slot the clock skips entirely is left out (`omitted`),
            and a slot the clock skips in part starts when the clock resumes and keeps its full duration, so it may overlap the next slot (`shifted`).
            In a dry run, `data` is therefore always a list of regular series: usually one, more when an event falls off the sensor's resolution grid (such as around half-hour clock changes).

          security:
            - ApiAuthKey: []
          parameters:
            - name: id
              in: path
              required: true
              schema: SensorId
          requestBody:
            content:
              application/json:
                schema: PostSensorDataSchema
                examples:
                  post_sensor:
                    summary: Post sensor data to FlexMeasures
                    value:
                      "values": [-11.28, -11.28, -11.28, -11.28]
                      "start": "2021-06-07T00:00:00+02:00"
                      "duration": "PT1H"
                      "unit": "m³/h"
                  repeat_dry_run:
                    summary: Check what repeating two hourly SoC minima daily would save
                    value:
                      "values": [80, 90]
                      "start": "2026-11-02T06:00:00+01:00"
                      "duration": "PT2H"
                      "unit": "kWh"
                      "repeat": "daily"
                      "until": "2026-11-03"
                      "dry-run": true
          responses:
            202:
              description: ACCEPTED
            200:
              description: PROCESSED
              content:
                application/json:
                  examples:
                    repeat_dry_run:
                      summary: What repeating two hourly SoC minima daily would save
                      value:
                        data:
                          - start: "2026-11-02T06:00:00+01:00"
                            duration: "PT26H"
                            values: [80, 90, null, null, null, null, null, null, null, null, null, null, null, null, null, null, null, null, null, null, null, null, null, null, 80, 90]
                            unit: "kWh"
                        report:
                          n-values: 4
                          period: "daily"
                          n-occurrences: 1
                          pattern-included: true
                          n-omitted: 0
                          n-duplicated: 0
                          n-shifted: 0
                          n-transitions-checked: 0
                          transitions: []
                        status: PROCESSED
                        message: Request has been processed.
            400:
              description: INVALID_REQUEST
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            413:
              description: PAYLOAD_TOO_LARGE
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Sensors
        """
        report = None
        if expanded is not None and expanded["report"] is not None:
            report = {
                "n-values": int(expanded["values"].notna().sum()),
                **expanded["report"].to_dict(),
            }
        if dry_run:
            response, code = request_processed()
            response["data"] = [
                dict(chunk, unit=expanded["unit"])
                for chunk in regular_series(
                    expanded["values"], resolution=sensor.event_resolution
                )
            ]
            if report is not None:
                response["report"] = report
            return response, code
        response, code = process_sensor_data_ingestion(
            sensor_id=sensor.id,
            user_id=current_user.id,
            sensor_data=sensor_data,
            force_synchronous=use_legacy_job_responses(sensor.generic_asset),
        )
        if report is not None:
            response = dict(response, report=report)
        return response, code

    @route("/<id>/data", methods=["GET"])
    @use_args(
        GetSensorDataSchema(),
        location="combined_sensor_data_description",
        as_kwargs=True,
    )
    @permission_required_for_context("read", ctx_arg_name="sensor")
    def get_data(self, id: int, **sensor_data_description: dict):
        """
        .. :quickref: Data; Get sensor data
        ---
        get:
          summary: Get sensor data
          description: |
            The unit has to be convertible from the sensor's unit - e.g. you ask for kW, and the sensor's unit is MW.

            Optional parameters:

            - "resolution" (read [the docs about frequency and resolutions](https://flexmeasures.readthedocs.io/latest/concepts/time-series-and-beliefs.html#frequency-and-resolution))
            - "horizon" (read [the docs about belief timing](https://flexmeasures.readthedocs.io/latest/concepts/time-series-and-beliefs.html#beliefs-and-their-recording-time))
            - "prior" (the belief timing docs also apply here)
            - "source" (filter by data source ID, read [the docs about sources](https://flexmeasures.readthedocs.io/latest/api/notation.html#sources))
            - "source-account" (filter by the account ID linked to data sources)
            - "source-type" (filter by data source type)

            An example query to fetch data for sensor with ID=1, for one hour starting June 7th 2021 at midnight, in 15 minute intervals, in m³/h:

              ?start=2021-06-07T00:00:00+02:00&duration=PT1H&resolution=PT15M&unit=m³/h

            (you will probably need to escape the + in the timezone offset, depending on your HTTP client, and other characters like here in the unit, as well).

             > **Note:** This endpoint also accepts the query parameters as part of the JSON body. That is not conform to REST architecture, but it is easier for some developers.
          security:
            - ApiKeyAuth: []
          parameters:
            - name: id
              in: path
              required: true
              schema: SensorId
            - in: query
              schema: GetSensorDataQuerySchema

          responses:
            200:
              description: PROCESSED
            400:
              description: INVALID_REQUEST
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Sensors
        """
        response = GetSensorDataSchema.load_data_and_make_response(
            sensor_data_description
        )
        d, s = request_processed()
        return dict(**response, **d), s

    @route("/<id>/schedules/trigger", methods=["POST"])
    @limit_triggers()
    @use_kwargs(
        {"sensor": SensorIdField(data_key="id")},
        location="path",
    )
    @use_kwargs(TriggerScheduleKwargsSchema, location="json")
    @permission_required_for_context("trigger-schedules", ctx_arg_name="sensor")
    @permission_required_for_context(
        "read",
        ctx_arg_name="flex_model",
        ctx_loader=flex_model_loader,
        pass_ctx_to_loader=True,
    )
    @permission_required_for_context(
        "read",
        ctx_arg_name="flex_context",
        ctx_loader=flex_context_loader,
        pass_ctx_to_loader=True,
    )
    # The scheduler records results on output sensors, which takes more than read access.
    @permission_required_for_context(
        "create-children",
        ctx_arg_name="flex_model",
        ctx_loader=flex_model_output_loader,
        pass_ctx_to_loader=True,
    )
    @permission_required_for_context(
        "create-children",
        ctx_arg_name="flex_context",
        ctx_loader=flex_context_output_loader,
        pass_ctx_to_loader=True,
    )
    def trigger_schedule(
        self,
        sensor: Sensor,
        start_of_schedule: datetime,
        duration: timedelta,
        resolution: timedelta | None = None,
        belief_time: datetime | None = None,
        flex_model: dict | None = None,
        flex_context: dict | None = None,
        force_new_job_creation: bool | None = False,
        **kwargs,
    ):
        """
        .. :quickref: Schedules; Trigger scheduling job for one device (deprecated)
        ---
        post:
          summary: Trigger scheduling job for one device. Deprecated.

          description: |
            Trigger FlexMeasures to create a schedule for this sensor. Deprecated - please use the [Assets scheduling endpoint](#/Assets/post_api_v3_0_assets__id__schedules_trigger) instead.

            The assumption is that this sensor is the power sensor on a flexible asset.

            In this request, you can describe:

            - the schedule's main features (when does it start, what unit should it report, prior to what time can we assume knowledge)
            - the flexibility model for the sensor (state and constraint variables, e.g. current state of charge of a battery, or connection capacity)
            - the flexibility context which the sensor operates in (other sensors under the same EMS which are relevant, e.g. prices)

            For details on flexibility model and context, see the [documentation on describing flexibility](https://flexmeasures.readthedocs.io/latest/features/scheduling.html#describing-flexibility).
            The schemas we use in this endpoint documentation do not describe the full flexibility model and context (as the docs do), as these are very flexible (e.g. fixed values or sensors).
            The examples below illustrate how to describe a flexibility model and context.

            > **Note:** To schedule an EMS with multiple flexible sensors at once,
            > use the [Assets scheduling endpoint](#/Assets/post_api_v3_0_assets__id__schedules_trigger) instead.

            About the duration of the schedule and targets within the schedule:

            - The length of the schedule can be set explicitly through the 'duration' field.
            - Otherwise, it is set by the config setting `FLEXMEASURES_PLANNING_HORIZON`, which defaults to 48 hours.
            - If the flex-model contains targets that lie beyond the planning horizon, the length of the schedule is extended to accommodate them.
            - Finally, the schedule length is limited by the config setting `FLEXMEASURES_MAX_PLANNING_HORIZON`, which defaults to 2520 steps of the sensor's resolution. Targets that exceed the max planning horizon are not accepted.

            The 'resolution' field governs how often setpoints are allowed to change.
            Note that the resulting schedule is still saved in the sensor resolution.

            About the scheduling algorithm being used:

            - The appropriate algorithm is chosen by FlexMeasures (based on asset type).
            - It's also possible to use custom schedulers and custom flexibility models.
            - If you have ideas for algorithms that should be part of FlexMeasures, let us know: [https://flexmeasures.io/get-in-touch/](https://flexmeasures.io/get-in-touch/)
          security:
            - ApiKeyAuth: []
          parameters:
            - name: id
              in: path
              required: true
              schema: SensorId
          requestBody:
            required: true
            content:
              application/json:
                schema: TriggerScheduleKwargsSchema
                examples:
                  simple_schedule:
                    summary: Simple storage schedule
                    description: |
                      This message triggers a schedule for a storage asset, starting at 10.00am,
                      at which time the state of charge (soc) is 12.1 kWh.
                      The asset is further limited by a maximum soc of 25 kWh.
                      The optimization is done with reference to a fixed price for consumption.

                      This is close to the minimal set of information that needs to be provided to trigger a schedule.
                      It requires no external data series, like dynamic prices in a sensor - look to the complex example for that.
                      Obviously, the outcome of this scheduling problem will be as bland as the input.
                    value:
                      start: "2025-06-02T10:00:00+00:00"
                      flex-context:
                        consumption-price: ".2 EUR/kWh"
                      flex-model:
                        soc-at-start: "12.1 kWh"
                        soc-max: "25 kWh"
                  complex_schedule:
                    summary: Complex 24-hour schedule
                    description: |
                      In this complex example, let's really show off a lot of potential configurations.

                      This message triggers a 24-hour schedule for a storage asset, starting at 10.00am,
                      at which the state of charge (soc) is 12.1 kWh, with a target state of charge of 25 kWh at 4.00pm.

                      The charging efficiency is constant (120%) and the discharging efficiency is determined by the contents of sensor
                      with id 98. If just the ``roundtrip-efficiency`` is known, it can be described with its own field.
                      The global minimum and maximum soc are set to 10 and 25 kWh, respectively.

                      To guarantee a minimum SOC in the period prior, the sensor with ID 300 contains beliefs at 2.00pm and 3.00pm, for 15kWh and 20kWh, respectively.
                      Storage efficiency is set to 99.99%, denoting the state of charge left after each time step equal to the sensor's resolution.
                      Aggregate consumption (of all devices within this EMS) should be priced by sensor 9,
                      and aggregate production should be priced by sensor 10,
                      where the aggregate power flow in the EMS is described by the sum over sensors 13, 14, 15,
                      and the power sensor of the flexible device being optimized (referenced in the endpoint URL).


                      The battery consumption power capacity is limited by sensor 42 and the production capacity is constant (30 kW).

                      Finally, the (contractual and physical) situation of the site is part of the flex-context.
                      The site has a physical power capacity of 100 kVA, but the production capacity is limited to 80 kW,
                      while the consumption capacity is limited by a dynamic capacity contract whose values are recorded under sensor 32.
                      Breaching either capacity is penalized heavily in the optimization problem, with a price of 1000 EUR/kW.
                      Finally, peaks over 50 kW in either direction are penalized with a price of 260 EUR/MW.

                      These penalties can be used to steer the schedule into a certain behavior (e.g. avoiding breaches and peaks),
                      even if no direct financial impacts are expected at the given prices in the real world.

                      For example, site owners may be requested by their network operators to reduce stress on the grid,
                      be it explicitly or under a social contract.

                      Note that, if forecasts for sensors 13, 14 and 15 are not available, a schedule cannot be computed.
                    value:
                      start: "2015-06-02T10:00:00+00:00"
                      duration: "PT24H"
                      flex-model:
                        soc-at-start: "12.1 kWh"
                        state-of-charge:
                          sensor: 24
                        soc-targets:
                          - value: "25 kWh"
                            datetime: "2015-06-02T16:00:00+00:00"
                        soc-minima:
                          sensor: 300
                        soc-min: "10 kWh"
                        soc-max: "25 kWh"
                        charging-efficiency: "120%"
                        discharging-efficiency:
                          sensor: 98
                        storage-efficiency: 0.9999
                        power-capacity: "25kW"
                        consumption-capacity:
                          sensor: 42
                        production-capacity: "30 kW"
                      flex-context:
                        consumption-price:
                          sensor: 9
                        production-price:
                          sensor: 10
                        inflexible-consumption: [{sensor: 13}, {sensor: 14}]
                        inflexible-production: [{sensor: 15}]
                        site-power-capacity: "100 kVA"
                        site-production-capacity: "80 kW"
                        site-consumption-capacity:
                          sensor: 32
                        site-production-breach-price: "1000 EUR/kW"
                        site-consumption-breach-price: "1000 EUR/kW"
                        site-peak-consumption: "50 kW"
                        site-peak-production: "50 kW"
                        site-peak-consumption-price: "260 EUR/MW"
                        site-peak-production-price: "260 EUR/MW"
          responses:
            202:
              description: ACCEPTED (Scheduling job queued for processing)
              content:
                application/json:
                  schema:
                    type: object
                    properties:
                      job:
                        type: string
                        description: UUID of the queued scheduling job (canonical field; use this).
                      status:
                        type: string
                        enum: ["ACCEPTED"]
                      message:
                        type: string
                      job-url:
                        type: string
                        format: uri
                        description: URL to query the generic job status API.
                      results-url:
                        type: string
                        format: uri
                        description: URL to fetch the schedule results for this job once it is complete.
                      schedule:
                        type: string
                        description: Legacy alias of `job`, kept for backward compatibility. Prefer `job`.
                  examples:
                    schedule_created:
                      summary: Schedule response
                      description: |
                        This message indicates that the scheduling request has been accepted for processing (202 Accepted).
                        A scheduling job has been created with some Universally Unique Identifier (UUID),
                        which will be picked up by a worker.
                        The given UUID is returned in the canonical `job` field.
                        The given UUID may be used to obtain the resulting schedule: see /sensors/<id>/schedules/<uuid>.
                      value:
                        status: "ACCEPTED"
                        job: "364bfd06-c1fa-430b-8d25-8f5a547651fb"
                        schedule: "364bfd06-c1fa-430b-8d25-8f5a547651fb"
                        job-url: "/api/v3_0/jobs/364bfd06-c1fa-430b-8d25-8f5a547651fb"
                        results-url: "/api/v3_0/sensors/3/schedules/364bfd06-c1fa-430b-8d25-8f5a547651fb"
                        message: "Request has been accepted for processing."
            400:
              description: INVALID_DATA
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            405:
              description: INVALID_METHOD
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Sensors
        """

        # Check if resolution is a multiple of the sensor resolution
        if isinstance(resolution, NominalDuration):
            return unprocessable_entity(
                f"Schedule resolution must be a fixed duration, such as PT1H or PT24H (rather than {resolution}, as not every one of these takes equally long)."
            )
        if resolution is not None and (
            not fits_in(resolution, sensor.event_resolution)
            if isinstance(sensor.event_resolution, NominalDuration)
            else resolution % sensor.event_resolution != timedelta(0)
        ):
            return unprocessable_entity(
                f"Resolution of {duration_isoformat(resolution)} is incompatible with the sensor's required resolution of {duration_isoformat(sensor.event_resolution)}."
            )

        end_of_schedule = start_of_schedule + duration
        scheduler_kwargs = dict(
            asset_or_sensor=sensor,
            start=start_of_schedule,
            end=end_of_schedule,
            resolution=resolution or to_scheduling_resolution(sensor.event_resolution),
            belief_time=belief_time,  # server time if no prior time was sent
            flex_model=flex_model,
            flex_context=flex_context,
        )

        try:
            job = create_scheduling_job(
                **scheduler_kwargs,
                enqueue=True,
                force_new_job_creation=force_new_job_creation,
                trigger={"origin": "API"},
            )
        except ValidationError as err:
            return unprocessable_entity(err.messages)
        except ValueError as err:
            return unprocessable_entity(str(err))

        db.session.commit()

        # Keep legacy `schedule` key for backward compatibility; prefer `job`.
        return request_accepted_for_processing(
            job.id,
            legacy_key="schedule",
            job_results_url=url_for(
                "SensorAPI:get_schedule", id=sensor.id, uuid=job.id
            ),
            status_code=(
                200 if use_legacy_job_responses(sensor.generic_asset) else 202
            ),
        )

    # mark endpoint as deprecated
    trigger_schedule.after_request = lambda response: add_deprecation_header(response)

    @route("/<id>/schedules/<uuid>", methods=["GET"])
    @use_kwargs(GetScheduleSchema(), location="args_and_json")
    @permission_required_for_context("read", ctx_arg_name="sensor")
    def get_schedule(  # noqa: C901
        self,
        sensor: Sensor,
        job_id: str,
        duration: timedelta,
        unit: str | None = None,
        sign_convention: str = ScheduleSignConvention.CONSUMPTION_POSITIVE,
        **kwargs,
    ):
        """
        .. :quickref: Schedules; Get schedule for one device
        ---
        get:
          summary: Get schedule for one device
          description: |
            Get a schedule from FlexMeasures.

            Optional fields:

            - "duration" (6 hours by default; can be increased to plan further into the future)
            - "unit" (by default, the unit of the schedule is the sensor's unit; a compatible unit can be requested)
            - "sign-convention" (controls how power values are signed in the response; see below)

            **Sign convention**

            By default (``sign-convention: consumption-positive``), the endpoint always returns schedules where
            consumption is positive and production is negative, regardless of how the values are stored in the database.
            This is the most common convention and matches the perspective of a consumer.

            Set ``sign-convention: production-positive`` to flip the sign so that production is returned as
            positive and consumption as negative. This matches the perspective of a producer.

            Set ``sign-convention: wysiwyg`` (*what-you-see-is-what-you-get*) to return the values with the same sign
            as database values and what is seen in UI charts. The values will indicate exactly what is stored,
            which is itself determined by the sensor's ``consumption_is_positive`` attribute (if set)
            or by the scheduler's default storage convention (production positive in the database).

            **Constraint analysis**

            For detailed constraint analysis (unmet and resolved constraints), use the
            [GET /api/v3_0/jobs/<uuid>](#/Jobs/get_api_v3_0_jobs__uuid_) endpoint.
          security:
            - ApiKeyAuth: []
          parameters:
            - in: path
              name: id
              required: true
              description: ID of the sensor for which to retrieve the schedule.
              example: 5
              schema:
                type: integer
            - in: path
              name: uuid
              required: true
              description: UUID of the scheduling job, which was returned by the [Sensor scheduling endpoint](#/Sensors/post_api_v3_0_sensors__id__schedules_trigger) or the [Assets scheduling endpoint](#/Assets/post_api_v3_0_assets__id__schedules_trigger).
              example: 5d28df1b-9f16-4177-ae43-6e750d80fad3
              schema:
                type: string
            - in: query
              name: duration
              required: false
              description: |
                Duration of the schedule to retrieve.
                If omitted, the default is 6 hours.
                The maximum allowed value is limited by the `FLEXMEASURES_PLANNING_HORIZON` configuration option
                (default: 48 hours).
                While a full-horizon schedule is available, it is usually not useful to fetch it entirely.
                A better approach is to request only the near-term part of the schedule,
                and to refresh the schedule as new information becomes relevant.
              example: PT24H
              schema:
                type: string
            - in: query
              name: unit
              required: false
              description: |
                Unit of the schedule values to retrieve.
                If omitted, the unit of the sensor is used.
                The unit must be convertible from the sensor's unit.
              example: kW
              schema:
                type: string
            - in: query
              name: sign-convention
              required: false
              description: |
                Sign convention applied to power values in the response.
                - ``consumption-positive`` (default): consumption is positive, production is negative.
                - ``production-positive``: production is positive, consumption is negative.
                - ``wysiwyg`` (*what-you-see-is-what-you-get*): sign of database values and as seen in UI charts.
              example: consumption-positive
              schema:
                type: string
                enum:
                  - consumption-positive
                  - production-positive
                  - wysiwyg
          responses:
            200:
              description: PROCESSED
              content:
                application/json:
                  schema:
                    type: object
                    properties:
                      scheduler_info:
                        type: object
                        description: Information about the scheduler that executed the job.
                        additionalProperties: true

                      values:
                        type: array
                        items:
                          type: number
                        description: The scheduled values as a list of floats.

                      start:
                        type: string
                        format: date-time
                        description: Start time of the schedule (ISO 8601).

                      duration:
                        type: string
                        description: Duration covered by the schedule, expressed as an ISO 8601 duration.

                      unit:
                        type: string
                        description: Unit of the schedule's values.

                      sign-convention:
                        type: string
                        enum:
                          - consumption-positive
                          - production-positive
                        description: |
                          The sign convention of the schedule's values, and of any ``reaction`` objects, always stated, also where the request left it at the default.
                          For a ``wysiwyg`` request, it is the convention in which the sensor stores its values (consumption-positive where its ``consumption_is_positive`` attribute is true).

                      reaction:
                        type: array
                        description: |
                          Per-slot reaction curves, only present when the device's flex-model set ``react`` to true.
                          Experimental: not part of the stable API v3, and its design may still change, without a deprecation period.
                          Each object corresponds to one schedule value and describes how the device should react locally to a deviation at the connection.
                          The client sets the device to the curve's value at ``m_uncontrolled - reference``, with ``m_uncontrolled = meter - sum of the power of the devices that set react`` (measured where a device's curve is not flat, planned where it is), in the order of the flex-model, each device taking the deviation left by the devices before it.
                          Absorbing a deviation costs the device energy that nothing in the rules makes up for, so a controller following the rules must trigger a new schedule after absorbing, once the state of charge has drifted by a set amount from the plan, and in any case before a target, and when a deviation goes beyond the curve's ends.
                          On a sensor coarser than the scheduling resolution, a slot whose sub-slot curves disagree gets the mean of the sub-slot references, and a single point at the value as its curve.
                          Values share the schedule's unit and its ``sign-convention``, and every value is a finite number:
                          the schedule values, ``reference``, both axes of ``curve`` and each group's ``reference`` and ``range``.
                          A deviation is the uncontrolled power minus the reference in that convention (consumption-positive: a positive deviation is more uncontrolled consumption),
                          so a device absorbing a deviation one to one has a slope of -1 in either convention.
                        items:
                          type: object
                          properties:
                            reference:
                              type: number
                              description: The uncontrolled power the plan is balanced against, uncontrolled as the client sees it, i.e. everything at the connection but the devices that set react. Usually the uncontrolled forecast the plan assumed plus the plans of the flexible devices that did not set react; where a device's operation modes make the plan miss the price kink, the balance point, being the forecast shifted by the plan's miss (the negative of the planned device power where the plan holds the connection at zero, the capacity minus the planned device power where a capacity binds).
                            curve:
                              type: array
                              description: |
                                The device's setpoint for each deviation from the reference, as [deviation, setpoint] pairs with ascending deviations.
                                Linear between two points and flat beyond the first and last; a repeated deviation is a jump between two operation modes, and right at a jump the setpoint on the side of zero deviation applies. At a jump at exactly zero deviation, the device keeps its scheduled value.
                                Each setpoint minimises the cost of every commitment the device moves at the connection: the price kink, site capacities, and custom commitments.
                                The capacities of groups the device belongs to are left to the client, by way of ``groups``.
                                Whether and when the device changes mode near a jump is the client's policy. Clients must evaluate curves of any number of points.
                                A slot where the device does not react gets a single point at the scheduled value.
                                So does every slot of a device in a group with a ``share`` among its members, if the ``FlexMeasures-Client-Version`` header names a version of the FlexMeasures Client that ignores shares (before v0.12.0); its ``groups`` are then left out.
                              items:
                                type: array
                                items:
                                  type: number
                                minItems: 2
                                maxItems: 2
                            groups:
                              type: array
                              description: |
                                Only present where the device belongs to a group of devices with its own capacities, such as a feeder or a hybrid inverter,
                                or to several groups, such as the phases of a connection.
                                Per group, its own reference (its planned flow) and the range within which its flow may deviate from it.
                                The client caps the device's setpoint so that each group's flow stays within its ``reference + range``,
                                given what the group's other members (``members``, by power sensor) run at that moment, and their plans for those it does not know;
                                what the cap leaves of the deviation passes to the devices after it in the order of the flex-model, as any deviation a device does not absorb.
                              items:
                                type: object
                                properties:
                                  group:
                                    type: object
                                    description: 'The group, referenced as in the flex-model''s ``group`` field, such as ``{"asset": 8}``.'
                                  members:
                                    type: array
                                    items:
                                      type: object
                                      properties:
                                        sensor:
                                          type: integer
                                          description: The member's power sensor.
                                        share:
                                          type: number
                                          description: |
                                            The share of the member's power that counts towards the group, above 0 and below 1.
                                            Only present for a member that does not count in full.
                                    description: |
                                      The power sensors of the group's devices, as sensor references, such as ``{"sensor": 15}``.
                                      A member of which only a share of its power counts towards the group (such as a three-phase device on one phase) comes with that ``share``, such as ``{"sensor": 15, "share": 0.5}``:
                                      a deviation of the member from its plan then moves the group's flow by that share of it, so in the member's own power, the group's room is divided by the share.
                                  reference:
                                    type: number
                                    description: The group's planned flow.
                                  range:
                                    type: array
                                    items:
                                      type: number
                                      nullable: true
                                    minItems: 2
                                    maxItems: 2
                                    description: The lowest and highest deviation of the group's flow from its reference, ``null`` on a side without a limit. Hard and breach-priced capacities alike; a breach-priced one the plan already crosses is left out.
                                  curve:
                                    type: array
                                    description: |
                                      Only present where a breach-priced capacity narrows the range: how far the group's flow pays to deviate, per deviation of the uncontrolled power,
                                      as [deviation, group deviation] pairs, read like the device's curve. The client widens the range towards the curve's value at the deviation it sees.
                                      The curve never goes past the group's hard power capacity.
                                    items:
                                      type: array
                                      items:
                                        type: number
                                      minItems: 2
                                      maxItems: 2

                      status:
                        type: string
                        enum: ["PROCESSED"]
                        description: Processing status of the request.

                      message:
                        type: string
                        description: Human-readable message about request processing.
                  examples:
                    schedule:
                      summary: Schedule response
                      description: |
                        This message contains a schedule indicating to consume at various power
                        rates from 10am UTC onward for a duration of 45 minutes.
                      value:
                        values: [2.15, 3, 2]
                        start: "2015-06-02T10:00:00+00:00"
                        duration: "PT45M"
                        unit: "MW"
            202:
              description: Scheduling job status while the job is still running
              content:
                application/json:
                  schema:
                    type: object
                    properties:
                      status:
                        type: string
                        enum: ["QUEUED", "STARTED", "DEFERRED"]
                        description: Processing status of the scheduling job.

                      message:
                        type: string
                        description: Human-readable message about current job processing.
                  examples:
                    started:
                      summary: Scheduling job is still running
                      value:
                        status: "STARTED"
                        message: "The scheduling job is currently running."
            400:
              description: INVALID_TIMEZONE, INVALID_DOMAIN, UNKNOWN_SCHEDULE, UNRECOGNIZED_CONNECTION_GROUP
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            405:
              description: INVALID_METHOD
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Sensors
        """

        planning_horizon = min(  # type: ignore
            duration, current_app.config.get("FLEXMEASURES_PLANNING_HORIZON")
        )

        # Look up the scheduling job
        connection = current_app.queues["scheduling"].connection

        try:  # First try the scheduling queue
            job = Job.fetch(job_id, connection=connection)
        except NoSuchJobError:
            return unrecognized_event(job_id, "job")
        # The sensor in the URL is not enough: the job itself must concern something the user may read
        check_job_read_access(job)

        if job.is_finished and is_sequential_wrap_up_job(job):
            # The trigger endpoint returns the id of the job wrapping up a sequential schedule, which computes no schedule itself,
            # so serve the schedule from the job in its chain that computed it.
            # Until the wrap-up job finishes, its own status says how far the chain got.
            wrap_up_job_id = job.id
            job = find_sequential_subjob(job, sensor)
            if job is None:
                return unknown_schedule(
                    f"The scheduling jobs wrapped up by job {wrap_up_job_id} are no longer available."
                )
            check_job_read_access(job)

        if (
            not current_app.config.get("FLEXMEASURES_FALLBACK_REDIRECT")
            and job.is_failed
            and (job.meta.get("fallback_job_id") is not None)
        ):
            try:  # First try the scheduling queue
                job = Job.fetch(job.meta["fallback_job_id"], connection=connection)
            except NoSuchJobError:
                current_app.logger.error(
                    f"Fallback job with ID={job.meta['fallback_job_id']} (originator Job ID={job_id}) not found."
                )
                return unrecognized_event(job.meta["fallback_job_id"], "fallback-job")

        scheduler_info = dict(job.meta.get("scheduler_info", dict(scheduler="")))
        stock_values = [
            stock
            for stock in scheduler_info.pop("stock-values", [])
            if _may_read_stock(stock)
        ]
        if stock_values:
            scheduler_info["stock-values"] = stock_values
        # A job that never ran, such as one failed because a job earlier in its chain failed, used no scheduler to name
        scheduler_info_msg = (
            f"{scheduler_info['scheduler']} was used."
            if scheduler_info["scheduler"]
            else ""
        )

        if job.is_finished:
            message = "A scheduling job has been processed with your job ID"
        elif job.is_failed and (fallback_job_id := job.meta.get("fallback_job_id")):
            # redirect to the fallback schedule endpoint if the fallback_job_id
            # is defined in the metadata of the original job
            return fallback_schedule_redirect(
                message=job_status_description(job, scheduler_info_msg),
                location=url_for(
                    endpoint="SensorAPI:get_schedule",
                    uuid=fallback_job_id,
                    id=sensor.id,
                    _external=True,
                ),
            )
        elif job.is_failed:
            return unknown_schedule(job_status_description(job, scheduler_info_msg))
        else:
            job_status = job.get_status()
            job_status_name = (
                job_status.upper() if isinstance(job_status, str) else job_status.name
            )
            response = dict(
                status=job_status_name,
                message=job_status_description(job, scheduler_info_msg),
            )
            if use_legacy_job_responses(sensor.generic_asset):
                return response, 400
            return (
                response,
                202,
            )
        schedule_start = job.kwargs["start"]

        data_source = get_data_source_for_job(job)
        if data_source is None:
            return unknown_schedule(
                f"{message}, but no data source could be found for {data_source}. {scheduler_info_msg}"
            )

        power_values = sensor.search_beliefs(
            event_starts_after=schedule_start,
            event_ends_before=schedule_start + planning_horizon,
            source=data_source,
            most_recent_beliefs_only=True,
            one_deterministic_belief_per_event=True,
        )

        sign = 1
        if sign_convention == ScheduleSignConvention.WYSIWYG:
            # Return values without adjusting the sign of database values.
            # No sign inversion: what's in the DB and what is seen in UI charts is what the caller receives.
            pass
        elif sensor.measures_power:
            # Determine whether the database stores consumption as positive or negative.
            db_consumption_is_positive = sensor.get_attribute(
                "consumption_is_positive", False
            )
            if sign_convention == ScheduleSignConvention.CONSUMPTION_POSITIVE:
                # Caller wants consumption positive. Invert if DB stores it as negative.
                if not db_consumption_is_positive:
                    sign = -1
            elif sign_convention == ScheduleSignConvention.PRODUCTION_POSITIVE:
                # Caller wants production positive. Invert if DB already stores consumption positive.
                if db_consumption_is_positive:
                    sign = -1

        # Apply sign to get the values in the requested convention
        consumption_schedule = sign * simplify_index(power_values)["event_value"]
        if consumption_schedule.empty:
            # for not in-built schedulers, we are not sure if they would store time series in the db
            if scheduler_info["scheduler"] not in [
                "StorageScheduler",
                "ProcessScheduler",
            ]:
                return dict(scheduler_info=scheduler_info), 200
            return unknown_schedule(
                f"{message}, but the schedule was not found in the database. {scheduler_info_msg}"
            )

        # Update the planning window
        resolution = sensor.event_resolution
        # Calendar days are counted in the timezone of the sensor
        consumption_schedule = consumption_schedule.tz_convert(sensor.timezone)
        start = consumption_schedule.index[0]
        duration = min(duration, consumption_schedule.index[-1] + resolution - start)
        consumption_schedule = consumption_schedule[
            start : start + duration - resolution
        ]

        # Convert to the requested unit if needed
        if unit != sensor.unit:
            consumption_schedule = convert_units(
                consumption_schedule,
                from_unit=sensor.unit,
                to_unit=unit,
                event_resolution=resolution,
            )

        # The convention the values (and any reaction rules) are served in, resolved for a wysiwyg request by how the sensor stores them.
        if sign_convention == ScheduleSignConvention.WYSIWYG:
            served_sign_convention = (
                ScheduleSignConvention.CONSUMPTION_POSITIVE
                if sensor.get_attribute("consumption_is_positive", False)
                else ScheduleSignConvention.PRODUCTION_POSITIVE
            )
        else:
            served_sign_convention = sign_convention

        response = {
            "values": consumption_schedule.tolist(),
            "start": isodate.datetime_isoformat(start),
            "duration": duration_isoformat(duration),
            "unit": unit,
            "sign-convention": served_sign_convention,
        }

        # Optionally add per-slot reaction rules (opt-in via the flex-model field `react`),
        # aligned with the served schedule values.
        reaction_meta = (job.meta or {}).get("reaction_rules", {}).get(sensor.id)
        if reaction_meta is not None and reaction_meta.get("curve") is None:
            # A custom scheduler, or a release candidate of v1.2.0, may have stored rules without a curve, which leaves nothing for a client to follow.
            return unknown_schedule(
                f"The reaction rules of job {job.id} have no curve, so they cannot be served. Trigger a new schedule, with a scheduler that computes a curve for each device that sets `react`."
            )
        if reaction_meta is not None:
            response_sign = 1
            if sensor.measures_power:
                db_consumption_is_positive = sensor.get_attribute(
                    "consumption_is_positive", False
                )
                # Stored rule values are consumption-positive (scheduler convention).
                if sign_convention == ScheduleSignConvention.PRODUCTION_POSITIVE or (
                    sign_convention == ScheduleSignConvention.WYSIWYG
                    and not db_consumption_is_positive
                ):
                    response_sign = -1
            if _has_group_shares(reaction_meta) and client_ignores_group_shares():
                current_app.logger.warning(
                    "The FlexMeasures Client %s ignores the share for which a device counts in a group, and may see room in a group that is not there. "
                    "Sensor %s has such a group, so it is served a flat reaction curve at its schedule. Upgrade the client to v%s or later to let it react.",
                    request.headers[CLIENT_VERSION_HEADER],
                    sensor.id,
                    MIN_CLIENT_VERSION_FOR_GROUP_SHARES,
                )
                reaction_meta = _without_reaction(reaction_meta)
            response["reaction"] = _build_reaction_response(
                reaction_meta,
                values=consumption_schedule,
                resolution=resolution,
                to_unit=unit,
                sign=response_sign,
                device=str(sensor),
            )

        d, s = request_processed(scheduler_info_msg)
        response_body = dict(
            scheduler_info=scheduler_info,
            **response,
            **d,
        )
        return (
            response_body,
            s,
        )

    @route("/<id>", methods=["GET"])
    @use_kwargs(
        {
            "sensor": SensorIdField(
                data_key="id", status_if_not_found=HTTPStatus.NOT_FOUND
            )
        },
        location="path",
    )
    @permission_required_for_context("read", ctx_arg_name="sensor")
    @as_json
    def fetch_one(self, id, sensor: Sensor):
        """
        .. :quickref: Sensors; Fetch a given sensor
        ---
        get:
          summary: Fetch a given sensor
          description: |
            Fetch a given sensor by its ID.

            Its ETag header changes when the sensor changes (anything this endpoint returns, its attributes included).
            Send it back in an If-Match header when you update the sensor, so that you do not overwrite what another client changed meanwhile.

            With the namespace parameter (e.g. ?namespace=s2), only that top-level key of the sensor's attributes is returned, with an ETag of its own.
          security:
            - ApiKeyAuth: []
          parameters:
            - in: path
              name: id
              description: ID of the sensor to fetch.
              schema: SensorId
            - in: query
              name: namespace
              required: false
              description: A top-level key of the sensor's attributes, such as s2. With it, the response is only that namespace's contents (or {} if it does not exist yet), and the ETag is of those contents.
              schema:
                type: string
          responses:
            200:
              description: One Sensor
              headers:
                ETag:
                  description: The ETag of the sensor, as GET returns it. Send it back in If-Match on PATCH, so that the update is refused (412) if the sensor changed meanwhile.
                  schema:
                    type: string
              content:
                application/json:
                  schema: SensorSchema
                  examples:
                    price_sensor:
                      summary: A day-ahead price sensor recording 15-minute prices.
                      description: |
                        A day-ahead price sensor recording the day-ahead electricity price in EUR/kWh with a 15-minute resolution.
                        The sensor is assigned to asset 1.
                        Data from this sensor will be shown with offsets corresponding to the Europe/Amsterdam timezone.
                      value:
                        id: 14
                        name: day-ahead electricity price
                        unit: EUR/kWh
                        timezone: Europe/Amsterdam
                        event_resolution: PT15M
                        entity_address: ea1.2021-01.io.flexmeasures:fm1.14
                        attributes:
                          floor_datetimes_to_resolution: true
                        generic_asset_id: 1
                    power_sensor:
                      summary: A power sensor recording average consumption every 5 minutes.
                      description: |
                        A power sensor recording average power flow in kW with a 5-minute resolution.
                        The sensor records consumption as positive values.
                        It is assigned to asset 1.
                        Data from this sensor will be shown with offsets corresponding to the Europe/Amsterdam timezone.
                      value:
                        id: 5
                        name: power
                        unit: kW
                        timezone: Europe/Amsterdam
                        event_resolution: PT5M
                        entity_address: ea1.2021-01.io.flexmeasures:fm1.5
                        attributes:
                          consumption_is_positive: true
                        generic_asset_id: 1
            400:
              description: INVALID_REQUEST, REQUIRED_INFO_MISSING, UNEXPECTED_PARAMS
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            404:
              description: NOT_FOUND
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Sensors
        """

        namespace, invalid = requested_namespace()
        if invalid is not None:
            return invalid
        if namespace is not None:
            return namespace_response(sensor.attributes, namespace)
        body = sensor_schema.dump(sensor)
        return body, 200, etag_header(body)

    @route("", methods=["POST"])
    @use_args(sensor_schema)
    @permission_required_for_context(
        "edit-sensors",
        ctx_arg_pos=1,
        ctx_arg_name="generic_asset_id",
        ctx_loader=GenericAsset,
        pass_ctx_to_loader=True,
    )
    def post(self, sensor_data: dict):
        """
        .. :quickref: Sensors; Create a new sensor
        ---
        post:
          summary: Create a new Sensor
          description: This endpoint creates a new sensor for a given asset.
          security:
            - ApiKeyAuth: []
          requestBody:
            content:
              application/json:
                schema: SensorSchema
                examples:
                  create_sensor:
                    summary: Create power sensor
                    description: Create a power sensor for an asset
                    value:
                      "name": "power"
                      "event_resolution": "PT1H"
                      "unit": "kWh"
                      "generic_asset_id": 1
                      "attributes": '{"floor_datetimes_to_resolution": false}'
          responses:
            201:
              description: New Sensor
              content:
                application/json:
                  schema: SensorSchema
                  examples:
                    create_sensor:
                      summary: Power sensor response
                      description: The whole sensor is returned in the response
                      value:
                        "name": "power"
                        "unit": "kWh"
                        "entity_address": "ea1.2023-08.localhost:fm1.1"
                        "event_resolution": "PT1H"
                        "generic_asset_id": 1
                        "attributes": '{"floor_datetimes_to_resolution": false}'
                        "timezone": "UTC"
                        "id": 2
            400:
              description: INVALID_REQUEST, REQUIRED_INFO_MISSING, UNEXPECTED_PARAMS
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Sensors
        """
        sensor = Sensor(**sensor_data)
        db.session.add(sensor)
        db.session.flush()
        AssetAuditLog.add_record(
            sensor.generic_asset, f"Created sensor '{sensor.name}': {sensor.id}"
        )
        db.session.commit()

        return sensor_schema.dump(sensor), 201

    @route("/<id>", methods=["PATCH"])
    @use_args(partial_sensor_schema, location="json_unless_namespace")
    @use_kwargs({"sensor": SensorIdField(data_key="id")}, location="path")
    @permission_required_for_context("edit-sensors", ctx_arg_name="sensor")
    @as_json
    def patch(self, sensor_data: dict, id: int, sensor: Sensor):
        """
        .. :quickref: Sensors; Update a sensor
        ---
        patch:
          summary: Update a sensor
          description: |
            This endpoint updates the descriptive data of an existing sensor.

            Any subset of sensor fields can be sent.
            However, the following fields are not allowed to be updated:
            - id
            - generic_asset_id
            - entity_address

            Only admin users have rights to update the sensor fields. Be aware that changing unit, event resolution and knowledge horizon should currently only be done on sensors without existing belief data (to avoid a serious mismatch), or if you really know what you are doing.
            Changing the timezone of a sensor that records per day, month or year (such as `P1D`) is refused (422) once it has data.

            Send the ETag from GET in an If-Match header to have the update refused (412) if the sensor changed since you read it.
            Attributes are replaced as a whole, so this keeps you from overwriting what another client changed meanwhile.

            With the namespace parameter (e.g. ?namespace=s2), the body holds only that top-level key's new contents, which replace that namespace alone.
            Clients that each keep to their own namespace then do not get in each other's way.
          security:
            - ApiKeyAuth: []
          parameters:
            - in: path
              name: id
              description: ID of the sensor to update.
              schema: SensorId
            - in: query
              name: namespace
              required: false
              description: A top-level key of the sensor's attributes, such as s2. With it, the request body is that namespace's new contents, which replace only that namespace (the rest of the sensor is untouched); If-Match is compared with the namespace's ETag (from GET with the same namespace), so a change elsewhere does not make it stale; and the response is the namespace's new contents with their new ETag.
              schema:
                type: string
            - in: header
              name: If-Match
              required: false
              description: The ETag of the sensor, as read with GET. If the sensor changed since, the update is refused with 412. Without it, the update is made regardless.
              schema:
                type: string
          requestBody:
            content:
              application/json:
                schema: SensorSchema
                examples:
                  update_sensor:
                    summary: Update sensor name
                    description: Update the name of a sensor
                    value:
                      "name": "POWER"
          responses:
            200:
              description: Updated Sensor
              headers:
                ETag:
                  description: The ETag of the sensor, as GET returns it. Send it back in If-Match on PATCH, so that the update is refused (412) if the sensor changed meanwhile.
                  schema:
                    type: string
              content:
                application/json:
                  schema: SensorSchema
                  examples:
                    update_sensor:
                      summary: Update sensor name
                      description: Update the name of a sensor
                      value:
                        "name": "POWER"
                        "unit": "m³/h"
                        "entity_address": "ea1.2023-08.localhost:fm1.1"
                        "event_resolution": "PT10M"
                        "generic_asset_id": 4
                        "timezone": "UTC"
                        "id": 2
            400:
              description: INVALID_REQUEST, REQUIRED_INFO_MISSING, UNEXPECTED_PARAMS
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            412:
              description: PRECONDITION_FAILED (the sensor, or with the namespace parameter that namespace, changed since the ETag sent in If-Match)
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Sensors
        """
        namespace, invalid = requested_namespace()
        if invalid is not None:
            return invalid
        if namespace is not None:

            def apply(attributes: dict):
                update_sensor(
                    sensor,
                    partial_sensor_schema.load({"attributes": json.dumps(attributes)}),
                )

            return patch_namespace(sensor, "sensor", namespace, apply)
        if (
            stale := check_if_match(
                sensor, "sensor", lambda: sensor_schema.dump(sensor)
            )
        ) is not None:
            return stale
        update_sensor(sensor, sensor_data)
        db.session.commit()
        body = sensor_schema.dump(sensor)
        return body, 200, etag_header(body)

    @route("/<id>", methods=["DELETE"])
    @use_kwargs({"sensor": SensorIdField(data_key="id")}, location="path")
    @as_json
    def delete(self, id: int, sensor: Sensor):
        """Delete a sensor given its identifier.
        .. :quickref: Sensors; Delete a sensor
        ---
        delete:
          summary: Delete a sensor
          description: This endpoint deletes an existing sensor, as well as all measurements recorded for it.
          security:
            - ApiKeyAuth: []
          parameters:
            - in: path
              name: id
              description: ID of the sensor to delete.
              schema: SensorId
          responses:
            204:
              description: DELETED
            400:
              description: INVALID_REQUEST, REQUIRED_INFO_MISSING, UNEXPECTED_PARAMS
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Sensors
        """

        check_access(sensor.generic_asset, "edit-sensors")
        sensor_name = sensor.name
        if sensor_contains_data(sensor):
            check_access(sensor, "delete-data")
        # An automation refers to its sensors by ID, which no foreign key protects, so its runs are refused once one is gone.
        # Finding them works out the sensors of every automation, which is acceptable for something as rare as deleting a sensor.
        involved_automations = get_automations_involving_sensor(sensor)
        delete_sensor_and_data(sensor)
        db.session.commit()
        # This comes after the commit, as working out a status may roll back the session.
        commit_refreshed_automation_statuses(
            involved_automations, after=f"sensor {id} was deleted"
        )
        current_app.logger.info("Deleted sensor '%s'." % sensor_name)
        return {}, 204

    @route("/<id>/data", methods=["DELETE"])
    @use_kwargs({"sensor": SensorIdField(data_key="id")}, location="path")
    @permission_required_for_context("delete-data", ctx_arg_name="sensor")
    @as_json
    def delete_data(
        self,
        id: int,
        sensor: Sensor,
    ):
        """
        .. :quickref: Sensors; Delete sensor data
        ---
        delete:
          summary: Delete sensor data
          description: >
            This endpoint deletes data for a sensor.
            Optionally, filter by source, start time and/or end time.
            A missing source means all sources are deleted.
            Without a request body, all data of the sensor is deleted.
          security:
            - ApiKeyAuth: []
          parameters:
            - name: id
              in: path
              description: ID of the sensor to delete data for.
              required: true
              schema: SensorId
          requestBody:
            required: false
            content:
              application/json:
                schema: DeleteSensorDataSchema
          responses:
            204:
              description: SENSOR_DATA_DELETED
            400:
              description: INVALID_REQUEST, REQUIRED_INFO_MISSING, UNEXPECTED_PARAMS
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Sensors
        """
        schema = DeleteSensorDataSchema()
        schema.context = {"sensor": sensor}
        try:
            body = schema.load(load_optional_filters(request))
        except ValidationError as e:
            return unprocessable_entity(e.messages)

        source = body.get("source")
        start = body.get("start")
        end = body.get("end")

        query = delete(TimedBelief).where(TimedBelief.sensor_id == sensor.id)
        if source is not None:
            query = query.where(TimedBelief.source_id == source.id)
        if start is not None:
            query = query.where(TimedBelief.event_start >= start)
        if end is not None:
            # "end" means the event must end at or before this datetime.
            # Event end = event_start + sensor.event_resolution, so the condition is:
            #   event_start + resolution <= end  ⟺  event_start <= end - resolution
            # For instantaneous sensors (resolution = 0) this becomes event_start <= end.
            query = query.where(
                TimedBelief.event_start
                <= subtract_resolution(end, sensor.event_resolution, sensor.timezone)
            )
        db.session.execute(query)

        audit_message = f"Deleted data for sensor '{sensor.name}': {sensor.id}"
        if source is not None:
            audit_message += f", source: {source.id}"
        if start is not None:
            audit_message += f", from: {start}"
        if end is not None:
            audit_message += f", until: {end}"
        AssetAuditLog.add_record(
            sensor.generic_asset,
            audit_message,
        )
        db.session.commit()

        return {}, 204

    @route("/<id>/annotations", methods=["DELETE"])
    @use_kwargs({"sensor": SensorIdField(data_key="id")}, location="path")
    @permission_required_for_context("delete", ctx_arg_name="sensor")
    @as_json
    def delete_annotations(
        self,
        id: int,
        sensor: Sensor,
    ):
        """
        .. :quickref: Sensors; Delete sensor annotations
        ---
        delete:
          summary: Delete sensor annotations
          description: >
            This endpoint deletes the annotations of a sensor.
            Optionally, filter by source, start time and/or end time.
            Only annotations that lie entirely between the start and end times are deleted.
            Without a request body, all annotations of the sensor are deleted.
            An annotation that is also registered on another sensor, an asset or an account is only removed from this sensor.
          security:
            - ApiKeyAuth: []
          parameters:
            - name: id
              in: path
              description: ID of the sensor to delete annotations for.
              required: true
              schema: SensorId
          requestBody:
            required: false
            content:
              application/json:
                schema: DeleteSensorAnnotationsSchema
          responses:
            200:
              description: PROCESSED
              content:
                application/json:
                  schema:
                    type: object
                    properties:
                      message:
                        type: string
                      deleted:
                        type: integer
                        description: The number of annotations removed from the sensor.
                  example:
                    message: Deleted 2 annotations.
                    deleted: 2
            400:
              description: INVALID_REQUEST, REQUIRED_INFO_MISSING, UNEXPECTED_PARAMS
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Sensors
            - Annotations
        """
        try:
            body = DeleteSensorAnnotationsSchema().load(load_optional_filters(request))
        except ValidationError as e:
            return unprocessable_entity(e.messages)

        source = body.get("source")
        start = body.get("start")
        end = body.get("end")

        query = select(Annotation.id).join(
            SensorAnnotationRelationship,
            SensorAnnotationRelationship.annotation_id == Annotation.id,
        )
        query = query.where(SensorAnnotationRelationship.sensor_id == sensor.id)
        if source is not None:
            query = query.where(Annotation.source_id == source.id)
        if start is not None:
            query = query.where(Annotation.start >= start)
        if end is not None:
            query = query.where(Annotation.end <= end)
        annotation_ids = db.session.scalars(query).all()

        if annotation_ids:
            # Unlink the annotations from this sensor, then delete those no longer registered anywhere.
            db.session.execute(
                delete(SensorAnnotationRelationship).where(
                    SensorAnnotationRelationship.sensor_id == sensor.id,
                    SensorAnnotationRelationship.annotation_id.in_(annotation_ids),
                )
            )
            db.session.execute(
                delete(Annotation).where(
                    Annotation.id.in_(annotation_ids),
                    ~exists().where(
                        SensorAnnotationRelationship.annotation_id == Annotation.id
                    ),
                    ~exists().where(
                        GenericAssetAnnotationRelationship.annotation_id
                        == Annotation.id
                    ),
                    ~exists().where(
                        AccountAnnotationRelationship.annotation_id == Annotation.id
                    ),
                )
            )
            db.session.expire(sensor, ["annotations"])

            audit_message = f"Deleted {len(annotation_ids)} annotation(s) for sensor '{sensor.name}': {sensor.id}"
            if source is not None:
                audit_message += f", source: {source.id}"
            if start is not None:
                audit_message += f", from: {start}"
            if end is not None:
                audit_message += f", until: {end}"
            AssetAuditLog.add_record(sensor.generic_asset, audit_message)
        db.session.commit()

        n = len(annotation_ids)
        return {
            "message": f"Deleted {n} annotation{'' if n == 1 else 's'}.",
            "deleted": n,
        }, 200

    @route("/<id>/stats", methods=["GET"])
    @use_kwargs({"sensor": SensorIdField(data_key="id")}, location="path")
    @use_kwargs(
        {
            "sort_keys": fields.Boolean(data_key="sort", load_default=True),
            "event_start_time": fields.Str(load_default=None),
            "event_end_time": fields.Str(load_default=None),
            "fresh": fields.Boolean(load_default=False),
        },
        location="query",
    )
    @permission_required_for_context("read", ctx_arg_name="sensor")
    @as_json
    def get_stats(
        self,
        id,
        sensor: Sensor,
        event_start_time: str,
        event_end_time: str,
        sort_keys: bool,
        fresh: bool,
    ):
        """
        .. :quickref: Sensors; Get sensor stats
        ---
        get:
          summary: Get sensor stats
          description: |
            This endpoint fetches sensor stats for all the historical data.
            Stats are reported per data source that recorded data for this sensor.
            When more than one source recorded data, an extra "All sources" entry summarises them together.
          security:
            - ApiKeyAuth: []
          parameters:
            - in: path
              name: id
              description: ID of the sensor to fetch stats for.
              schema: SensorId
            - in: query
              name: event_start_time
              description: Start of the period to fetch stats for, in ISO 8601 format.
              schema:
                type: string
                format: date-time
            - in: query
              name: event_end_time
              description: End of the period to fetch stats for, in ISO 8601 format.
              schema:
                type: string
                format: date-time
            - in: query
              name: sort
              description: Whether to sort the stats by keys (defaults to true).
              schema:
                type: boolean
            - in: query
              name: fresh
              description: Whether to compute fresh data, bypassing any cached results (defaults to false).
              schema:
                type: boolean
          responses:
            200:
              description: PROCESSED
              content:
                application/json:
                  examples:
                    successful_response:
                      summary: Successful response
                      description: A successful response with sensor stats
                      value:
                        "All sources":
                          "First event start": "2015-06-02T10:00:00+00:00"
                          "Last event end": "2015-10-03T10:00:00+00:00"
                          "Last recorded": "2015-10-03T10:02:24+00:00"
                          "Min value": 0.0
                          "Max value": 120.0
                          "Mean value": 55.0
                          "Sum over values": 1100.0
                          "Number of values": 20
                        "some data source":
                          "First event start": "2015-06-02T10:00:00+00:00"
                          "Last event end": "2015-10-02T10:00:00+00:00"
                          "Last recorded": "2015-10-02T10:01:12+00:00"
                          "Min value": 0.0
                          "Max value": 100.0
                          "Mean value": 50.0
                          "Sum over values": 500.0
                          "Number of values": 10
                        "some other data source":
                          "First event start": "2015-07-02T10:00:00+00:00"
                          "Last event end": "2015-10-03T10:00:00+00:00"
                          "Last recorded": "2015-10-03T10:02:24+00:00"
                          "Min value": 10.0
                          "Max value": 120.0
                          "Mean value": 60.0
                          "Sum over values": 600.0
                          "Number of values": 10
            400:
              description: INVALID_REQUEST, REQUIRED_INFO_MISSING, UNEXPECTED_PARAMS
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Sensors
        """
        return (
            get_sensor_stats(
                sensor,
                event_start_time,
                event_end_time,
                sort_keys,
                from_cache=not fresh,
            ),
            200,
        )

    @route("/<id>/status", methods=["GET"])
    @use_kwargs({"sensor": SensorIdField(data_key="id")}, location="path")
    @use_kwargs(
        {"asset": AssetIdField(data_key="asset", required=False, load_default=None)},
        location="query",
    )
    @permission_required_for_context("read", ctx_arg_name="sensor")
    @as_json
    def get_status(self, id, sensor, asset=None):
        """
        .. :quickref: Data; Get status of sensor data
        ---
        get:
          summary: Get sensor status
          description: |
            This endpoint fetches the current status of data for the specified sensor.
            The status includes information about the sensor data's status, staleness and resolution.
            Data that is not stale may still be incomplete, in which case the status says what it leaves out (see the examples).
            Each status names its fields in kebab case (staleness-since, source-type, asset-id, asset-name); the snake case spellings (staleness_since, source_type, asset_id, asset_name) are deprecated, return the same values, and will be removed in a future API version.
          security:
            - ApiKeyAuth: []
          parameters:
            - in: path
              name: id
              description: ID of the sensor to fetch status for.
              schema: SensorId
            - in: query
              name: asset
              required: false
              description: |
                ID of the asset whose status page the sensor is reported on.
                This asset is not necessarily the asset that the sensor belongs to; it can also be an asset that refers to the sensor in its flex-context or in the sensors shown on its graphs page.
                It only affects the reported relation between the sensor and the asset.
                Defaults to the asset that the sensor belongs to.
              schema:
                type: integer
          responses:
            200:
              description: PROCESSED
              content:
                application/json:
                  examples:
                    successful_response:
                      summary: Successful response
                      description: A successful response with sensor status data
                      value:
                        sensors_data:
                        - staleness: "PT2H"
                          stale: true
                          staleness-since: "2024-01-15T14:30:00+00:00"
                          staleness_since: "2024-01-15T14:30:00+00:00"
                          reason: "data is outdated"
                          source-type: "forecast"
                          source_type: "forecast"
                          id: 64907
                          name: "temperature"
                          resolution: "PT5M"
                          asset-id: 1
                          asset_id: 1
                          asset-name: "Building A"
                          asset_name: "Building A"
                          relation: "sensor belongs to this asset"
                    partial-aggregate:
                      summary: An aggregate leaving out a member
                      description: |
                        The status of a device group's aggregate, recorded by an `AggregatorReporter`, whose most recent aggregate old enough to count as stale left out the heat pump's meter, because it did not report.
                        `missing-members` lists the sensors left out, and is left out itself where no member is missing.
                      value:
                        sensors_data:
                        - staleness: "PT6M"
                          stale: false
                          staleness-since: "2024-01-15T14:30:00+00:00"
                          staleness_since: "2024-01-15T14:30:00+00:00"
                          reason: "most recent data is 6 minutes old, which is not more than 30 minutes old; the most recent aggregate old enough to count as stale leaves out 'Heat pump' / power (88754), which did not report"
                          source-type: "reporter"
                          source_type: "reporter"
                          id: 88750
                          name: "power"
                          resolution: "PT15M"
                          asset-id: 12
                          asset_id: 12
                          asset-name: "Street"
                          asset_name: "Street"
                          relation: "sensor belongs to this asset"
                          missing-members:
                            - id: 88754
                              name: "power"
                              asset-name: "Heat pump"
            400:
              description: INVALID_REQUEST, REQUIRED_INFO_MISSING, UNEXPECTED_PARAMS
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            404:
              description: ASSET_NOT_FOUND
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Sensors
        """

        if asset is not None:
            check_access(asset, "read")
        status_data = [
            {
                **status,
                "staleness-since": status["staleness_since"],
                "source-type": status["source_type"],
                "asset-id": status["asset_id"],
                "asset-name": status["asset_name"],
            }
            for status in serialize_sensor_status_data(sensor=sensor, asset=asset)
        ]

        return {"sensors_data": status_data}, 200

    @route("/<id>/forecasts/trigger", methods=["POST"])
    @limit_triggers()
    @use_args(
        ForecastingTriggerSchema(
            # partial=True,
            # The API always queues a job, whose results only make sense when they are recorded,
            # so dry runs are supported on the CLI only.
            # Note that dry-run is already left out of the OpenAPI schema, being a CLI-exclusive field.
            # Server paths to write models and outputs to are for the CLI only, too:
            # excluded fields are refused as unknown, before the schema creates any directory.
            exclude=EXCLUDED_FORECASTING_FIELDS
            + ["dry_run", "model_save_dir", "output_path"],
        ),
        location="combined_sensor_data_description",
        as_kwargs=True,
    )
    @permission_required_for_context("trigger-forecasts", ctx_arg_name="sensor_to_save")
    @permission_required_for_context(
        "read",
        ctx_arg_name="config",
        ctx_loader=regressors_loader,
        pass_ctx_to_loader=True,
    )
    def trigger_forecast(self, id: int, **params):
        """
        .. :quickref: Forecasts; Trigger forecasting job for one sensor
        ---
        post:
          summary: Trigger forecasting job for one sensor
          description: |
            Trigger a forecasting job for a sensor.

            This endpoint starts a forecasting job asynchronously and returns a job UUID.
            The job will run in the background and generate forecasts for the specified period.

            Once triggered, the job status and results can be retrieved using the
            ``GET /api/v3_0/sensors/<id>/forecasts/<uuid>`` endpoint.

          security:
            - ApiKeyAuth: []
          parameters:
            - in: path
              name: id
              required: true
              description: ID of the sensor for which to trigger forecasting.
              example: 5
              schema:
                type: integer
          requestBody:
            required: true
            content:
              application/json:
                schema: forecasting_trigger_schema_openAPI
                example:
                  start: "2026-01-15T00:00:00+01:00"
                  duration: "P2D"
          responses:
            202:
              description: ACCEPTED (Forecasting job queued for processing)
              content:
                application/json:
                  schema:
                    type: object
                    properties:
                      job:
                        type: string
                        description: UUID of the queued forecasting job (canonical field; use this).
                      status:
                        type: string
                        enum: ["ACCEPTED"]
                      message:
                        type: string
                      job-url:
                        type: string
                        format: uri
                        description: URL to query the generic job status API.
                      results-url:
                        type: string
                        format: uri
                        description: URL to fetch the forecast results for this job once it is complete.
                      forecast:
                        type: string
                        description: Legacy alias of `job`, kept for backward compatibility. Prefer `job`.
                  example:
                    status: "ACCEPTED"
                    job: "b3d26a8a-7a43-4a9f-93e1-fc2a869ea97b"
                    message: "Forecasting job has been queued."
                    job-url: "/api/v3_0/jobs/b3d26a8a-7a43-4a9f-93e1-fc2a869ea97b"
                    results-url: "/api/v3_0/sensors/3/forecasts/b3d26a8a-7a43-4a9f-93e1-fc2a869ea97b"
                    forecast: "b3d26a8a-7a43-4a9f-93e1-fc2a869ea97b"
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Sensors
        """
        # NOTE: This endpoint reuses the same validation logic as the
        # `flexmeasures add forecasts` CLI command.

        # Load the original JSON payload
        parameters = request.get_json()

        # Put the sensor to save in the parameters
        parameters["sensor"] = params["sensor_to_save"].id

        # Set forecaster model
        model = parameters.pop("model", "TrainPredictPipeline")

        # Instantiate the forecaster
        try:
            forecaster = get_data_generator(
                source=None,
                model=model,
                config=parameters.pop("config", {}),
                save_config=True,
                data_generator_type=Forecaster,
            )
        except ValidationError as err:
            return unprocessable_entity(err.messages)

        # Annotations used as regressors must be readable by the caller, too.
        check_annotation_source_access(annotation_sources(forecaster))

        forecaster.set_job_trigger("API")

        # Queue forecasting job
        try:
            pipeline_returns = forecaster.compute(parameters=parameters, as_job=True)
        except Exception as e:
            current_app.logger.exception("Forecast job failed to enqueue.")
            return unprocessable_entity(str(e))

        # Keep legacy `forecast` key for backward compatibility; prefer `job`.
        return request_accepted_for_processing(
            pipeline_returns["job_id"],
            legacy_key="forecast",
            job_results_url=url_for(
                "SensorAPI:get_forecast", id=id, uuid=pipeline_returns["job_id"]
            ),
            status_code=(
                200
                if use_legacy_job_responses(params["sensor_to_save"].generic_asset)
                else 202
            ),
        )

    @route("/<id>/forecasts/<uuid>", methods=["GET"])
    @use_kwargs(
        {
            "sensor": SensorIdField(data_key="id"),
            "job_id": fields.Str(data_key="uuid", required=True),
        },
        location="path",
    )
    @permission_required_for_context("read", ctx_arg_name="sensor")
    def get_forecast(self, id: int, uuid: str, sensor: Sensor, job_id: str):
        """
        .. :quickref: Forecasts; Get forecast for one sensor
        ---
        get:
          summary: Get forecast for one sensor
          description: |
            Fetch the results of a previously triggered forecasting job.

            While the forecasting job is still running, this endpoint returns its
            current status. Once the job has completed successfully, the endpoint
            returns the generated forecast.

            The returned forecast represents the most recent belief per event and
            covers the period for which forecasts were generated.
          security:
            - ApiKeyAuth: []
          parameters:
            - in: path
              name: id
              required: true
              description: ID of the sensor for which the forecast was triggered.
              example: 5
              schema:
                type: integer
            - in: path
              name: uuid
              required: true
              description: UUID of the forecasting job returned by the trigger endpoint.
              example: b3d26a8a-7a43-4a9f-93e1-fc2a869ea97b
              schema:
                type: string
          responses:
            200:
              description: Forecast job results
              content:
                application/json:
                  schema:
                    type: object
                    properties:
                      status:
                        type: string
                        enum: ["FINISHED"]
                        description: Processing status of the request.
                      start:
                        type: string
                        format: date-time
                        description: Start time of the forecast values (ISO 8601).
                      duration:
                        type: string
                        description: Duration covered by the forecast, expressed as an ISO 8601 duration.
                      unit:
                        type: string
                        description: Unit of the forecast values.
                      values:
                        type: array
                        items:
                          type: number
                        description: Forecast values.
                  examples:
                    finished:
                      summary: Finished forecasting job
                      value:
                        start: "2025-10-15T00:00:00+01:00"
                        duration: "PT4H"
                        unit: "kW"
                        values: [1.2, 1.5, 1.4, 0.8]
            202:
              description: Forecast job status
              content:
                application/json:
                  schema:
                    type: object
                    properties:
                      status:
                        type: string
                        enum: ["QUEUED", "DEFERRED", "STARTED"]
                        description: Processing status of the request.
                  examples:
                    started:
                      summary: Started forecasting job
                      value:
                        status: "STARTED"
            400:
              description: UNKNOWN_FORECAST
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Sensors
        """

        # Fetch job from RQ
        queue = current_app.queues["forecasting"]
        connection = queue.connection

        # Fetch job
        try:
            job = Job.fetch(job_id, connection=connection)
        except NoSuchJobError:
            return unprocessable_entity(f"Job {job_id} not found.")

        # Ensure the sensor in the URL matches the sensor associated with the forecast job
        job_sensor_id = job.meta.get("sensor_id")
        if job_sensor_id != sensor.id:
            return unprocessable_entity(
                f"Sensor ID mismatch: job {job_id} is for sensor {job_sensor_id}, not sensor {sensor.id}."
            )
        if job.dependency_ids:
            forecast_job_ids = [
                dep.decode("utf-8") if isinstance(dep, bytes) else dep
                for dep in job.dependency_ids
            ]
            response = dict(
                message="The forecasting job led to forecasts over different periods. Please query an individual period by calling this endpoint with one of the listed job IDs",
                forecasts=forecast_job_ids,
            )

            d, s = request_processed()
            return dict(**response), s

        # Check job status
        if job.is_finished:
            message = "A forecasting job has been processed with your job ID"
        else:
            job_status = job.get_status()
            job_status_name = (
                job_status.upper() if isinstance(job_status, str) else job_status.name
            )
            return (
                dict(
                    status=job_status_name,
                    message=job_status_description(job),
                ),
                202 if job.get_status() != JobStatus.FAILED else 422,
            )

        # Job finished → fetch forecasts from DB
        # search for forecasts linked to this job and sensor
        try:
            data_source = get_data_source_for_job(job, type="forecasting")

            forecasts = sensor.search_beliefs(
                event_starts_after=job.meta.get("start"),
                event_ends_before=job.meta.get("end"),
                source=data_source,
                most_recent_beliefs_only=True,
                use_latest_version_per_event=True,
                one_deterministic_belief_per_event=True,
            ).reset_index()
        except Exception as e:
            current_app.logger.exception("Failed to get forecast job status.")
            return unprocessable_entity(str(e))

        if forecasts.empty:
            return unknown_forecast(
                f"{message}, but the forecast was not found in the database."
            )
        start = forecasts["event_start"].min()
        last_event_start = forecasts["event_start"].max()

        resolution = sensor.event_resolution
        duration = add_resolution(last_event_start, resolution, sensor.timezone) - start

        response = dict(
            start=start.isoformat(),
            duration=isodate.duration_isoformat(duration),
            values=forecasts["event_value"].tolist(),
            unit=sensor.unit,
        )

        d, s = request_processed()
        return dict(**response), s

    @route("/<id>/annotations", methods=["POST"])
    @use_kwargs({"sensor": SensorIdField(data_key="id")}, location="path")
    @use_args(annotation_schema)
    @permission_required_for_context("annotate", ctx_arg_name="sensor")
    def post_annotation(self, annotation: Annotation, id: int, sensor: Sensor):
        """.. :quickref: Sensors; Add an annotation to a sensor.
        ---
        post:
          summary: Creates a new sensor annotation.
          description: |
            This endpoint creates a new :ref:`annotation <annotations>` on a sensor.

            Posting an annotation that already exists (same content, start, prior, type and source) returns it with status 200.
            With a prior, a different end changes the end of the existing annotation, if this server allows overwriting data (FLEXMEASURES_ALLOW_DATA_OVERWRITE).
            Otherwise, the request is refused with status 409.
            Without a prior, a different end creates a separate annotation.
            An annotation is one event, shared by every organisation, asset and sensor it is linked to, so its new end shows on all of them.
            Changing its end therefore needs permission to annotate each of them; otherwise, the request is refused with status 403 and nothing changes.
            To keep separate events apart, give them a distinct content, for example by including the asset name.

          security:
            - ApiKeyAuth: []
          parameters:
            - name: id
              in: path
              description: The ID of the sensor to register the annotation on.
              required: true
              schema:
                type: integer
          requestBody:
            content:
              application/json:
                schema: AnnotationSchema
          responses:
            200:
              description: OK
            201:
              description: PROCESSED
            400:
              description: INVALID_REQUEST
            401:
              description: UNAUTHORIZED
            403:
              description: INVALID_SENDER
            409:
              description: CONFLICT
            422:
              description: UNPROCESSABLE_ENTITY
          tags:
            - Sensors
            - Annotations
        """

        # Use get_or_create to handle duplicates gracefully
        annotation, is_new = get_or_create_annotation(annotation)
        if not is_new:
            refusal = refuse_annotation_end_change(annotation, annotated=sensor)
            if refusal is not None:
                db.session.rollback()
                return refusal

        # Link annotation to sensor
        if annotation not in sensor.annotations:
            sensor.annotations.append(annotation)

        db.session.commit()

        # Return appropriate status code
        status_code = 201 if is_new else 200
        return annotation_schema.dump(annotation), status_code
