from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import json
import re
from timely_beliefs.beliefs.classes import BeliefsDataFrame
from timely_beliefs.sensors.func_store import knowledge_horizons
from typing import Sequence
from datetime import timedelta

from flask import Response, current_app
from marshmallow import ValidationError
from redis.exceptions import ConnectionError as RedisConnectionError, RedisError
from werkzeug.exceptions import Forbidden, Unauthorized
from numpy import array
from rq import Queue, Worker
from rq.job import Job
from sqlalchemy import inspect as sa_inspect, select
from sqlalchemy.exc import IntegrityError

from flexmeasures.data import db
from flexmeasures.data.models.audit_log import AssetAuditLog
from flexmeasures.data.models.user import Account
from flexmeasures.data.services.data_ingestion import (
    BeliefReplacementNotAllowed,
    add_beliefs_to_db_and_enqueue_forecasting_jobs,
    is_belief_replacement,
)
from flexmeasures.data.models.generic_assets import GenericAsset
from flexmeasures.data.queries.generic_assets import asset_is_in_subtree
from flexmeasures.data.services.automation_copies import (
    copy_automations,
    SkippedAutomation,
)
from flexmeasures.data.models.time_series import Sensor
from flexmeasures.data.services.job_map import NoRedisConfigured
from flexmeasures.data.utils import (
    SAVE_TO_DB_SUCCESS,
    SAVE_TO_DB_SUCCESS_BUT_NOTHING_NEW,
    SAVE_TO_DB_SUCCESS_WITH_UNCHANGED_BELIEFS_SKIPPED,
    TEMPLATE_COPY_GUIDANCE_PREFIX,
)
from flexmeasures.auth.policy import check_access
from flexmeasures.api.common.responses import (
    conflicting_annotation,
    invalid_replacement,
    invalid_sender,
    ResponseTuple,
    request_processed,
    request_accepted_for_processing,
    already_received_and_successfully_processed,
)
from flexmeasures.data.schemas.generic_assets import GenericAssetSchema as AssetSchema
from flexmeasures.data.schemas.utils import FMValidationError
from flexmeasures.utils.error_utils import error_handling_router


def upsample_values(
    value_groups: list[list[float]] | list[float],
    from_resolution: timedelta,
    to_resolution: timedelta,
) -> list[list[float]] | list[float]:
    """Upsample the values (in value groups) to a smaller resolution.
    from_resolution has to be a multiple of to_resolution"""
    if from_resolution % to_resolution == timedelta(hours=0):
        n = from_resolution // to_resolution
        if isinstance(value_groups[0], list):
            value_groups = [
                list(array(value_group).repeat(n)) for value_group in value_groups
            ]
        else:
            value_groups = list(array(value_groups).repeat(n))
    return value_groups


def unique_ever_seen(iterable: Sequence, selector: Sequence):
    """
    Return unique iterable elements with corresponding lists of selector elements, preserving order.

    >>> a, b = unique_ever_seen([[10, 20], [10, 20], [20, 40]], [1, 2, 3])
    >>> print(a)
    [[10, 20], [20, 40]]
    >>> print(b)
    [[1, 2], 3]
    """
    u = []
    s = []
    for iterable_element, selector_element in zip(iterable, selector):
        if iterable_element not in u:
            u.append(iterable_element)
            s.append(selector_element)
        else:
            us = s[u.index(iterable_element)]
            if not isinstance(us, list):
                us = [us]
            us.append(selector_element)
            s[u.index(iterable_element)] = us
    return u, s


def enqueue_forecasting_jobs(
    forecasting_jobs: list[Job] | None = None,
):
    """Enqueue forecasting jobs.

    :param forecasting_jobs: list of forecasting Jobs for redis queues.
    """
    if forecasting_jobs is not None:
        [current_app.queues["forecasting"].enqueue_job(job) for job in forecasting_jobs]


def save_and_enqueue(
    data: BeliefsDataFrame | list[BeliefsDataFrame],
    forecasting_jobs: list[Job] | None = None,
    save_changed_beliefs_only: bool = True,
) -> ResponseTuple:
    status = add_beliefs_to_db_and_enqueue_forecasting_jobs(
        data,
        forecasting_jobs=forecasting_jobs,
        save_changed_beliefs_only=save_changed_beliefs_only,
    )

    # Pick a response
    if status == SAVE_TO_DB_SUCCESS:
        return request_processed()
    elif status in (
        SAVE_TO_DB_SUCCESS_WITH_UNCHANGED_BELIEFS_SKIPPED,
        SAVE_TO_DB_SUCCESS_BUT_NOTHING_NEW,
    ):
        return already_received_and_successfully_processed()
    return invalid_replacement()


