from __future__ import annotations

import json
import time
import hashlib
from datetime import datetime, timedelta
from typing import Any, Callable
from flask import current_app
from sqlalchemy import delete
from werkzeug.exceptions import Forbidden, Unauthorized

from isodate import duration_isoformat as isodate_duration_isoformat
from timely_beliefs import BeliefsDataFrame, NominalDuration
from timely_beliefs.utils import add_resolution
import pandas as pd

from humanize.time import precisedelta
from rq.job import JobStatus

from flexmeasures.data.models.time_series import TimedBelief


import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONPATH

from flexmeasures.data import db
from flexmeasures import Sensor, Account, Asset
from flexmeasures.auth.policy import check_access
from flexmeasures.data.models.audit_log import AssetAuditLog
from flexmeasures.data.models.annotations import SensorAnnotationRelationship
from flexmeasures.data.models.automations import Automation
from flexmeasures.data.models.data_sources import DataSource, DEFAULT_DATASOURCE_TYPES
from flexmeasures.data.models.parsing_utils import parse_source_arg
from flexmeasures.data.models.generic_assets import GenericAsset
from flexmeasures.data.models.planning.devices import INFLEXIBLE_DEVICE_KEYS
from flexmeasures.data.schemas.generic_assets import SensorsToShowSchema
from flexmeasures.data.schemas.reporting import StatusSchema
from flexmeasures.data.schemas.sensors import (
    flex_config_sensor_reference_keys,
    unset_sensor_reference_paths,
)
from flexmeasures.data.queries.utils import event_end
from flexmeasures.utils.time_utils import duration_isoformat, server_now, typical_length
from flexmeasures.data.services.utils import failed_job_reason

# Source types from which we expect data about future events.
FUTURE_DATA_SOURCE_TYPES = ("scheduler", "forecaster")

_REMOVE = object()


def _is_reference_to(value: Any, sensor_id: int) -> bool:
    """Whether a value is a sensor reference to the given sensor, possibly with source filters, a default, bounds or a share (in a group)."""
    return (
        isinstance(value, dict)
        and value.get("sensor") == sensor_id
        and set(value.keys()) <= flex_config_sensor_reference_keys()
    )


def _prune_flex_config_sensor_refs(
    value: dict[str, Any] | list[Any] | int | str | None, sensor_id: int
) -> tuple[dict[str, Any] | list[Any] | int | str | None | object, bool]:
    """Recursively unset or remove sensor references from nested flex_model/flex_context JSON structures.

    This function handles deeply nested JSON objects and lists from flex_model and flex_context
    JSONB columns. It scans for sensor references in three forms:
    - Direct objects: {"sensor": sensor_id_to_remove}, optionally with source filters, a default or bounds.
      Their sensor is unset ({"sensor": None, ...}), so that the rest is still in place when a new sensor is picked.
      A reference with nothing besides its sensor is removed.
    - Objects in lists (e.g. entries of "inflexible-consumption"/"inflexible-production" lists):
      these are removed, as a list entry without a sensor has nothing to read.
    - Lists: [sensor_id_to_remove, ...] in "inflexible-device-sensors" keys

    Args:
        value: A JSON-like value (dict, list, int, str, None) from flex_model/flex_context.
               Can be arbitrarily nested.
        sensor_id: The ID of the sensor to remove references to.

    Returns:
        A tuple (pruned_value, changed):
        - pruned_value: The value with sensor references unset or removed. Can be:
            - `_REMOVE` (sentinel object): Remove this entire entry from parent
            - A pruned dict/list/scalar: The value with refs unset or removed
        - changed (bool): True if any references were actually unset or removed.

    Example:
        >>> value = {"soc-max": {"sensor": 42}, "soc-min": {"sensor": 42, "default": "1 kWh"}, "limit": "10 kW"}
        >>> pruned, did_change = _prune_flex_config_sensor_refs(value, sensor_id=42)
        >>> pruned
        {'soc-min': {'sensor': None, 'default': '1 kWh'}, 'limit': '10 kW'}
        >>> did_change
        True
    """
    if isinstance(value, dict):
        if _is_reference_to(value, sensor_id):
            if set(value.keys()) == {"sensor"}:
                return _REMOVE, True
            return {**value, "sensor": None}, True

        changed = False
        pruned_dict: dict[str, Any] = {}
        for k, v in value.items():
            if k == "inflexible-device-sensors" and isinstance(v, list):
                new_list = [entry for entry in v if entry != sensor_id]
                if len(new_list) != len(v):
                    changed = True
                pruned_dict[k] = new_list
                continue

            new_v, was_changed = _prune_flex_config_sensor_refs(v, sensor_id)
            changed = changed or was_changed
            if new_v is _REMOVE or (k == "group" and was_changed and new_v == []):
                # a device that is left without groups has no `group` field
                changed = True
                continue
            pruned_dict[k] = new_v
        return pruned_dict, changed

    if isinstance(value, list):
        changed = False
        pruned_list: list[Any] = []
        for item in value:
            if _is_reference_to(item, sensor_id):
                changed = True
                continue
            new_item, was_changed = _prune_flex_config_sensor_refs(item, sensor_id)
            changed = changed or was_changed
            if new_item is _REMOVE:
                changed = True
                continue
            pruned_list.append(new_item)
        return pruned_list, changed

    return value, False


def _prune_sensors_to_show_refs(
    value: list[Any] | None, sensor_id: int
) -> tuple[list[Any] | None, bool]:
    """Remove sensor references from sensors_to_show JSON list.

    This function handles sensors_to_show lists which support multiple entry formats:
    - Bare sensor IDs: [42, 43, ...]
    - Grouped sensor IDs: [42, [43, 44], ...] (nested lists)
    - Dict entries: [{"sensor": 42, ...}, ...] (delegated to _prune_sensors_to_show_entry)

    Args:
        value: The sensors_to_show JSON list (or None). Each entry can be an int, list of ints, or dict.
        sensor_id: The ID of the sensor to remove references to.

    Returns:
        A tuple (pruned_list, changed):
        - pruned_list: The list with sensor references removed (or empty lists filtered out).
                       Returns None/value unchanged if input is not a list.
        - changed (bool): True if any references were actually removed.

    Example:
        >>> value = [42, [43, 42], {"sensor": 42}]
        >>> pruned, did_change = _prune_sensors_to_show_refs(value, sensor_id=42)
        >>> pruned
        [[43]]
        >>> did_change
        True
    """
    if not isinstance(value, list):
        return value, False

    changed = False
    cleaned: list[Any] = []

    for entry in value:
        if isinstance(entry, int):
            if entry == sensor_id:
                changed = True
                continue
            cleaned.append(entry)
            continue

        if isinstance(entry, list):
            new_group = [sid for sid in entry if sid != sensor_id]
            if len(new_group) != len(entry):
                changed = True
            if new_group:
                cleaned.append(new_group)
            else:
                changed = True
            continue

        if isinstance(entry, dict):
            pruned_entry, entry_changed = _prune_sensors_to_show_entry(entry, sensor_id)
            changed = changed or entry_changed
            if pruned_entry is _REMOVE:
                continue
            cleaned.append(pruned_entry)
            continue

        cleaned.append(entry)

    return cleaned, changed


def _prune_sensors_to_show_entry(
    entry: dict[str, Any], sensor_id: int
) -> tuple[dict[str, Any] | object, bool]:
    """Remove sensor references from a single sensors_to_show dict entry.

    Handles three field types within a dict entry:
    - "sensor": Direct sensor ID reference → remove if matches
    - "sensors": List of sensor IDs → filter out matching IDs
    - "plots": List of plot dicts, each may contain "sensor" or "sensors" → recurse

    Args:
        entry: A dict from the sensors_to_show list (e.g., {"sensor": 42, "title": "..."}).
        sensor_id: The ID of the sensor to remove references to.

    Returns:
        A tuple (pruned_entry, changed):
        - pruned_entry: Can be:
            - `_REMOVE`: Remove this entire entry from parent list
            - Modified entry dict: The entry with refs removed
        - changed (bool): True if any references were removed.

    Example:
        >>> entry = {"sensor": 42, "title": "Power"}
        >>> pruned, did_change = _prune_sensors_to_show_entry(entry, sensor_id=42)
        >>> pruned is _REMOVE
        True
    """
    if "sensor" in entry:
        if entry.get("sensor") == sensor_id:
            return _REMOVE, True
        return entry, False

    if "sensors" in entry and isinstance(entry["sensors"], list):
        new_sensors = [sid for sid in entry["sensors"] if sid != sensor_id]
        changed = len(new_sensors) != len(entry["sensors"])
        if not new_sensors:
            return _REMOVE, True
        copied = dict(entry)
        copied["sensors"] = new_sensors
        return copied, changed

    if "plots" in entry and isinstance(entry["plots"], list):
        changed = False
        new_plots: list[Any] = []
        for plot in entry["plots"]:
            if not isinstance(plot, dict):
                new_plots.append(plot)
                continue
            if plot.get("sensor") == sensor_id:
                changed = True
                continue
            if "sensors" in plot and isinstance(plot["sensors"], list):
                new_sensors = [sid for sid in plot["sensors"] if sid != sensor_id]
                if len(new_sensors) != len(plot["sensors"]):
                    changed = True
                if not new_sensors:
                    changed = True
                    continue
                copied_plot = dict(plot)
                copied_plot["sensors"] = new_sensors
                new_plots.append(copied_plot)
            else:
                new_plots.append(plot)

        if not new_plots:
            return _REMOVE, True
        copied = dict(entry)
        copied["plots"] = new_plots
        return copied, changed

    return entry, False


def _prune_sensors_to_show_as_kpis_refs(
    value: list[Any] | None, sensor_id: int
) -> tuple[list[Any] | None, bool]:
    """Remove sensor references from sensors_to_show_as_kpis JSON list.

    This function handles sensors_to_show_as_kpis lists which support:
    - Bare sensor IDs: [42, 43, ...]
    - Dict entries: [{"sensor": 42, "title": "...", "function": "sum"}, ...]

    Args:
        value: The sensors_to_show_as_kpis JSON list (or None). Each entry is an int or dict.
        sensor_id: The ID of the sensor to remove references to.

    Returns:
        A tuple (pruned_list, changed):
        - pruned_list: The list with sensor references removed.
                       Returns None/value unchanged if input is not a list.
        - changed (bool): True if any references were actually removed.

    Example:
        >>> value = [42, {"sensor": 42, "title": "Temp KPI", "function": "sum"}]
        >>> pruned, did_change = _prune_sensors_to_show_as_kpis_refs(value, sensor_id=42)
        >>> pruned
        []
        >>> did_change
        True
    """
    if not isinstance(value, list):
        return value, False

    changed = False
    cleaned: list[Any] = []
    for entry in value:
        if isinstance(entry, int) and entry == sensor_id:
            changed = True
            continue
        if isinstance(entry, dict) and entry.get("sensor") == sensor_id:
            changed = True
            continue
        cleaned.append(entry)

    return cleaned, changed


def cleanup_sensor_references_in_assets(
    sensor_id: int, sensor_name: str | None = None
) -> int:
    """Remove references to a sensor in JSONB config fields across assets.

    Returns the number of updated assets.
    """

    vars_json = sa.func.jsonb_build_object("sid", sensor_id)
    candidates = db.session.scalars(
        sa.select(GenericAsset).where(
            sa.or_(
                sa.func.jsonb_path_exists(
                    GenericAsset.flex_model,
                    sa.cast("$.**.sensor ? (@ == $sid)", JSONPATH),
                    vars_json,
                ),
                # Also matches {"sensor": id} entries nested in lists, e.g. of the
                # "inflexible-consumption"/"inflexible-production" keys (lax-mode
                # jsonpath auto-unwraps arrays at every level of the $.** wildcard).
                sa.func.jsonb_path_exists(
                    GenericAsset.flex_context,
                    sa.cast("$.**.sensor ? (@ == $sid)", JSONPATH),
                    vars_json,
                ),
                sa.func.jsonb_path_exists(
                    GenericAsset.flex_context,
                    sa.cast('$."inflexible-device-sensors"[*] ? (@ == $sid)', JSONPATH),
                    vars_json,
                ),
                sa.func.jsonb_path_exists(
                    GenericAsset.sensors_to_show,
                    sa.cast("$.**.sensor ? (@ == $sid)", JSONPATH),
                    vars_json,
                ),
                sa.func.jsonb_path_exists(
                    GenericAsset.sensors_to_show,
                    sa.cast("$.**.sensors[*] ? (@ == $sid)", JSONPATH),
                    vars_json,
                ),
                sa.func.jsonb_path_exists(
                    GenericAsset.sensors_to_show,
                    sa.cast("$[*] ? (@ == $sid)", JSONPATH),
                    vars_json,
                ),
                sa.func.jsonb_path_exists(
                    GenericAsset.sensors_to_show_as_kpis,
                    sa.cast("$.**.sensor ? (@ == $sid)", JSONPATH),
                    vars_json,
                ),
            )
        )
    ).all()

    changed_assets = 0
    for asset in candidates:
        flex_model, flex_model_was_updated = _prune_flex_config_sensor_refs(
            asset.flex_model, sensor_id
        )
        flex_context, flex_context_was_updated = _prune_flex_config_sensor_refs(
            asset.flex_context, sensor_id
        )
        sensors_to_show, sensors_to_show_was_updated = _prune_sensors_to_show_refs(
            asset.sensors_to_show, sensor_id
        )
        sensors_to_show_as_kpis, sensors_to_show_as_kpis_was_updated = (
            _prune_sensors_to_show_as_kpis_refs(
                asset.sensors_to_show_as_kpis, sensor_id
            )
        )

        changed = any(
            (
                flex_model_was_updated,
                flex_context_was_updated,
                sensors_to_show_was_updated,
                sensors_to_show_as_kpis_was_updated,
            )
        )
        if not changed:
            continue

        changed_field_events = (
            (flex_model_was_updated, "flex-model"),
            (flex_context_was_updated, "flex-context"),
            (sensors_to_show_was_updated, "sensors-to-show"),
            (sensors_to_show_as_kpis_was_updated, "sensors-to-show-as-kpis"),
        )
        for field_changed, field_name in changed_field_events:
            if not field_changed:
                continue
            sensor_label = (
                f"'{sensor_name}': {sensor_id}" if sensor_name else str(sensor_id)
            )
            AssetAuditLog.add_record(
                asset,
                f"Removed sensor reference {sensor_label} from {field_name} (because sensor has been deleted).",
            )

        asset.flex_model = flex_model
        asset.flex_context = flex_context
        asset.sensors_to_show = sensors_to_show
        asset.sensors_to_show_as_kpis = sensors_to_show_as_kpis
        db.session.add(asset)
        changed_assets += 1

    return changed_assets