def queue_has_connected_workers(queue: Queue) -> bool:
    """Return True when an RQ queue is reachable and has connected workers."""
    try:
        return bool(Worker.all(queue=queue))
    except RedisConnectionError:
        return False


def process_sensor_data_ingestion(
    sensor_id: int,
    user_id: int,
    sensor_data: dict | None = None,
    uploaded_files: list[dict] | None = None,
    upload_data: dict | None = None,
    forecasting_jobs: list[Job] | None = None,
    save_changed_beliefs_only: bool = True,
    force_synchronous: bool = False,
) -> ResponseTuple:
    """Process sensor data ingestion asynchronously when possible.

    If an ingestion queue with connected workers is available, enqueue a background
    job and return ``202 Accepted``. If no worker is available, process the data
    synchronously and return the resulting ingestion response. As a compatibility
    exception, callers can force synchronous processing for compatibility purposes.

    :raises FMValidationError: if the data is processed directly and turns out invalid, such as a file that cannot be read.
    """
    ingestion_queue = current_app.queues.get("ingestion")
    if force_synchronous:
        current_app.logger.info(
            "Processing sensor data directly as requested by caller."
        )
    elif ingestion_queue is None:
        current_app.logger.warning(
            "No ingestion queue configured. Processing sensor data directly."
        )
    elif queue_has_connected_workers(ingestion_queue):
        forecasting_job_ids = (
            [job.id for job in forecasting_jobs]
            if forecasting_jobs is not None
            else None
        )
        try:
            job = ingestion_queue.enqueue(
                add_beliefs_to_db_and_enqueue_forecasting_jobs,
                sensor_id=sensor_id,
                user_id=user_id,
                sensor_data=sensor_data,
                uploaded_files=uploaded_files,
                upload_data=upload_data,
                forecasting_job_ids=forecasting_job_ids,
                save_changed_beliefs_only=save_changed_beliefs_only,
                meta={"sensor_id": sensor_id},
                ttl=current_app.config.get(
                    "FLEXMEASURES_JOB_TTL", timedelta(-1)
                ).total_seconds(),
                # No need to keep ingestion results for the FLEXMEASURES_PLANNING_TTL
                result_ttl=int(
                    current_app.config.get(
                        "FLEXMEASURES_JOB_TTL", timedelta(-1)
                    ).total_seconds()
                ),
            )
        except RedisConnectionError as error:
            current_app.logger.warning(
                "Unable to enqueue ingestion job in Redis queue %s: %s. Processing synchronously instead.",
                getattr(ingestion_queue, "name", "<unknown>"),
                error,
            )
        else:
            # Index the job under its sensor, so the status page of the sensor's asset lists it.
            # The job is queued already, so failing to index it only hides it from that page.
            # Any Redis error counts, also one after the connection check, such as a failing write of the index.
            try:
                current_app.job_map.add(
                    sensor_id,
                    job.id,
                    queue="ingestion",
                    asset_or_sensor_type="sensor",
                )
            except (NoRedisConfigured, RedisError) as error:
                current_app.logger.warning(
                    "Unable to index ingestion job %s under sensor %s: %r.",
                    job.id,
                    sensor_id,
                    error,
                )
            return request_accepted_for_processing(
                job.id,
                "Sensor data has been accepted for processing.",
            )
    else:
        current_app.logger.warning(
            "No workers connected to the ingestion queue. Processing sensor data directly."
        )

    try:
        status = add_beliefs_to_db_and_enqueue_forecasting_jobs(
            sensor_id=sensor_id,
            user_id=user_id,
            sensor_data=sensor_data,
            uploaded_files=uploaded_files,
            upload_data=upload_data,
            forecasting_jobs=forecasting_jobs,
            save_changed_beliefs_only=save_changed_beliefs_only,
        )
    except ValidationError as error:
        # The data itself is only validated here, after the request was: answer as if the request was refused.
        location = (
            "combined_sensor_data_description"
            if uploaded_files is None
            else "combined_sensor_data_upload"
        )
        raise FMValidationError({location: error.normalized_messages()}) from error

    if status == SAVE_TO_DB_SUCCESS:
        return request_processed()
    elif status in (
        SAVE_TO_DB_SUCCESS_WITH_UNCHANGED_BELIEFS_SKIPPED,
        SAVE_TO_DB_SUCCESS_BUT_NOTHING_NEW,
    ):
        return already_received_and_successfully_processed()
    return invalid_replacement()


def catch_timed_belief_replacements(error: IntegrityError):
    """Catch IntegrityErrors due to a UniqueViolation on the TimedBelief primary key.

    Return a more informative message.
    """
    if is_belief_replacement(error):
        # Some beliefs represented replacements, which was forbidden
        return invalid_replacement()

    # Forward to our generic error handler
    return error_handling_router(error)