def flex_config_fields_left_without_sensor(
    sensor_id: int,
) -> list[tuple[GenericAsset, str, list[str]]]:
    """Which flex-config fields deleting a sensor would leave without a sensor, so that the user can be told before and after deleting it.

    These are the references that keep a default, bounds or source filters,
    and so stay in place with their sensor unset.
    References that hold only the sensor are removed instead, and need no new sensor.
    The deletion itself is simulated in memory, so that what is reported is what deleting the sensor does.

    :returns: For each asset and flex-config ("flex-context" or "flex-model") that has such fields, their paths.
    """
    vars_json = sa.func.jsonb_build_object("sid", sensor_id)
    sensor_path = sa.cast("$.**.sensor ? (@ == $sid)", JSONPATH)
    candidates = db.session.scalars(
        sa.select(GenericAsset)
        .where(
            sa.or_(
                sa.func.jsonb_path_exists(
                    GenericAsset.flex_context, sensor_path, vars_json
                ),
                sa.func.jsonb_path_exists(
                    GenericAsset.flex_model, sensor_path, vars_json
                ),
            )
        )
        .order_by(GenericAsset.id)
    ).all()

    found = []
    for asset in candidates:
        for config_name, config in (
            ("flex-context", asset.flex_context),
            ("flex-model", asset.flex_model),
        ):
            pruned, _ = _prune_flex_config_sensor_refs(config, sensor_id)
            already_unset = set(unset_sensor_reference_paths(config))
            paths = [
                path
                for path in unset_sensor_reference_paths(pruned)
                if path not in already_unset
            ]
            if paths:
                found.append((asset, config_name, paths))
    return found


def get_sensors(
    account: Account | list[Account] | None,
    include_public_assets: bool = False,
    sensor_id_allowlist: list[int] | None = None,
    sensor_name_allowlist: list[str] | None = None,
) -> list[Sensor]:
    """Return a list of Sensor objects that belong to the given account, and/or public sensors.

    :param account:                 select only sensors from this account (or list of accounts)
    :param include_public_assets:   if True, include sensors that belong to a public asset
    :param sensor_id_allowlist:     optionally, allow only sensors whose id is in this list
    :param sensor_name_allowlist:   optionally, allow only sensors whose name is in this list
    """
    sensor_query = sa.select(Sensor)
    if isinstance(account, list):
        accounts = account
    else:
        accounts: list = [account] if account else []
    account_ids: list = [acc.id for acc in accounts]

    sensor_query = sensor_query.join(
        GenericAsset, GenericAsset.id == Sensor.generic_asset_id
    ).filter(Sensor.generic_asset_id == GenericAsset.id)
    if include_public_assets:
        sensor_query = sensor_query.filter(
            sa.or_(
                GenericAsset.account_id.in_(account_ids),
                GenericAsset.account_id.is_(None),
            )
        )
    else:
        sensor_query = sensor_query.filter(GenericAsset.account_id.in_(account_ids))
    if sensor_id_allowlist:
        sensor_query = sensor_query.filter(Sensor.id.in_(sensor_id_allowlist))
    if sensor_name_allowlist:
        sensor_query = sensor_query.filter(Sensor.name.in_(sensor_name_allowlist))

    return db.session.scalars(sensor_query).all()


def _sensor_sources_by_type(
    sensor: Sensor, staleness_search: dict
) -> dict[str, list[DataSource]]:
    """Group the sensor's data sources by source type, honouring the source filters of the staleness search.

    Reading which sources ever recorded for this sensor is a lookup in the ``sensor_data_source`` summary,
    so it costs a handful of rows rather than a scan of the beliefs table.
    Every source type that recorded here is considered, not just the default ones, since a status is reported for each of them.

    The summary is a superset (see :class:`~flexmeasures.data.models.data_sources.SensorDataSource`),
    so a source may be listed whose beliefs have since been deleted.
    That only costs a belief query returning nothing; no source that has data can be missing.
    """
    sources = sensor.search_data_sources(
        exclude_source_types=staleness_search.get("exclude_source_types"),
    )
    requested_sources = parse_source_arg(staleness_search.get("source"))
    if requested_sources is not None:
        requested_source_ids = {source.id for source in requested_sources}
        sources = [source for source in sources if source.id in requested_source_ids]

    sources_by_type: dict[str, list[DataSource]] = {}
    for source in sources:
        sources_by_type.setdefault(source.type, []).append(source)
    return sources_by_type


def _get_sensor_bdfs_by_source_type(
    sensor: Sensor,
    staleness_search: dict,
    sources_by_type: dict[str, list[DataSource]] | None = None,
) -> dict[str, BeliefsDataFrame] | None:
    """Get latest event, split by source type for a given sensor with given search parameters.
    We look for the source types that recorded on this sensor, so that a sensor recorded by a source type we do not know about,
    such as data added from the CLI or by a plugin, is still reported on.

    Each type is searched for by naming its sources explicitly, rather than by filtering on the type of the source.
    A type filter cannot be served by an index on the beliefs table,
    so the "most recent belief" query would walk the sensor's events from the newest backwards,
    rechecking the type of each belief's source until it found a match;
    it would read every belief the sensor has whenever this type recorded none of them.
    Naming the sources instead lets the primary key answer the query directly,
    and lets a type with no sources at all be skipped without a query.
    A caller that already looked the sensor's sources up (see `_sensor_sources_by_type`) can pass them as `sources_by_type`.
    """
    if sources_by_type is None:
        sources_by_type = _sensor_sources_by_type(sensor, staleness_search)

    # Report the default types in their usual order, and any other type that recorded here after them.
    source_types = [
        source_type
        for source_type in DEFAULT_DATASOURCE_TYPES
        if source_type in sources_by_type
    ]
    source_types += sorted(set(sources_by_type) - set(DEFAULT_DATASOURCE_TYPES))

    # The source filters are already applied by the source lookup above,
    # so passing them on as well would only re-apply them.
    belief_search = {
        key: value
        for key, value in staleness_search.items()
        if key not in ("source", "exclude_source_types")
    }

    bdfs_by_source = dict()
    for source_type in source_types:
        sources = sources_by_type[source_type]
        bdf = TimedBelief.search(
            sensors=sensor,
            most_recent_only=True,
            source=sources,
            **belief_search,
        )
        if not bdf.empty:
            bdfs_by_source[source_type] = bdf
    return None if not bdfs_by_source else bdfs_by_source


def get_staleness_start_times(
    sensor: Sensor,
    staleness_search: dict,
    now: datetime,
    sources_by_type: dict[str, list[DataSource]] | None = None,
) -> dict[str, timedelta] | None:
    """Get staleness start times for a given sensor by source.
    Also add whether there has any relevant data (for forecasters and schedulers this is future data).
    For scheduler and forecaster sources staleness start is latest event start time.

    For other sources staleness start is the knowledge time of the sensor's most recent event.
    This knowledge time represents when you could have known about the event
    (specifically, when you could have formed an ex-post belief about it).
    """
    staleness_bdfs = _get_sensor_bdfs_by_source_type(
        sensor=sensor,
        staleness_search=staleness_search,
        sources_by_type=sources_by_type,
    )
    if staleness_bdfs is None:
        return None

    start_times = dict()
    for source_type, bdf in staleness_bdfs.items():
        time_column = "knowledge_times"
        source_type = str(source_type)
        has_relevant_data = True
        if source_type in FUTURE_DATA_SOURCE_TYPES:
            # filter to get only future events
            bdf_filtered = bdf[bdf.event_starts > now]
            time_column = "event_starts"
            if bdf_filtered.empty:
                has_relevant_data = False
                bdf_filtered = bdf
            bdf = bdf_filtered
        start_times[source_type] = (
            has_relevant_data,
            getattr(bdf, time_column)[-1] if not bdf.empty else None,
        )

    return start_times


def get_stalenesses(
    sensor: Sensor,
    staleness_search: dict,
    now: datetime,
    sources_by_type: dict[str, list[DataSource]] | None = None,
) -> dict[str, timedelta] | None:
    """Get the staleness of the sensor split by source.

    The staleness is defined relative to the knowledge time of the most recent event, rather than to its belief time.
    Basically, that means that we don't really care when the data arrived,
    as long as the available data is about what we should be able to know by now.

    :param sensor:              The sensor to compute the staleness for.
    :param staleness_search:    Deserialized keyword arguments to `TimedBelief.search`.
    :param now:                 Datetime representing now, used both to mask future beliefs,
                                and to measures staleness against.
    :param sources_by_type:     The sensor's sources per source type, if already looked up (see `_sensor_sources_by_type`).
    """

    # Mask beliefs before now
    staleness_search = staleness_search.copy()  # no inplace operations
    staleness_search["beliefs_before"] = min(
        now, staleness_search.get("beliefs_before", now)
    )

    staleness_start_times = get_staleness_start_times(
        sensor=sensor,
        staleness_search=staleness_search,
        now=now,
        sources_by_type=sources_by_type,
    )
    if staleness_start_times is None:
        return None

    stalenesses = dict()
    for source_type, (has_relevant_data, start_time) in staleness_start_times.items():
        stalenesses[str(source_type)] = (
            has_relevant_data,
            None if start_time is None else now - start_time,
        )

    return stalenesses


def get_missing_members(
    sensor: Sensor,
    staleness_search: dict,
    now: datetime,
    max_staleness: timedelta,
    source_type: str = "reporter",
    sources_by_type: dict[str, list[DataSource]] | None = None,
) -> list[Sensor]:
    """Return the sensors that the most recent settled aggregate on the given sensor had to leave out, if any.

    An `AggregatorReporter` records an event that some members of its group did not report under a data source naming them (see `DataSource.missing_members`).
    Whether the most recent aggregate is such a partial one says something about the current state of the group,
    so it belongs on the status page rather than in a log.
    Only an aggregate at least `max_staleness` old is judged, which is when the sensor's data would count as stale,
    and only once the member with the coarsest resolution had the chance to report on it.
    A member that reports a little later than the report runs leaves the newest events partial every time, and the next run completes them,
    so judging the newest event would flag such a group all the time.
    A sensor that no report ever recorded partially on costs only the lookup of its sources, which the summary of sources per sensor answers.
    Only the sources of the given type are judged, as the status is reported per source type,
    and a report may be saved under a source of another type than 'reporter' (see `AggregatorReporter.source_type`).
    A caller judging several source types can pass the sensor's `sources_by_type`, so they are looked up once rather than once per type.
    """
    if sources_by_type is None:
        sources_by_type = _sensor_sources_by_type(sensor, staleness_search)
    sources = sources_by_type.get(source_type, [])
    partial = [source for source in sources if source.missing_members]
    if not partial:
        return []
    belief_search = {
        key: value
        for key, value in staleness_search.items()
        if key not in ("source", "exclude_source_types")
    }
    belief_search["beliefs_before"] = min(now, belief_search.get("beliefs_before", now))
    # A member recording at a coarser resolution reports on an event only once its own, longer event is over,
    # so the aggregate is judged only once its slowest member had the chance to report on it, too.
    # The sensor's own resolution is the least margin, since `event_ends_before` only bounds when events start.
    members = [
        db.session.get(Sensor, sensor_id)
        for sensor_id in {i for source in partial for i in source.missing_members}
    ]
    margin = max(
        [sensor.event_resolution]
        + [member.event_resolution for member in members if member is not None],
        key=typical_length,
    )
    settled = now - max_staleness - margin
    belief_search["event_ends_before"] = min(
        settled, belief_search.get("event_ends_before", settled)
    )
    latest = TimedBelief.search(
        sensors=sensor,
        most_recent_only=True,
        source=sources,
        **belief_search,
    )
    if latest.empty:
        return []
    # A partial and a complete aggregate of the latest event may share a belief time, which the query above does not choose between,
    # so that event is read again the way any consumer of one belief per event reads it.
    event_start = latest.index.get_level_values("event_start")[-1]
    belief_search.update(
        event_starts_after=event_start,
        event_ends_before=add_resolution(
            event_start, sensor.event_resolution, sensor.timezone
        ),
        one_deterministic_belief_per_event=True,
    )
    bdf = TimedBelief.search(sensors=sensor, source=sources, **belief_search)
    if bdf.empty:
        return []
    source = bdf.index.get_level_values("source")[0]
    missing = [
        db.session.get(Sensor, sensor_id) for sensor_id in source.missing_members
    ]
    return [member for member in missing if member is not None]