def handle_belief_replacement_not_allowed(error: BeliefReplacementNotAllowed):
    """Answer a refused replacement with the INVALID_REPLACEMENT response."""
    return invalid_replacement()


ANNOTATION_END_CHANGE_NOT_ALLOWED_MESSAGE = (
    "Changing the end of an existing annotation is not allowed on this server."
)
ANNOTATION_END_CHANGE_CONFLICT_REMEDY = (
    "To give this item its own end, post it with a distinct content, for example including the asset name. "
    "A host can allow changing ends with FLEXMEASURES_ALLOW_DATA_OVERWRITE."
)
ANNOTATION_END_CHANGE_FORBIDDEN_MESSAGE = "The end of this annotation cannot change, as it would also change where you may not annotate."
ANNOTATION_END_CHANGE_FORBIDDEN_REMEDY = "To give the items you may annotate their own end, post it to them with a distinct content, for example including the asset name."


def _items_annotated_with(annotation, except_for) -> list:
    """List the sensors, assets and accounts the annotation is linked to, except the given one."""
    items = [
        *annotation.sensors.all(),
        *annotation.assets.all(),
        *annotation.accounts.all(),
    ]
    return [
        item
        for item in items
        if not (type(item) is type(except_for) and item.id == except_for.id)
    ]


def _has_access(item, permission: str) -> bool:
    try:
        check_access(item, permission)
    except (Forbidden, Unauthorized):
        return False
    return True


def _where_also_shown(items: list, suffix: str = "") -> str:
    """Say where else the annotation is shown, naming only the items the current user can read.

    The others are only mentioned as "elsewhere", without their ids, kinds or count.
    """
    names = {Sensor: "sensor", GenericAsset: "asset", Account: "account"}
    readable = [
        f"{names[type(item)]} {item.id}" for item in items if _has_access(item, "read")
    ]
    if not readable:
        return f"This annotation is also shown elsewhere{suffix}."
    places = ", ".join(readable)
    if len(readable) < len(items):
        places += ", and elsewhere"
    return f"This annotation is also shown on {places}{suffix}."


def refuse_annotation_end_change(annotation, annotated) -> ResponseTuple | None:
    """Refuse changing the end of an existing annotation, unless this server and user may change it everywhere it is shown.

    Call this after get_or_create_annotation found an existing annotation, and before committing.
    With FLEXMEASURES_ALLOW_DATA_OVERWRITE off, any end change is refused with 409.
    With it on, an end change needs annotate-permission on every sensor, asset and account the annotation is linked to, or it is refused with 403.
    The caller should roll back the session when a response is returned, so that nothing changes.

    :param annotation:  the existing annotation, with its end possibly set to a new value.
    :param annotated:   the sensor, asset or account the annotation is being posted to.
    :returns:           a refusal response, or None if the end did not change or may change.
    """
    end_history = sa_inspect(annotation).attrs.end.history
    if not end_history.has_changes():
        return None
    elsewhere = _items_annotated_with(annotation, except_for=annotated)
    if not current_app.config.get("FLEXMEASURES_ALLOW_DATA_OVERWRITE", False):
        message = ANNOTATION_END_CHANGE_NOT_ALLOWED_MESSAGE
        if elsewhere:
            message += " " + _where_also_shown(elsewhere)
        message += " " + ANNOTATION_END_CHANGE_CONFLICT_REMEDY
        return conflicting_annotation(message)
    blocking = [item for item in elsewhere if not _has_access(item, "annotate")]
    if blocking:
        message = " ".join(
            [
                ANNOTATION_END_CHANGE_FORBIDDEN_MESSAGE,
                _where_also_shown(blocking, suffix=", where you may not annotate"),
                ANNOTATION_END_CHANGE_FORBIDDEN_REMEDY,
            ]
        )
        return invalid_sender(message=message)
    return None


def get_accessible_accounts() -> list[Account]:
    accounts = []
    for _account in db.session.scalars(select(Account)).all():
        try:
            check_access(_account, "read")
            accounts.append(_account)
        except (Forbidden, Unauthorized):
            pass

    return accounts


def convert_asset_json_fields(asset_kwargs):
    """
    Convert string fields in asset_kwargs to JSON where needed.
    """
    if "attributes" in asset_kwargs and isinstance(asset_kwargs["attributes"], str):
        asset_kwargs["attributes"] = json.loads(asset_kwargs["attributes"])
    if "sensors_to_show" in asset_kwargs and isinstance(
        asset_kwargs["sensors_to_show"], str
    ):
        asset_kwargs["sensors_to_show"] = json.loads(asset_kwargs["sensors_to_show"])
    if "flex_context" in asset_kwargs and isinstance(asset_kwargs["flex_context"], str):
        asset_kwargs["flex_context"] = json.loads(asset_kwargs["flex_context"])
    if "flex_model" in asset_kwargs and isinstance(asset_kwargs["flex_model"], str):
        asset_kwargs["flex_model"] = json.loads(asset_kwargs["flex_model"])
    if "sensors_to_show_as_kpis" in asset_kwargs and isinstance(
        asset_kwargs["sensors_to_show_as_kpis"], str
    ):
        asset_kwargs["sensors_to_show_as_kpis"] = json.loads(
            asset_kwargs["sensors_to_show_as_kpis"]
        )
    return asset_kwargs


def _remove_template_copy_guidance(description: str | None) -> str | None:
    """Strip template-specific copy instructions from an asset description."""
    if not description:
        return description

    cleaned_description = re.sub(
        rf"\s*{re.escape(TEMPLATE_COPY_GUIDANCE_PREFIX)}(?: asset)?\b.*?(?:\.\s*|$)",
        "",
        description,
        flags=re.IGNORECASE,
    ).strip()
    return cleaned_description or None


def _sanitize_copied_asset_kwargs(asset_kwargs: dict) -> dict:
    """Turn a copied template into a regular asset payload."""
    attributes = asset_kwargs.get("attributes")
    if isinstance(attributes, dict) and "template" in attributes:
        sanitized_attributes: dict = deepcopy(attributes)
        sanitized_attributes.pop("template", None)
        asset_kwargs["attributes"] = sanitized_attributes
        asset_kwargs["description"] = _remove_template_copy_guidance(
            asset_kwargs.get("description")
        )

    return asset_kwargs


def _copy_direct_sensors(
    source_asset: GenericAsset, copied_asset: GenericAsset
) -> dict[int, int]:
    """Copy sensors directly attached to one asset.

    Returns a mapping of original sensor ID → new sensor ID for every sensor copied.
    """
    sensor_id_map: dict[int, int] = {}
    source_sensors = db.session.scalars(
        select(Sensor).filter(Sensor.generic_asset_id == source_asset.id)
    ).all()
    for source_sensor in source_sensors:
        sensor_kwargs = {}
        for column in source_sensor.__table__.columns:
            if column.name in [
                "id",
                "generic_asset_id",
                "knowledge_horizon_fnc",
                "knowledge_horizon_par",
            ]:
                continue
            sensor_kwargs[column.name] = deepcopy(getattr(source_sensor, column.name))

        sensor_kwargs["generic_asset_id"] = copied_asset.id
        # Reconstruct knowledge_horizon tuple with actual function object
        # (stored in DB as function name string, but Sensor constructor expects function object)
        knowledge_horizon_fnc = getattr(
            knowledge_horizons, source_sensor.knowledge_horizon_fnc
        )
        sensor_kwargs["knowledge_horizon"] = (
            knowledge_horizon_fnc,
            deepcopy(source_sensor.knowledge_horizon_par),
        )
        if isinstance(sensor_kwargs.get("attributes"), dict):
            sensor_kwargs["attributes"] = deepcopy(sensor_kwargs["attributes"])
            sensor_kwargs["attributes"].pop("template_role", None)

        new_sensor = Sensor(**sensor_kwargs)
        db.session.add(new_sensor)
        db.session.flush()  # obtain new_sensor.id
        sensor_id_map[source_sensor.id] = new_sensor.id

    return sensor_id_map


# Sentinel returned by _replace_refs to signal that a containing entry
# should be omitted entirely (used when a sensor reference points to a private
# asset that is neither public nor part of the copied subtree).
_REMOVED = object()


def _is_sensor_on_public_asset(sensor_id: int) -> bool:
    """Return True if *sensor_id* belongs to a public asset (account_id is None).

    Unknown sensor IDs are treated as private (returns False) so that stale
    references are also cleaned up during the copy.
    """
    sensor = db.session.get(Sensor, sensor_id)
    if sensor is None:
        return False
    asset = db.session.get(GenericAsset, sensor.generic_asset_id)
    return asset is not None and asset.account_id is None


def _resolve_sensor_id(sensor_id: int, sensor_id_map: dict[int, int]) -> int | object:
    """Resolve a single sensor ID during an asset copy.

    Returns:

    * The new sensor ID if the sensor was copied (*sensor_id* is in *sensor_id_map*).
    * The original sensor ID if the sensor belongs to a public asset.
    * :data:`_REMOVED` sentinel if the sensor is on a private external asset.
    """
    if sensor_id in sensor_id_map:
        return sensor_id_map[sensor_id]
    if _is_sensor_on_public_asset(sensor_id):
        return sensor_id
    return _REMOVED


def _resolve_asset_id(asset_id: int, asset_id_map: dict[int, int]) -> int | object:
    """Resolve the ID of an asset that a group or a plot refers to, by the same rules as :func:`_resolve_sensor_id`."""
    if asset_id in asset_id_map:
        return asset_id_map[asset_id]
    asset = db.session.get(GenericAsset, asset_id)
    if asset is not None and asset.account_id is None:
        return asset_id
    return _REMOVED