def get_status_specs(sensor: Sensor) -> dict:
    """Get status specs from a given sensor."""

    # Check for explicitly defined status specs
    status_specs = sensor.attributes.get("status_specs", dict())
    if status_specs:
        return status_specs

    status_specs["staleness_search"] = {}
    # Consider forecast or schedule data stale if it is less than 12 hours in the future
    status_specs["max_future_staleness"] = "-PT12H"

    # Default to status specs for economical sensors with daily updates
    if sensor.knowledge_horizon_fnc == "x_days_ago_at_y_oclock":
        status_specs["max_staleness"] = "P1D"
        status_specs["staleness_search"] = {}
    else:
        # Default to status specs indicating staleness after knowledge time + 2 sensor resolutions
        status_specs["staleness_search"] = {}
        max_staleness = 2 * typical_length(sensor.event_resolution)
        if isinstance(sensor.event_resolution, NominalDuration):
            # How old data may be is an amount of time, for which the average length of a month will do, rounded up to whole days
            max_staleness = pd.Timedelta(max_staleness).ceil("D").to_pytimedelta()
        status_specs["max_staleness"] = duration_isoformat(max_staleness)
    return status_specs


def get_statuses(
    sensor: Sensor,
    now: datetime,
    status_specs: dict | None = None,
) -> list[dict]:
    """Get the status of the sensor by source type.
    Main part of result here is a stale value, which is True if the sensor is stale, False otherwise.
    Other values are just context information for the stale value.
    For aggregated data, `missing-members` lists the sensors that the most recent settled aggregate had to leave out (see `get_missing_members`),
    and is left out where it left out none, which is the case for most sensors.
    """
    if status_specs is None:
        status_specs = get_status_specs(sensor=sensor)
    status_specs = StatusSchema().load(status_specs)
    max_staleness = status_specs.pop("max_staleness")
    max_future_staleness = status_specs.pop("max_future_staleness")
    staleness_search = status_specs.pop("staleness_search")
    # looked up once, for the stalenesses and for the missing members of every source type
    sources_by_type = _sensor_sources_by_type(sensor, staleness_search)
    stalenesses = get_stalenesses(
        sensor=sensor,
        staleness_search=staleness_search,
        now=now,
        sources_by_type=sources_by_type,
    )

    statuses = list()
    for source_type, (has_relevant_data, staleness) in (
        stalenesses or {None: (True, None)}
    ).items():
        if staleness is None or not has_relevant_data:
            staleness_since = now - staleness if not has_relevant_data else None
            stale = True
            reason = (
                "no data recorded"
                if staleness is None
                else "Found no future data which this source should have"
            )
            staleness = None
        elif staleness <= timedelta(0) and source_type not in FUTURE_DATA_SOURCE_TYPES:
            # The most recent data is about an event we could not even know about yet,
            # so this source is ahead of schedule rather than stale.
            # Only sources that are expected to deliver future data, such as forecasters and schedulers,
            # are held to a minimum lead time (see max_future_staleness).
            staleness_since = now - staleness
            stale = False
            staleness = -staleness
            reason = f"most recent data is {precisedelta(staleness)} in the future, which is more recent than we could expect"
        else:
            max_source_staleness = (
                max_staleness if staleness > timedelta(0) else max_future_staleness
            )
            staleness_since = now - staleness
            stale = staleness > max_source_staleness
            timeline = "old" if staleness > timedelta(0) else "in the future"
            reason_part = ""
            if staleness > timedelta(0):
                reason_part = (
                    "which is not more" if not stale else "but should not be more"
                )
            else:
                reason_part = "which is not less" if not stale else "but should be more"
            staleness = staleness if staleness > timedelta(0) else -staleness
            reason = f"most recent data is {precisedelta(staleness)} {timeline}, {reason_part} than {precisedelta(max_source_staleness)} {timeline}"

        missing_members = get_missing_members(
            sensor,
            staleness_search,
            now,
            max_staleness,
            source_type=source_type,
            sources_by_type=sources_by_type,
        )
        if missing_members:
            # members are often all called "power", so the asset says which device it is
            left_out = ", ".join(
                f"'{member.generic_asset.name}' / {member.name} ({member.id})"
                for member in missing_members
            )
            reason += f"; the most recent aggregate old enough to count as stale leaves out {left_out}, which did not report"

        status = dict(
            staleness=staleness,
            stale=stale,
            staleness_since=staleness_since,
            reason=reason,
            source_type=source_type,
        )
        if missing_members:
            status["missing-members"] = [
                {
                    "id": member.id,
                    "name": member.name,
                    "asset-name": member.generic_asset.name,
                }
                for member in missing_members
            ]
        statuses.append(status)

    return statuses


def _get_sensor_asset_relation(
    asset: Asset,
    sensor: Sensor,
    inflexible_device_sensors: list[Sensor],
    context_sensors: dict[str, Sensor],
) -> str:
    """Get the relation of a sensor to an asset.

    The asset is the one whose status is being reported on, which is not necessarily the asset that the sensor belongs to.
    """
    relations = list()
    if sensor.generic_asset_id == asset.id:
        relations.append("sensor belongs to this asset")
    else:
        relations.append(f"sensor belongs to asset '{sensor.generic_asset.name}'")
    inflexible_device_sensors_ids = {sensor.id for sensor in inflexible_device_sensors}
    if sensor.id in inflexible_device_sensors_ids:
        relations.append("flex context (inflexible device)")
    for field, ctxt_sensor in context_sensors.items():
        if sensor.id == ctxt_sensor.id:
            relations.append(f"flex context ({field})")
    return ";".join(relations)


def _current_user_may_read(sensor: Sensor) -> bool:
    """Whether the logged-in user may read the sensor (always True without a logged-in user, e.g. in the CLI)."""
    from flask import has_request_context
    from flask_login import current_user
    from werkzeug.exceptions import Forbidden, Unauthorized

    from flexmeasures.auth.policy import check_access

    if not has_request_context() or not current_user.is_authenticated:
        return True
    try:
        check_access(sensor, "read")
    except (Forbidden, Unauthorized):
        return False
    return True


def _get_flex_context_sensors(asset: Asset) -> dict[str, Sensor]:
    """The sensors an asset's flex-context refers to, by the field that refers to them.

    A flex-context holds sensor ids, and a sensor can be deleted without those references being cleaned up,
    for instance when it was deleted directly in the database.
    A field whose sensor is gone names no sensor to report on, so it is left out here.
    """
    context_sensors = {}
    for field, value in asset.flex_context.items():
        if not isinstance(value, dict) or field in INFLEXIBLE_DEVICE_KEYS:
            continue
        sensor_id = value.get("sensor")
        if sensor_id is None:
            continue
        sensor = db.session.get(Sensor, sensor_id)
        if sensor is not None:
            context_sensors[field] = sensor
    return context_sensors