def _is_group_sensor_kept(
    group, sensor_id_map: dict[int, int], asset_id_map: dict[int, int]
) -> bool:
    """Whether a group is given by a sensor that was not copied, on an asset that groups may still refer to after the copy."""
    sensor_id = _as_id(group.get("sensor")) if isinstance(group, dict) else None
    if sensor_id is None or sensor_id in sensor_id_map:
        return False
    sensor = db.session.get(Sensor, sensor_id)
    if sensor is None:
        return False
    asset_id = sensor.generic_asset_id
    return asset_id_map.get(asset_id) == asset_id


def _get_kept_asset_ids(
    parent_asset_id: int | None, account_id: int | None
) -> dict[int, int]:
    """Map each asset that groups and plots in a copy placed under the given parent may keep referring to, to itself.

    These are the assets of the site that the copy becomes part of, in the account of the copy.
    A copied device then stays within the limits of the groups it shares with the original, such as a feeder,
    and its graphs keep showing the limits of the site.
    """
    if parent_asset_id is None:
        return {}
    site = db.session.get(GenericAsset, parent_asset_id).find_site_asset()
    return {
        asset.id: asset.id
        for asset in [site, *site.offspring]
        if asset.account_id == account_id
    }


def _replace_group_refs(
    group, sensor_id_map: dict[int, int], asset_id_map: dict[int, int]
):
    """Replace the references in a ``group`` field: one group, or a list of them, each given by asset or by sensor.

    Groups that were not copied are kept if *asset_id_map* maps their asset to itself (see :func:`_get_kept_asset_ids`).

    Returns :data:`_REMOVED` if no group is left, as an empty list of groups is refused.
    """
    if isinstance(group, list):
        groups = [_replace_group_refs(g, sensor_id_map, asset_id_map) for g in group]
        return [g for g in groups if g is not _REMOVED] or _REMOVED
    asset_id = _as_id(group.get("asset")) if isinstance(group, dict) else None
    if asset_id is None:
        if _is_group_sensor_kept(group, sensor_id_map, asset_id_map):
            return group
        return _replace_refs(group, sensor_id_map, asset_id_map)
    resolved = _resolve_asset_id(asset_id, asset_id_map)
    return _REMOVED if resolved is _REMOVED else {**group, "asset": resolved}


def _replace_refs(data, sensor_id_map: dict[int, int], asset_id_map: dict[int, int]):
    """Recursively replace sensor IDs, and the asset IDs of groups and plots, inside a nested JSON structure.

    Handles the reference patterns used in flex_context, flex_model and
    sensors_to_show:

    * ``{"sensor": <id>}``          – single sensor reference
    * ``{"sensors": [<id>, ...]}``  – list of sensor IDs
    * ``{"group": {"asset": <id>}}`` – group given by asset (see :func:`_replace_group_refs`)
    * ``{"asset": <id>, "flex-context": <field>}`` (or ``"flex-model"``) – plot of a flex-config field

    For each sensor ID encountered:

    * If the ID is in *sensor_id_map* (sensor was copied) → replace with the new ID.
    * If the sensor belongs to a **public** asset (``account_id`` is ``None``) →
      keep the original ID as-is (publicly accessible, safe to reference).
    * Otherwise (sensor on a private asset not in the copied subtree) →
      the containing ``{"sensor": id}`` dict is dropped (returns :data:`_REMOVED`)
      and plain integer IDs in ``{"sensors": [...]}`` lists are filtered out.

    The asset of a plot is resolved by the same rules, except that assets in the site that the copy becomes part of are kept.
    """

    if isinstance(data, dict):
        return _replace_refs_in_dict(data, sensor_id_map, asset_id_map)
    if isinstance(data, list):
        # Update the ids in the list with the new ones, except for sensors from public assets, which are kept as is.
        # Entries that refer to a private sensor outside the copied subtree are dropped.
        entries = [
            (
                _resolve_sensor_id(sensor_id, sensor_id_map)
                if isinstance(sensor_id, int)
                else _replace_refs(sensor_id, sensor_id_map, asset_id_map)
            )
            for sensor_id in data
        ]
        return [entry for entry in entries if entry is not _REMOVED]
    return data