def get_asset_sensors_metadata(
    asset: Asset,
    now: datetime = None,
) -> list[dict]:
    """
    Get the metadata of sensors for a given asset and its children.

    :param asset: Asset to get the sensors for.
    :param now: Datetime representing now, used to get the status of the sensors.
    :return: A list of dictionaries, each representing a sensor's metadata.
    """

    if not now:
        now = server_now()

    sensors = []
    sensor_ids = set()
    inflexible_device_sensors = asset.get_inflexible_device_sensors()
    context_sensors = _get_flex_context_sensors(asset)

    # Get sensors to show using the validate_sensors_to_show method
    sensors_to_show = []
    validated_asset_sensors = asset.validate_sensors_to_show(
        suggest_default_sensors=False
    )
    sensors_to_show.extend(SensorsToShowSchema.flatten(validated_asset_sensors))

    sensors_list = [
        *inflexible_device_sensors,
        *context_sensors.values(),
        *sensors_to_show,
    ]

    for sensor in sensors_list:
        if sensor is None or sensor.id in sensor_ids:
            continue
        if sensor.id is not None and sensor.id < 0:
            # Skip fixed-value sensors, the synthetic stand-ins for flex-config quantities.
            # They carry negative IDs, have no row in the database, and therefore no data connectivity to report on.
            continue
        if not _current_user_may_read(sensor):
            # A flex-context may refer to a sensor the user may not see; do not show its name
            continue
        sensor_status = {}
        sensor_status["id"] = sensor.id
        sensor_status["name"] = sensor.name
        sensor_status["asset_name"] = sensor.generic_asset.name
        sensor_ids.add(sensor.id)
        sensors.append(sensor_status)

    return sensors


def serialize_sensor_status_data(
    sensor: Sensor,
    asset: Asset | None = None,
) -> list[dict]:
    """
    Serialize the status of a sensor, in the context of an asset.

    :param sensor: Sensor to get the status of.
    :param asset: Asset whose status page the sensor is reported on, which need not be the asset that the sensor belongs to.
                  It decides the relation that is reported, and defaults to the asset that the sensor belongs to.
    :return: A list of dictionaries, each representing the statuses of the sensor - one status per data source type that stored data on that sensor.
             Each status names the asset the sensor belongs to, in asset_id and asset_name, as that need not be the asset whose status page is being looked at.
    """
    sensor_asset = sensor.generic_asset
    if asset is None:
        asset = sensor_asset
    sensor_statuses = get_statuses(sensor=sensor, now=server_now())
    inflexible_device_sensors = asset.get_inflexible_device_sensors()
    context_sensors = _get_flex_context_sensors(asset)
    sensors = []
    for sensor_status in sensor_statuses:
        sensor_status["id"] = sensor.id
        sensor_status["name"] = sensor.name
        sensor_status["resolution"] = duration_isoformat(sensor.event_resolution)
        sensor_status["staleness"] = (
            isodate_duration_isoformat(sensor_status["staleness"])
            if sensor_status["staleness"] is not None
            else None
        )
        sensor_status["staleness_since"] = (
            sensor_status["staleness_since"].isoformat()
            if sensor_status["staleness_since"] is not None
            else None
        )
        sensor_status["asset_id"] = sensor_asset.id
        sensor_status["asset_name"] = sensor_asset.name
        sensor_status["relation"] = _get_sensor_asset_relation(
            asset, sensor, inflexible_device_sensors, context_sensors
        )
        sensors.append(sensor_status)

    return sensors


def _can_read_automation(automation: Automation | None) -> bool:
    """Whether the current user may see an automation's identifying details."""
    if automation is None:
        return False
    try:
        check_access(automation, "read")
    except (Forbidden, Unauthorized):
        return False
    return True


# The queues whose jobs are indexed under an asset or its sensors, and so can be listed on its status page.
ASSET_JOB_QUEUES = ("scheduling", "forecasting", "reporting", "ingestion")


def _asset_job_entries(
    asset: Asset,
    queues: tuple[str, ...] = ASSET_JOB_QUEUES,
) -> list[tuple[str, str, int, str]]:
    """List the job indexes of one asset and of its own sensors.

    Each tuple is (queue, entity type, entity id, entity name), and the asset the jobs happened on is the one passed in.
    Look up their jobs with JobMap.get_many (full jobs) or JobMap.get_enqueued_at_many (IDs and enqueue times).

    :param asset:   Asset to list the job indexes for.
    :param queues:  Queues to list the job indexes of.
    """
    # Jobs indexed under the asset itself: schedules for the asset, and the jobs of automations on it, which can run on any queue.
    entries = [(queue, "asset", asset.id, asset.name) for queue in queues]
    entries.extend(
        (queue, "sensor", sensor.id, sensor.name)
        for sensor in asset.sensors
        for queue in queues
    )
    return entries


def build_asset_jobs_data(
    asset: Asset,
    include_child_assets: bool = True,
    page: int | None = None,
    per_page: int = 10,
    sort_by: str = "enqueued_at",
    sort_dir: str = "desc",
    queue: str | None = None,
) -> list[dict] | tuple[list[dict], int, int]:
    """Get all jobs data for an asset

    :param asset:                Asset to get the jobs for.
    :param include_child_assets: Whether to also include the jobs of the assets below this one, at any depth, so that a site asset shows what happened anywhere below it.
                                 Only the assets the current user may read are included, as a child asset can belong to another account than its parent.
    :param page:                 One-based page number, or None for the complete list.
    :param per_page:             Number of jobs per page when page is set.
    :param sort_by:              Field used to sort pages (enqueued_at or queue).
    :param sort_dir:             Sort direction (asc or desc).
    :param queue:                Queue to list the jobs of (scheduling, forecasting, reporting or ingestion), or None for all of them.
    :returns:                    A list of dictionaries, each containing the following keys:
                                 - job_id: id of a job
                                 - queue: job queue (scheduling, forecasting, reporting or ingestion)
                                 - asset_or_sensor_type: type of an asset that is linked to the job (asset or sensor)
                                 - asset_id: id of the asset the job happened on
                                 - asset_name: name of the asset the job happened on
                                 - entity: the asset or sensor the job was triggered on
                                 - status: job status (e.g finished, failed, etc)
                                 - err: job error (equals to None when there was no error for a job)
                                 - enqueued_at: time when the job was enqueued
                                 - metadata_hash: hash of job metadata (internal field)
                                 - can_rerun: whether the current user may re-run the job now, which requires it to have failed
                                 When page is set, return that list together with the total job count and the count of jobs in the requested queue.
    """

    from flexmeasures.data.services.generic_assets import get_readable_offspring
    from flexmeasures.data.services.job_rerun import can_rerun_job

    assets = [asset] + (get_readable_offspring(asset) if include_child_assets else [])

    job_map = current_app.job_map
    # A page only needs every job's enqueue time for sorting, and the full jobs on that page.
    lookup_many = job_map.get_many if page is None else job_map.get_enqueued_at_many

    # A page reports the count of all jobs next to the filtered count, so it looks up every queue and filters afterwards.
    # Without a page, only look up the requested queue, as each lookup fetches full jobs.
    queues = ASSET_JOB_QUEUES if page is not None or queue is None else (queue,)

    # Pair each index with the asset it came from, so that every job can name the asset it happened on.
    asset_entries = [
        (asset_to_report_on, entry)
        for asset_to_report_on in assets
        for entry in _asset_job_entries(asset_to_report_on, queues)
    ]
    # Look up the indexes of the whole asset tree at once, in a fixed number of Redis round trips.
    found = lookup_many(
        (entity_id, entry_queue, asset_or_sensor_type)
        for _, (entry_queue, asset_or_sensor_type, entity_id, _) in asset_entries
    )
    jobs = [
        (
            asset_to_report_on,
            (
                entry_queue,
                asset_or_sensor_type,
                entity_id,
                entity_name,
                found[(entity_id, entry_queue, asset_or_sensor_type)],
            ),
        )
        for asset_to_report_on, (
            entry_queue,
            asset_or_sensor_type,
            entity_id,
            entity_name,
        ) in asset_entries
    ]

    if page is not None:
        # Sort before fetching the full jobs and building their metadata, which is expensive for large job histories.
        flattened_jobs = [
            (
                job_asset,
                queue,
                asset_or_sensor_type,
                entity_id,
                entity_name,
                job_id,
                enqueued_at,
            )
            for job_asset, (
                queue,
                asset_or_sensor_type,
                entity_id,
                entity_name,
                enqueued_ats,
            ) in jobs
            for job_id, enqueued_at in enqueued_ats
        ]
        flattened_jobs.sort(
            key=lambda item: (
                item[6].timestamp() if item[6] else 0,
                item[5],
            ),
            reverse=True,
        )
        if sort_by == "queue":
            # Keep the newest jobs first within each queue.
            flattened_jobs.sort(key=lambda item: item[1], reverse=sort_dir == "desc")
        elif sort_dir == "asc":
            flattened_jobs.reverse()
        total_jobs = len(flattened_jobs)
        if queue is not None:
            flattened_jobs = [item for item in flattened_jobs if item[1] == queue]
        filtered_jobs = len(flattened_jobs)
        start = (page - 1) * per_page
        page_of_jobs = flattened_jobs[start : start + per_page]
        fetched_jobs = job_map.fetch_jobs([item[5] for item in page_of_jobs])
        jobs = [
            (job_asset, (queue, asset_or_sensor_type, entity_id, entity_name, [job]))
            for (
                job_asset,
                queue,
                asset_or_sensor_type,
                entity_id,
                entity_name,
                _,
                _,
            ), job in zip(page_of_jobs, fetched_jobs)
            # Skip a job that expired between sorting and fetching.
            if job is not None
        ]

    jobs_data = list()
    # Building the actual return list - we also unpack lists of jobs, each to its own entry, and we add error info
    for job_asset, (
        queue,
        asset_or_sensor_type,
        entity_id,
        entity_name,
        jobs,
    ) in jobs:
        for job in jobs:
            status = job.get_status(refresh=False)
            job_err = None
            if status == JobStatus.FAILED:
                # Read the failure the same way as the API and the CLI do.
                reason = failed_job_reason(job) or (
                    "Exception: The job does not state why it failed. "
                    "The worker may be missing an exception handler, "
                    "or its exception handler is not storing the exception as job meta data."
                )
                job_err = f"{queue.capitalize()} job failed with {reason}"

            # Show how the job was created (e.g. via the CLI, the API or an automation)
            metadata_dict = {**job.meta, "job_id": job.id}
            trigger = dict(job.meta.get("trigger", {}))
            created_via = trigger.get("origin", "")
            if trigger.get("automation_id") is not None:
                automation = db.session.get(Automation, trigger["automation_id"])
                if _can_read_automation(automation):
                    created_via = f"automation '{automation.name}' ({automation.id})"
                else:
                    created_via = "automation"
                    trigger.pop("automation_id")
                    metadata_dict["trigger"] = trigger

            metadata = json.dumps(metadata_dict, default=str, indent=4)
            jobs_data.append(
                {
                    "job_id": job.id,
                    "metadata": metadata,
                    "queue": queue,
                    "asset_or_sensor_type": asset_or_sensor_type,
                    "asset_id": job_asset.id,
                    "asset_name": job_asset.name,
                    "entity": f"{asset_or_sensor_type}: {entity_name} (Id: {entity_id})",
                    "status": status,
                    "err": job_err,
                    "enqueued_at": job.enqueued_at,
                    "created_via": created_via,
                    "metadata_hash": hashlib.sha256(metadata.encode()).hexdigest(),
                    "can_rerun": can_rerun_job(job, status),
                }
            )

    if page is not None:
        return jobs_data, total_jobs, filtered_jobs
    return jobs_data


# The key under which the statistics covering every source are reported.
# Keys for individual sources always end in " (ID: <id>)", so this one cannot collide with them.
ALL_SOURCES_KEY = "All sources"


def _get_sensor_stats(
    sensor: Sensor,
    event_end_time: str,
    event_start_time: str,
    sort_keys: bool,
) -> dict:
    # parse incoming datetimes (or leave None)
    start_dt = pd.to_datetime(event_start_time) if event_start_time else None
    end_dt = pd.to_datetime(event_end_time) if event_end_time else None

    # In PostgreSQL NaN = NaN is TRUE (unlike IEEE-754), so this predicate correctly excludes NaN rows from value aggregates while keeping them in the row count.
    # We pass it to aggregate FILTER clauses so that the planner can compute all aggregates in a single pass over the belief rows.
    not_nan = TimedBelief.event_value != float("nan")

    def filtered_agg(func):
        return func(TimedBelief.event_value).filter(not_nan)

    q = (
        sa.select(
            DataSource,
            sa.func.min(TimedBelief.event_start).label("min_event_start"),
            sa.func.max(TimedBelief.event_start).label("max_event_start"),
            sa.func.max(
                event_end(TimedBelief.event_start, sensor) - TimedBelief.belief_horizon
            ).label("max_belief_time"),
            filtered_agg(sa.func.min).label("min_event_value"),
            filtered_agg(sa.func.max).label("max_event_value"),
            filtered_agg(sa.func.avg).label("avg_event_value"),
            filtered_agg(sa.func.sum).label("sum_event_value"),
            sa.func.count(TimedBelief.event_value).label("count_event_value"),
            # Not reported, but needed to combine the per-source means; see _combine_stats.
            filtered_agg(sa.func.count).label("count_non_nan_event_value"),
        )
        .select_from(TimedBelief)
        .join(DataSource, DataSource.id == TimedBelief.source_id)
        .filter(TimedBelief.sensor_id == sensor.id)
    )

    if start_dt:
        q = q.filter(TimedBelief.event_start >= start_dt)
    if end_dt:
        q = q.filter(TimedBelief.event_start < end_dt)

    # Group on DataSource, and keep the join in front of the aggregate rather than grouping on TimedBelief.source_id and joining afterwards.
    # This lets the planner use the (sensor_id, source_id, event_start) index as one range per source, instead of scanning the sensor's whole history and filtering on event_start.
    raw_stats = db.session.execute(q.group_by(DataSource.id)).fetchall()

    def to_local_iso(ts):
        return pd.Timestamp(ts).tz_convert(sensor.timezone).isoformat()

    def record(
        min_event_start,
        max_event_start,
        max_belief_time,
        min_value,
        max_value,
        mean_value,
        sum_values,
        count_values,
    ) -> dict:
        return {
            "First event start": to_local_iso(min_event_start),
            "Last event end": to_local_iso(
                add_resolution(
                    pd.Timestamp(max_event_start),
                    sensor.event_resolution,
                    sensor.timezone,
                )
            ),
            "Last recorded": to_local_iso(max_belief_time),
            "Min value": min_value,
            "Max value": max_value,
            "Mean value": mean_value,
            "Sum over values": sum_values,
            "Number of values": count_values,
        }

    stats = dict()
    if len(raw_stats) > 1:
        # Report the combined statistics first, and only when more than one source recorded,
        # because with a single source they would just repeat that source's own record.
        stats[ALL_SOURCES_KEY] = _combine_stats(raw_stats, record)
    for row in raw_stats:
        data_source = f"{row[0].description} (ID: {row[0].id})"
        stats[data_source] = record(
            row.min_event_start,
            row.max_event_start,
            row.max_belief_time,
            row.min_event_value,
            row.max_event_value,
            row.avg_event_value,
            row.sum_event_value,
            row.count_event_value,
        )
    if not sort_keys:
        stats = {source: values.items() for source, values in stats.items()}
    return stats