def _as_id(value) -> int | None:
    """An id given as an int or as a string of digits (as SensorIdField accepts it), or None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _is_sensor_key(key) -> bool:
    """``sensor``, and keys like the legacy ``consumption-price-sensor`` (as in flexmeasures.auth.loaders)."""
    normalized_key = str(key).replace("_", "-")
    return normalized_key == "sensor" or normalized_key.endswith("-sensor")


def _is_sensors_key(key) -> bool:
    """``sensors``, and keys like ``*-sensors`` (as in flexmeasures.auth.loaders)."""
    normalized_key = str(key).replace("_", "-")
    return normalized_key == "sensors" or normalized_key.endswith("-sensors")


def _get_plotted_asset_id(data: dict) -> int | None:
    """The asset whose flex-context or flex-model a plot in sensors_to_show takes a field from, or None if this is no such plot."""
    if "flex-context" in data or "flex-model" in data:
        return _as_id(data.get("asset"))
    return None


def _replace_refs_in_dict(
    data: dict, sensor_id_map: dict[int, int], asset_id_map: dict[int, int]
):
    """Handle the dict case for :func:`_replace_refs`.

    Sensor ids under ``sensor`` or ``*-sensor`` keys, and in lists under ``sensors`` or ``*-sensors`` keys,
    are resolved whether they are given as ints or as strings of digits.

    A commitment (recognized by its ``baseline``) that loses its group is dropped as a whole,
    as without the ``group`` field it would apply to all devices.
    """
    plotted_asset_id = _get_plotted_asset_id(data)
    if plotted_asset_id is not None:
        resolved_asset_id = _resolve_asset_id(plotted_asset_id, asset_id_map)
        if resolved_asset_id is _REMOVED:
            return _REMOVED
        data = {**data, "asset": resolved_asset_id}
    result: dict = {}
    for key, value in data.items():
        sensor_id = _as_id(value) if _is_sensor_key(key) else None
        if sensor_id is not None:
            resolved = _resolve_sensor_id(sensor_id, sensor_id_map)
            if resolved is _REMOVED:
                if key == "sensor":
                    # Private external sensor: signal parent to drop this entry.
                    return _REMOVED
                continue  # e.g. a legacy "consumption-price-sensor" key: drop just this key
            result[key] = resolved
        elif _is_sensors_key(key) and isinstance(value, list):
            result[key] = _replace_sensors_list(value, sensor_id_map)
        else:
            replace = _replace_group_refs if key == "group" else _replace_refs
            processed = replace(value, sensor_id_map, asset_id_map)
            if key == "group" and processed is _REMOVED and "baseline" in data:
                return _REMOVED
            if processed is not _REMOVED:
                result[key] = processed
            # else: drop this key entirely
    return result


def _replace_sensors_list(value: list, sensor_id_map: dict[int, int]) -> list:
    """Replace/filter integer IDs in a ``{"sensors": [...]}`` list."""
    new_list = []
    for v in value:
        sensor_id = _as_id(v)
        if sensor_id is None:
            new_list.append(v)
            continue
        resolved = _resolve_sensor_id(sensor_id, sensor_id_map)
        if resolved is not _REMOVED:
            new_list.append(resolved)
        # else: private external sensor, skip
    return new_list


def _update_refs_in_subtree(
    asset: GenericAsset, sensor_id_map: dict[int, int], asset_id_map: dict[int, int]
) -> None:
    """Update sensor references, and the assets that groups and plots refer to, in flex_context, flex_model and sensors_to_show
    for the given asset and all its descendants.

    Sensor references that were copied are replaced with their new IDs.
    References to public (account_id = None) sensors are kept unchanged.
    References to private external sensors are removed.
    The same goes for the assets that groups are given by, and those whose flex-config is plotted,
    except that references to the site that the copy becomes part of are kept (for groups, whether given by asset or by sensor).
    """
    if asset.flex_context:
        result = _replace_refs(
            deepcopy(asset.flex_context), sensor_id_map, asset_id_map
        )
        asset.flex_context = result if result is not _REMOVED else {}
    if asset.flex_model:
        result = _replace_refs(deepcopy(asset.flex_model), sensor_id_map, asset_id_map)
        asset.flex_model = result if result is not _REMOVED else {}
    if asset.sensors_to_show:
        result = _replace_refs(
            deepcopy(asset.sensors_to_show), sensor_id_map, asset_id_map
        )
        asset.sensors_to_show = result if result is not _REMOVED else []
    if asset.sensors_to_show_as_kpis:
        result = _replace_refs(
            deepcopy(asset.sensors_to_show_as_kpis), sensor_id_map, asset_id_map
        )
        asset.sensors_to_show_as_kpis = result if result is not _REMOVED else []

    children = db.session.scalars(
        select(GenericAsset).filter(GenericAsset.parent_asset_id == asset.id)
    ).all()
    for child in children:
        _update_refs_in_subtree(child, sensor_id_map, asset_id_map)


def _check_copied_flex_config_references(
    asset: GenericAsset,
    destination_account_id: int | None,
    copied_sensor_ids: set[int],
) -> None:
    """Check the sensors the copied flex-contexts and flex-models refer to, as storing them through the API would (E2).

    Each reference must be to a copied sensor, a sensor in the destination account, or a public sensor
    (any other reference is refused with a ValueError, as the destination account cannot read it).
    The copying user needs create-children access (recording data) on output sensors that were not copied,
    such as a public sensor.
    """
    from flexmeasures.auth.loaders import flex_config_sensor_references
    from flexmeasures.data.services.data_generators import check_sensor_access
    from flexmeasures.cli import is_running as running_as_cli

    for field in ("flex_context", "flex_model"):
        all_sensors, output_sensors = flex_config_sensor_references(
            getattr(asset, field)
        )
        for sensor in all_sensors:
            if sensor.id in copied_sensor_ids:
                continue
            sensor_account_id = sensor.generic_asset.account_id
            if (
                sensor_account_id is not None
                and sensor_account_id != destination_account_id
            ):
                raise ValueError(
                    f"The {field.replace('_', '-')} of asset {asset.id} refers to sensor {sensor.id},"
                    " which the destination account cannot read."
                )
        if not running_as_cli():
            check_sensor_access(
                input_sensors=[],
                output_sensors=[
                    sensor
                    for sensor in output_sensors
                    if sensor.id not in copied_sensor_ids
                ],
            )

    children = db.session.scalars(
        select(GenericAsset).filter(GenericAsset.parent_asset_id == asset.id)
    ).all()
    for child in children:
        _check_copied_flex_config_references(
            child, destination_account_id, copied_sensor_ids
        )


def _copy_asset_subtree(
    source_asset: GenericAsset,
    destination_account_id: int | None,
    destination_parent_asset_id: int | None,
    asset_schema: AssetSchema,
    add_copy_suffix: bool,
) -> tuple[GenericAsset, dict[int, int], dict[int, int]]:
    """Recursively copy one asset and all descendants.

    Returns a tuple of (copied_asset, sensor_id_map, asset_id_map),
    where each map takes every original ID in the entire subtree to the corresponding new ID.
    """
    asset_kwargs = asset_schema.dump(source_asset)

    for key in ["id", "owner", "generic_asset_type", "child_assets", "sensors"]:
        asset_kwargs.pop(key, None)

    if add_copy_suffix:
        asset_kwargs["name"] = _determine_copy_name(
            source_name=asset_kwargs["name"],
            destination_account_id=destination_account_id,
            destination_parent_asset_id=destination_parent_asset_id,
        )
    asset_kwargs["account_id"] = destination_account_id
    asset_kwargs["parent_asset_id"] = destination_parent_asset_id
    # set external_id to None to avoid conflicts with unique constraint on (account_id, external_id)
    asset_kwargs["external_id"] = None
    asset_kwargs = convert_asset_json_fields(asset_kwargs)
    asset_kwargs = _sanitize_copied_asset_kwargs(asset_kwargs)

    copied_asset = GenericAsset(**asset_kwargs)
    db.session.add(copied_asset)
    db.session.flush()

    sensor_id_map = _copy_direct_sensors(source_asset, copied_asset)
    asset_id_map = {source_asset.id: copied_asset.id}

    source_children = db.session.scalars(
        select(GenericAsset)
        .filter(GenericAsset.parent_asset_id == source_asset.id)
        .order_by(GenericAsset.id)
    ).all()
    for source_child in source_children:
        _, child_sensor_map, child_asset_map = _copy_asset_subtree(
            source_asset=source_child,
            destination_account_id=destination_account_id,
            destination_parent_asset_id=copied_asset.id,
            asset_schema=asset_schema,
            add_copy_suffix=False,
        )
        sensor_id_map.update(child_sensor_map)
        asset_id_map.update(child_asset_map)

    return copied_asset, sensor_id_map, asset_id_map


def _determine_copy_name(
    source_name: str,
    destination_account_id: int | None,
    destination_parent_asset_id: int | None,
) -> str:
    """Return the next available copy name for the destination context.

    Examples: ``Home (Copy)``, ``Home (Copy 2)``, ``Home (Copy 3)``.
    """
    if destination_parent_asset_id is None:
        existing_names = set(
            db.session.scalars(
                select(GenericAsset.name).filter(
                    GenericAsset.parent_asset_id.is_(None),
                    GenericAsset.account_id == destination_account_id,
                )
            ).all()
        )
    else:
        existing_names = set(
            db.session.scalars(
                select(GenericAsset.name).filter(
                    GenericAsset.parent_asset_id == destination_parent_asset_id,
                )
            ).all()
        )

    first_copy_name = f"{source_name} (Copy)"
    if first_copy_name not in existing_names:
        return first_copy_name

    copy_name_pattern = re.compile(
        rf"^{re.escape(source_name)} \(Copy(?: (?P<index>\d+))?\)$"
    )
    max_index = 1
    for existing_name in existing_names:
        match = copy_name_pattern.match(existing_name)
        if not match:
            continue
        index = match.group("index")
        copy_index = int(index) if index is not None else 1
        if copy_index > max_index:
            max_index = copy_index

    return f"{source_name} (Copy {max_index + 1})"


@dataclass(frozen=True)
class AssetCopy:
    """The outcome of copying an asset subtree."""

    asset: GenericAsset
    skipped_automations: list[SkippedAutomation]


def copy_asset(
    asset: GenericAsset,
    account=None,
    parent_asset=None,
    execution_user_id: int | None = None,
) -> AssetCopy:
    """
    Copy an asset subtree to a target account and/or under a target parent asset.

    The copied subtree includes:
    - the selected asset
    - all descendant child assets (recursively)
    - all sensors directly attached to each copied asset
    - all automations on each copied asset, left inactive (see `copy_automations`)

    Resolution rules:

    - If neither ``account`` nor ``parent_asset`` is given, the copy is placed in
      the same account and under the same parent as the original (i.e. a sibling).
    - If ``account`` is given but ``parent_asset`` is not, the copy becomes a
      top-level asset (no parent) in the given account.
    - If ``parent_asset`` is given but ``account`` is not, the copy is placed under
      the given parent and inherits that parent's account.
    - If both are given, the copy belongs to the given account and is placed under
      the given parent. This allows creating a copy that belongs to a different
      account than its parent.

    An automation that cannot be copied safely does not fail the copy:
    it is skipped, and reported in the returned `AssetCopy`.

    :param execution_user_id:   The user the copied automations run as (the user making the copy, if made through the API),
                                whose permissions are checked again before each run. None leaves them without one,
                                as automations created through the CLI are.
    """
    try:
        asset_schema = AssetSchema()

        if account is None and parent_asset is None:
            target_account_id = (
                int(asset.account_id) if asset.account_id is not None else None
            )
            target_parent_asset_id = asset.parent_asset_id
        elif account is not None and parent_asset is None:
            target_account_id = int(account.id)
            target_parent_asset_id = None
        elif account is None and parent_asset is not None:
            target_account_id = (
                int(parent_asset.account_id)
                if parent_asset.account_id is not None
                else None
            )
            target_parent_asset_id = int(parent_asset.id)
        else:
            target_account_id = int(account.id)
            target_parent_asset_id = int(parent_asset.id)

        if target_parent_asset_id is not None and asset_is_in_subtree(
            root_asset_id=asset.id,
            candidate_asset_id=target_parent_asset_id,
        ):
            raise ValueError(
                "Invalid copy target parent: cannot copy an asset to itself or any of its descendants."
            )

        copied_root, sensor_id_map, asset_id_map = _copy_asset_subtree(
            source_asset=asset,
            destination_account_id=target_account_id,
            destination_parent_asset_id=target_parent_asset_id,
            asset_schema=asset_schema,
            add_copy_suffix=True,
        )
        # Always remap: references to private sensors outside the copied subtree are dropped, also without copied sensors
        _update_refs_in_subtree(
            copied_root,
            sensor_id_map,
            {
                **_get_kept_asset_ids(target_parent_asset_id, target_account_id),
                **asset_id_map,
            },
        )
        _check_copied_flex_config_references(
            copied_root, target_account_id, set(sensor_id_map.values())
        )

        skipped_automations = copy_automations(
            asset_id_map=asset_id_map,
            sensor_id_map=sensor_id_map,
            destination_account_id=target_account_id,
            execution_user_id=execution_user_id,
        )

        audit_message = (
            f"Copied asset '{asset.name}': {asset.id} "
            f"to '{copied_root.name}': {copied_root.id}"
        )
        if skipped_automations:
            audit_message += f". Skipped {len(skipped_automations)} automation(s), each recorded on its own."
        AssetAuditLog.add_record(copied_root, audit_message)
        # One record per skipped automation, as an audit event is truncated to 500 characters,
        # and the reasons are the whole point of recording them.
        for skipped in skipped_automations:
            AssetAuditLog.add_record(
                copied_root,
                f"Did not copy automation '{skipped.name}' ({skipped.automation_id})"
                f" of asset {skipped.asset_id}: {skipped.reason}",
            )
        db.session.commit()
        return AssetCopy(asset=copied_root, skipped_automations=skipped_automations)
    except Exception:
        db.session.rollback()
        raise


def json_text_response(json_text: str) -> Response:
    """Send an already serialized JSON string with the media type application/json.

    Flask sends a str returned from a view as text/html,
    so a browser opening the URL directly would render markup found in the JSON (for instance in a sensor name).
    """
    return current_app.response_class(json_text, mimetype="application/json")