def _combine_stats(raw_stats: list, record: Callable[..., dict]) -> dict:
    """Fold the per-source statistics into one record covering every source.

    Every field is derived from aggregates the query already returned, so summarising costs no extra database work.
    Doing it in SQL instead, as a GROUP BY GROUPING SETS rollup, is free while the query is time-filtered but not otherwise:
    a rollup cannot be aggregated in parallel, which over a sensor's whole history is markedly slower than the plain grouping.

    The mean is the one field that cannot be derived from what the record reports.
    "Number of values" counts every row, NaN ones included, while the sum leaves NaN rows out,
    so weighting each source's mean by that count would understate the combined mean.
    The query selects a NaN-excluded count for this purpose, which is not itself reported.

    Counts are summed, so an event that two sources both recorded counts once per source,
    just as a single source's count already counts an event once per belief held about it.
    """
    # A source whose rows are all NaN contributes a row count but no value aggregates.
    min_values = [
        row.min_event_value for row in raw_stats if row.min_event_value is not None
    ]
    max_values = [
        row.max_event_value for row in raw_stats if row.max_event_value is not None
    ]
    sum_values = [
        row.sum_event_value for row in raw_stats if row.sum_event_value is not None
    ]
    total = sum(sum_values) if sum_values else None
    count_non_nan = sum(row.count_non_nan_event_value for row in raw_stats)
    return record(
        min_event_start=min(row.min_event_start for row in raw_stats),
        max_event_start=max(row.max_event_start for row in raw_stats),
        max_belief_time=max(row.max_belief_time for row in raw_stats),
        min_value=min(min_values) if min_values else None,
        max_value=max(max_values) if max_values else None,
        mean_value=total / count_non_nan if count_non_nan else None,
        sum_values=total,
        count_values=sum(row.count_event_value for row in raw_stats),
    )


# Per-key TTL cache for sensor stats.
#
# Design:
# - The key includes a 120-second time bucket (round(time.time() / TTL)) so
#   at most ONE DB hit per sensor per 120-second window is possible, even
#   under repeated requests.  This limits the attack surface for cache
#   exhaustion: a caller can generate at most one new key per sensor per
#   bucket period.
# - Empty results are never stored, so freshly-uploaded data is always
#   visible on the next call (at the cost of one DB hit per empty request).
# - The dict is capped at _SENSOR_STATS_MAX_SIZE entries; when full, the
#   oldest entry (FIFO insertion order, Python 3.7+) is evicted first.
#
# key:   (sensor_id, event_end_time, event_start_time, sort_keys, time_bucket)
# value: result dict (non-empty only)
_sensor_stats_cache: dict = {}
_SENSOR_STATS_TTL = 120  # seconds
_SENSOR_STATS_MAX_SIZE = 1000


def get_sensor_stats(
    sensor: Sensor,
    event_start_time: str,
    event_end_time: str,
    sort_keys: bool = True,
    from_cache: bool = True,
) -> dict:
    """Get stats for a sensor.

    Non-empty results are cached per sensor for up to 120 seconds (one DB hit
    per 120-second time bucket).  Empty results are never cached so that data
    uploaded to a previously-empty sensor is visible immediately.
    """
    bucket = round(time.time() / _SENSOR_STATS_TTL)
    key = (sensor.id, event_end_time, event_start_time, sort_keys, bucket)

    if from_cache and key in _sensor_stats_cache:
        return _sensor_stats_cache[key]

    result = _get_sensor_stats(sensor, event_end_time, event_start_time, sort_keys)

    # Only cache non-empty results to keep empty sensors always fresh.
    if result:
        if len(_sensor_stats_cache) >= _SENSOR_STATS_MAX_SIZE:
            # Evict the oldest entry (FIFO; dict preserves insertion order).
            _sensor_stats_cache.pop(next(iter(_sensor_stats_cache)))
        _sensor_stats_cache[key] = result

    return result


def sensor_contains_beliefs(sensor: Sensor, lock: bool = True) -> bool:
    """Return whether a sensor holds beliefs, regardless of its annotations."""
    if lock:
        db.session.scalar(
            sa.select(Sensor.id).where(Sensor.id == sensor.id).with_for_update()
        )
    return bool(
        db.session.scalar(
            sa.select(sa.literal(True))
            .select_from(TimedBelief)
            .where(TimedBelief.sensor_id == sensor.id)
            .limit(1)
        )
    )


def timezone_is_fixed(sensor: Sensor, lock: bool = True) -> bool:
    """Return whether the timezone of a sensor can no longer be changed.

    That is the case once it holds data per calendar day, month or year.
    Such data starts at midnight in the current timezone, and would not be found when looking for days in another timezone.
    """
    return isinstance(
        sensor.event_resolution, NominalDuration
    ) and sensor_contains_beliefs(sensor, lock=lock)


def sensor_contains_data(sensor: Sensor, lock: bool = True) -> bool:
    """Return whether a sensor holds beliefs or annotations."""
    return bool(
        sensor_contains_beliefs(sensor, lock=lock)
        or db.session.scalar(
            sa.select(sa.literal(True))
            .select_from(SensorAnnotationRelationship)
            .where(SensorAnnotationRelationship.sensor_id == sensor.id)
            .limit(1)
        )
    )


def delete_sensor(sensor: Sensor):
    """Delete a sensor and all its time series data.

    Does not commit the session.
    Cleans up sensor references in asset JSONB fields.
    Creates an audit log.
    """
    sensor_name = sensor.name
    cleanup_sensor_references_in_assets(sensor.id, sensor.name)
    db.session.execute(delete(TimedBelief).filter_by(sensor_id=sensor.id))
    AssetAuditLog.add_record(
        sensor.generic_asset, f"Deleted sensor '{sensor_name}': {sensor.id}"
    )
    db.session.execute(delete(Sensor).filter_by(id=sensor.id))
    current_app.logger.info("Deleted sensor '%s'." % sensor_name)
