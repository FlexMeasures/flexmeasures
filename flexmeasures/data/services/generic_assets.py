from typing import Any

from flask import current_app
from marshmallow import ValidationError
from sqlalchemy import delete
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONPATH

from flexmeasures.data import db
from flexmeasures.data.models.generic_assets import GenericAsset
from flexmeasures.data.models.time_series import Sensor
from flexmeasures.data.models.audit_log import AssetAuditLog
from flexmeasures.data.models.annotations import (
    GenericAssetAnnotationRelationship,
    SensorAnnotationRelationship,
)
from flexmeasures.data.schemas.scheduling import DBFlexContextSchema
from flexmeasures.data.schemas.scheduling.storage import DBStorageFlexModelSchema
from flexmeasures.data.schemas.generic_assets import SensorsToShowSchema
from flexmeasures.data.services.attribute_namespaces import attribute_namespace_changes
from flexmeasures.data.services.group_membership_audit import (
    note_deletion as note_group_membership_deletion,
)
from flexmeasures.auth.loaders import (
    flex_config_sensor_reference_paths,
    flex_config_sensor_references,
)
from flexmeasures.auth.policy import check_access
from flexmeasures.data.services.data_generators import check_sensor_access

"""Services for managing assets"""


def _validate_kpi_sensors_for_access(kpis: Any, permission: str) -> None:
    """Validate KPI entries and check access to each referenced sensor."""
    if not isinstance(kpis, list):
        raise ValidationError(
            "sensors_to_show_as_kpis must be a list.",
            field_name="sensors_to_show_as_kpis",
        )
    for kpi in kpis:
        if (
            not isinstance(kpi, dict)
            or not isinstance(kpi.get("title"), str)
            or type(kpi.get("sensor")) is not int
            or kpi.get("function") not in (None, "sum", "min", "max", "mean")
        ):
            raise ValidationError(
                "Invalid sensors_to_show_as_kpis entry.",
                field_name="sensors_to_show_as_kpis",
            )
        sensor = db.session.get(Sensor, kpi["sensor"])
        if sensor is None:
            raise ValidationError(
                f"Sensor {kpi['sensor']} in sensors_to_show_as_kpis does not exist.",
                field_name="sensors_to_show_as_kpis",
            )
        check_access(sensor, permission)


def _validate_flex_config_sensors_for_access(flex_config: Any) -> None:
    """Check access to every sensor a flex-context or flex-model refers to, before it is stored.

    Scheduling reads from the referenced sensors and records results on the output ones,
    for whoever triggers it later and without checking them again,
    so storing a reference needs the access a data generator needs (see check_sensor_access):
    read access to every referenced sensor, and create-children access (recording data) to the output sensors.
    """
    all_sensors, output_sensors = flex_config_sensor_references(flex_config)
    check_sensor_access(input_sensors=all_sensors, output_sensors=output_sensors)


def _stored_flex_config_references(
    flex_config: Any,
) -> set[tuple[tuple[str, ...], int]]:
    """The (field path, sensor id) pairs a stored flex-context or flex-model refers to.

    A stored config that cannot be read (e.g. it refers to a sensor that no longer exists) counts as referring to nothing.
    """
    try:
        references = flex_config_sensor_reference_paths(flex_config)
    except Exception:
        return set()
    return {(path, sensor.id) for path, sensor, _ in references}


def _validate_updated_flex_config_sensors(stored_config: Any, new_config: Any) -> None:
    """Check access to the sensors an updated flex-context or flex-model refers to, where they were not referred to before.

    A reference counts as new unless the stored config has the same sensor under the same field path.
    So a stored reference the editor may not use themselves (e.g. a price sensor set by a host admin) can stay
    when the editor changes other fields, as the UI's flex-context editor always sends the whole config,
    while a stored sensor moved to another field, such as from an input to an output field, is checked again.
    """
    stored = _stored_flex_config_references(stored_config)
    new_references = [
        (sensor, is_output)
        for path, sensor, is_output in flex_config_sensor_reference_paths(new_config)
        if (path, sensor.id) not in stored
    ]
    check_sensor_access(
        input_sensors=[sensor for sensor, _ in new_references],
        output_sensors=[sensor for sensor, is_output in new_references if is_output],
    )


def _validate_updated_kpi_sensors(db_asset: GenericAsset, asset_data: dict) -> None:
    """Validate changed KPI references before patching the asset."""
    if (
        "sensors_to_show_as_kpis" in asset_data
        and asset_data["sensors_to_show_as_kpis"] != db_asset.sensors_to_show_as_kpis
    ):
        _validate_kpi_sensors_for_access(asset_data["sensors_to_show_as_kpis"], "read")


def asset_contains_data(asset: GenericAsset, lock: bool = True) -> bool:
    """Return whether an asset subtree holds beliefs or annotations.

    The subtree's assets and sensors are looked up first, and the probes name them by ID.
    Probing ``timed_belief`` with a subquery for its sensors instead lets Postgres plan a join that reads the whole table's index,
    which takes seconds on a large database whenever the subtree holds no beliefs.
    """
    from flexmeasures.data.models.time_series import Sensor, TimedBelief

    subtree = (
        sa.select(GenericAsset.id)
        .where(GenericAsset.id == asset.id)
        .cte(recursive=True)
    )
    subtree = subtree.union_all(
        sa.select(GenericAsset.id).where(GenericAsset.parent_asset_id == subtree.c.id)
    )
    asset_query = sa.select(GenericAsset.id).where(
        GenericAsset.id.in_(sa.select(subtree.c.id))
    )
    if lock:
        asset_query = asset_query.with_for_update()
    asset_ids = db.session.scalars(asset_query).all()
    sensor_query = sa.select(Sensor.id).where(Sensor.generic_asset_id.in_(asset_ids))
    if lock:
        sensor_query = sensor_query.with_for_update()
    sensor_ids = db.session.scalars(sensor_query).all()
    for model, condition in (
        (TimedBelief, TimedBelief.sensor_id.in_(sensor_ids)),
        (
            GenericAssetAnnotationRelationship,
            GenericAssetAnnotationRelationship.generic_asset_id.in_(asset_ids),
        ),
        (
            SensorAnnotationRelationship,
            SensorAnnotationRelationship.sensor_id.in_(sensor_ids),
        ),
    ):
        if db.session.scalar(
            sa.select(sa.literal(True)).select_from(model).where(condition).limit(1)
        ):
            return True
    return False


def get_readable_offspring(asset: GenericAsset) -> list[GenericAsset]:
    """The assets below this one, at any depth, which the current user may read.

    Being below a readable asset grants nothing by itself: a child asset can belong to another account than its parent,
    so each one is checked on its own.
    """
    from werkzeug.exceptions import Forbidden, Unauthorized

    readable = []
    for descendant in asset.offspring:
        try:
            check_access(descendant, "read")
        except (Forbidden, Unauthorized):
            continue
        readable.append(descendant)
    return readable


def create_asset(asset_data: dict) -> GenericAsset:
    """
    Create an asset.

    Validates KPI sensor references, but assumes other data was validated by the caller.
    Does not commit the session.
    Creates an audit log.
    """
    if "sensors_to_show_as_kpis" in asset_data:
        _validate_kpi_sensors_for_access(asset_data["sensors_to_show_as_kpis"], "read")
    for flex_config_field in ("flex_context", "flex_model"):
        if asset_data.get(flex_config_field):
            _validate_flex_config_sensors_for_access(asset_data[flex_config_field])
    if "external_id" in asset_data and str(asset_data["external_id"]).strip() == "":
        asset_data.pop("external_id")  # nothing to set, leave it as None
    asset = GenericAsset(**asset_data)
    db.session.add(asset)
    # assign asset id
    db.session.flush()

    AssetAuditLog.add_record(asset, f"Created asset '{asset.name}': {asset.id}")

    return asset


def _graph_label(graph: dict[str, Any]) -> str:
    """Generate a compact label for one modern ``sensors_to_show`` graph entry.

    Expected input structure (a single graph entry):
    {
        "title": "Some graph title",  # optional
        "plots": [
            {"sensor": 1},
            {"sensors": [2, 3]},
            {"asset": 4239, "flex-model": "soc-min"},
        ]
    }

    We read ``title`` and scan ``plots`` for:
    - ``sensor`` / ``sensors`` keys
    - ``asset`` + ``flex-context``/``flex-model`` references

    to build a human-readable label used in audit log messages.

    Response example:
    >>> _graph_label({"title": "Power", "plots": [{"sensor": 1}, {"sensors": [2, 3]}]})
    '"Power" (sensors [1, 2, 3])'
    """
    title = graph.get("title") or "Untitled graph"
    plots = graph.get("plots", [])
    sensor_ids = []
    flex_refs = []
    for p in plots:
        if "sensor" in p:
            sensor_ids.append(str(p["sensor"]))
        elif "sensors" in p:
            sensor_ids.extend(str(s) for s in p["sensors"])
        elif "asset" in p and ("flex-context" in p or "flex-model" in p):
            if "flex-context" in p:
                flex_refs.append(
                    f"asset {p['asset']}, flex-context: {p['flex-context']}"
                )
            if "flex-model" in p:
                flex_refs.append(f"asset {p['asset']}, flex-model: {p['flex-model']}")

    summary_parts = []
    if sensor_ids:
        summary_parts.append(f"sensors [{', '.join(sensor_ids)}]")
    if flex_refs:
        summary_parts.append(f"refs [{'; '.join(flex_refs)}]")
    if not summary_parts:
        summary_parts.append("no sensors")

    return f'"{title}" ({", ".join(summary_parts)})'


def _describe_plot_key_changes(
    old_plot: dict, new_plot: dict, plot_number: int
) -> list:
    """Describe field-level changes between two plots."""
    changes = []
    all_keys = sorted(set(old_plot) | set(new_plot))
    for key in all_keys:  # for instance, flex-context and flex-model
        ov = old_plot.get(key)
        nv = new_plot.get(key)
        if ov == nv:
            continue
        if ov is None:
            changes.append(f'plot {plot_number}: set {key} to "{nv}"')
        elif nv is None:
            changes.append(f"plot {plot_number}: removed {key}")
        else:
            changes.append(f'plot {plot_number}: {key} "{ov}" → "{nv}"')
    return changes


def _describe_plot_replace_block(
    old_plots: list, new_plots: list, i1: int, i2: int, j1: int, j2: int
) -> list:
    """Describe a replacement block produced by SequenceMatcher opcodes."""
    import json as _json

    changes = []
    shared = min(i2 - i1, j2 - j1)
    for offset in range(shared):
        pi = i1 + offset
        pj = j1 + offset
        changes.extend(_describe_plot_key_changes(old_plots[pi], new_plots[pj], pj + 1))

    for pi in range(i1 + shared, i2):
        changes.append(f"removed plot {pi + 1}: {_json.dumps(old_plots[pi])}")
    for pj in range(j1 + shared, j2):
        changes.append(f"added plot {pj + 1}: {_json.dumps(new_plots[pj])}")
    return changes


def _describe_plot_changes(old_plots: list, new_plots: list) -> list:
    """Describe changes between old and new plots.

    Compares all keys generically rather than a fixed set, so future
    additions to the plot schema are diffed automatically.
    """
    import difflib as _difflib
    import json as _json

    changes = []
    old_serialized = [_json.dumps(p, sort_keys=True) for p in old_plots]
    new_serialized = [_json.dumps(p, sort_keys=True) for p in new_plots]

    matcher = _difflib.SequenceMatcher(
        a=old_serialized, b=new_serialized, autojunk=False
    )

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue

        if tag == "delete":
            for pi in range(i1, i2):
                changes.append(f"removed plot {pi + 1}: {_json.dumps(old_plots[pi])}")
            continue

        if tag == "insert":
            for pj in range(j1, j2):
                changes.append(f"added plot {pj + 1}: {_json.dumps(new_plots[pj])}")
            continue

        changes.extend(
            _describe_plot_replace_block(old_plots, new_plots, i1, i2, j1, j2)
        )

    return changes


def _describe_graph_changes(old_graph, new_graph, index: int) -> str | None:
    """Describe changes in a single graph. Returns None if no changes."""
    old_title = old_graph.get("title") or "Untitled"
    new_title = new_graph.get("title") or "Untitled"

    sub = []
    if old_title != new_title:
        sub.append(f'title: "{old_title}" → "{new_title}"')

    old_plots = old_graph.get("plots", [])
    new_plots = new_graph.get("plots", [])
    sub.extend(_describe_plot_changes(old_plots, new_plots))

    if sub:
        return f"Changed graph {index + 1} ({old_title}): {'; '.join(sub)}"
    return None


def _describe_sensors_to_show_changes(old_value, new_value) -> str:
    """Produce a readable summary of changes to sensors_to_show.

    Compares graphs by index and reports added/removed/changed graphs and sensors
    in plain language rather than raw path tuples.
    """
    old_list = old_value if isinstance(old_value, list) else []
    new_list = new_value if isinstance(new_value, list) else []

    changes = []
    max_len = max(len(old_list), len(new_list))
    for i in range(max_len):
        if i >= len(old_list):
            changes.append(f"Added graph {i + 1}: {_graph_label(new_list[i])}")
        elif i >= len(new_list):
            changes.append(f"Removed graph {i + 1}: {_graph_label(old_list[i])}")
        else:
            change = _describe_graph_changes(old_list[i], new_list[i], i)
            if change:
                changes.append(change)

    return (
        "\n".join(f"{i + 1}. {c}" for i, c in enumerate(changes))
        if changes
        else "No changes"
    )


_MISSING = object()
_REMOVE = object()


def _prune_sensors_to_show_asset_refs(
    value: list[Any] | None, asset_id: int
) -> tuple[list[Any] | None, bool]:
    """Remove references to a deleted asset from sensors_to_show.

    Processes the entire sensors_to_show list, removing any entries or plots
    that reference the deleted asset.

    :param value:    The sensors_to_show list to clean.
    :param asset_id: ID of the deleted asset to remove references to.
    :return:         Tuple of (cleaned_list, was_modified).

    Examples
    ========

    Remove plots referencing deleted asset 42:

    >>> before = [
    ...     {"title": "Power", "plots": [{"sensor": 1}, {"asset": 42, "flex-model": "soc-min"}]},
    ...     {"title": "Price", "plots": [{"sensor": 3}]}
    ... ]
    >>> after, changed = _prune_sensors_to_show_asset_refs(before, 42)
    >>> after
    [{'title': 'Power', 'plots': [{'sensor': 1}]}, {'title': 'Price', 'plots': [{'sensor': 3}]}]
    >>> changed
    True

    Remove entire entry when all plots reference deleted asset:

    >>> before = [
    ...     {"title": "Storage", "plots": [{"asset": 42, "flex-model": "soc-min"}]},
    ...     {"title": "Price", "plots": [{"sensor": 3}]}
    ... ]
    >>> after, changed = _prune_sensors_to_show_asset_refs(before, 42)
    >>> after
    [{'title': 'Price', 'plots': [{'sensor': 3}]}]
    >>> changed
    True

    No changes when asset not referenced:

    >>> before = [{"title": "Power", "plots": [{"sensor": 1}]}]
    >>> after, changed = _prune_sensors_to_show_asset_refs(before, 42)
    >>> after
    [{'title': 'Power', 'plots': [{'sensor': 1}]}]
    >>> changed
    False
    """
    if not isinstance(value, list):
        return value, False

    changed = False
    cleaned: list[Any] = []

    for entry in value:
        if not isinstance(entry, dict):
            cleaned.append(entry)
            continue

        pruned_entry, entry_changed = _prune_sensors_to_show_asset_entry(
            entry, asset_id
        )
        changed = changed or entry_changed

        if pruned_entry is _REMOVE:
            continue
        cleaned.append(pruned_entry)

    return cleaned, changed


def _prune_sensors_to_show_asset_entry(
    entry: dict[str, Any], asset_id: int
) -> tuple[dict[str, Any] | object, bool]:
    """Prune one sensors_to_show entry for deleted asset references.

    Removes plots within a graph entry that reference the deleted asset.
    Returns _REMOVE sentinel if the entry itself or all its plots reference
    the deleted asset.

    :param entry:    A single graph entry from sensors_to_show.
    :param asset_id: ID of the deleted asset to remove references to.
    :return:         Tuple of (modified_entry_or_sentinel, was_modified).

    Examples
    ========

    Remove one plot referencing deleted asset:

    >>> entry = {"title": "Power", "plots": [{"sensor": 1}, {"asset": 42, "flex-model": "soc-min"}]}
    >>> result, changed = _prune_sensors_to_show_asset_entry(entry, 42)
    >>> result
    {'title': 'Power', 'plots': [{'sensor': 1}]}
    >>> changed
    True

    Remove entire entry when only plot references deleted asset:

    >>> entry = {"title": "Storage", "plots": [{"asset": 42, "flex-model": "soc-min"}]}
    >>> result, changed = _prune_sensors_to_show_asset_entry(entry, 42)
    >>> result is _REMOVE
    True
    >>> changed
    True

    Remove entire entry when entry itself references deleted asset:

    >>> entry = {"title": "Storage", "plots": [{"asset": 42, "flex-model": "soc-min"}]}
    >>> result, changed = _prune_sensors_to_show_asset_entry(entry, 42)
    >>> result is _REMOVE
    True
    >>> changed
    True

    No changes when asset not referenced:

    >>> entry = {"title": "Power", "plots": [{"sensor": 1}]}
    >>> result, changed = _prune_sensors_to_show_asset_entry(entry, 42)
    >>> result
    {'title': 'Power', 'plots': [{'sensor': 1}]}
    >>> changed
    False
    """
    if entry.get("asset") == asset_id:
        return _REMOVE, True

    if "plots" not in entry or not isinstance(entry["plots"], list):
        return entry, False

    changed = False
    new_plots: list[Any] = []
    for plot in entry["plots"]:
        if isinstance(plot, dict) and plot.get("asset") == asset_id:
            changed = True
            continue
        new_plots.append(plot)

    if not changed:
        return entry, False

    if not new_plots:
        return _REMOVE, True

    copied = dict(entry)
    copied["plots"] = new_plots
    return copied, True


def cleanup_asset_references_in_assets(
    asset_id: int, asset_name: str | None = None
) -> int:
    """Remove references to a deleted asset in sensors_to_show across assets."""
    # Build a JSONB variable for the PostgreSQL path query
    # This creates {"aid": <asset_id>} which we reference as $aid in the path expression
    vars_json = sa.func.jsonb_build_object("aid", asset_id)

    # Find all assets that reference the deleted asset in their sensors_to_show field
    # Uses PostgreSQL's JSONB path query: "$.**.asset ? (@ == $aid)"
    # - "$..**" recursively searches all levels of the JSONB structure
    # - ".asset" looks for keys named "asset"
    # - "? (@ == $aid)" filters where the value equals our asset_id variable
    # We exclude the deleted asset itself (id != asset_id) to avoid self-references
    candidates = db.session.scalars(
        sa.select(GenericAsset).where(
            sa.and_(
                GenericAsset.id != asset_id,
                sa.func.jsonb_path_exists(
                    GenericAsset.sensors_to_show,
                    sa.cast("$.**.asset ? (@ == $aid)", JSONPATH),
                    vars_json,
                ),
            )
        )
    ).all()

    changed_assets = 0
    for affected_asset in candidates:
        sensors_to_show, sensors_to_show_was_updated = (
            _prune_sensors_to_show_asset_refs(
                affected_asset.sensors_to_show,
                asset_id,
            )
        )
        if not sensors_to_show_was_updated:
            continue

        asset_label = f"'{asset_name}': {asset_id}" if asset_name else str(asset_id)
        AssetAuditLog.add_record(
            affected_asset,
            f"Removed asset reference {asset_label} from sensors-to-show (because asset has been deleted).",
        )

        affected_asset.sensors_to_show = sensors_to_show
        db.session.add(affected_asset)
        changed_assets += 1

    return changed_assets


def _format_json_path(path: str, key) -> str:
    """Append a dict key or list index to a JSON-style path string."""
    if isinstance(key, int):
        return f"{path}[{key}]" if path else f"[{key}]"
    return f"{path}.{key}" if path else str(key)


def _collect_nested_changes(old_value, new_value, path: str = "") -> list[str]:
    """Collect readable change messages for nested dict/list structures."""
    if isinstance(old_value, dict) and isinstance(new_value, dict):
        changes = []
        for key in sorted(set(old_value) | set(new_value)):
            ov = old_value.get(key, _MISSING)
            nv = new_value.get(key, _MISSING)
            key_path = _format_json_path(path, key)
            if ov is _MISSING:
                changes.append(f"Added {key_path}: {nv}")
            elif nv is _MISSING:
                changes.append(f"Removed {key_path} (was: {ov})")
            else:
                changes.extend(_collect_nested_changes(ov, nv, key_path))
        return changes

    if isinstance(old_value, list) and isinstance(new_value, list):
        changes = []
        max_len = max(len(old_value), len(new_value))
        for index in range(max_len):
            item_path = _format_json_path(path, index)
            if index >= len(old_value):
                changes.append(f"Added {item_path}: {new_value[index]}")
            elif index >= len(new_value):
                changes.append(f"Removed {item_path} (was: {old_value[index]})")
            else:
                changes.extend(
                    _collect_nested_changes(
                        old_value[index], new_value[index], item_path
                    )
                )
        return changes

    if old_value != new_value:
        return [f"Changed {path}: {old_value} → {new_value}"]

    return []


def _describe_dict_changes(old_value: dict, new_value: dict) -> str:
    """Produce a readable summary of changes between nested dict/list structures."""
    changes = _collect_nested_changes(old_value, new_value)
    return (
        "\n".join(f"{i + 1}. {c}" for i, c in enumerate(changes))
        if changes
        else "No changes"
    )


def format_json_field_change(field_name: str, old_value, new_value) -> str:
    """Format JSON field changes into a human-readable audit log entry.

    Produces plain-language descriptions for sensors_to_show, flex_context, and
    flex_model changes. For generic JSON fields, nested dict/list structures are
    described recursively. Falls back to a simple before/after note for other
    fields or when an error occurs.

    :param field_name:  Name of the field being changed.
    :param old_value:   The old value of the field.
    :param new_value:   The new value of the field.
    :return:            A formatted string describing the changes.

    Examples
    ========

    >>> json = {
    ...     "field_name": "flex_model",
    ...     "old_value": {"production-capacity": "15 kW"},
    ...     "new_value": {"production-capacity": "15 kW", "storage-efficiency": "99.92%"}
    ... }
    >>> format_json_field_change(**json)
    'Updated flex_model:\\n1. Added storage-efficiency: 99.92%'

    >>> json = {
    ...     "field_name": "flex_context",
    ...     "old_value": {"site-production-capacity": "1500 kW", "site-peak-production": "20000kW"},
    ...     "new_value": {"site-production-capacity": "15000 kW", "site-peak-production": "20000kW"}
    ... }
    >>> format_json_field_change(**json)
    'Updated flex_context:\\n1. Changed site-production-capacity: 1500 kW → 15000 kW'

    >>> json = {
    ...     "field_name": "flex_context",
    ...     "old_value": {"site-production-capacity": "15000 kW", "site-peak-production": "20000kW"},
    ...     "new_value": {"site-peak-production": "20000kW"}
    ... }
    >>> format_json_field_change(**json)
    'Updated flex_context:\\n1. Removed site-production-capacity (was: 15000 kW)'

    >>> json = {
    ...     "field_name": "flex_model",
    ...     "old_value": {"soc-usage": ["3500 kW", {"sensor": 7}]},
    ...     "new_value": {"soc-usage": ["3500 kW", {"sensor": 8}]}
    ... }
    >>> format_json_field_change(**json)
    'Updated flex_model:\\n1. Changed soc-usage[1].sensor: 7 → 8'

    >>> json = {
    ...     "field_name": "sensors_to_show",
    ...     "old_value": [{"title": "Power", "plots": [{"sensor": 1}]}],
    ...     "new_value": [
    ...         {"title": "Power", "plots": [{"sensor": 1}, {"sensor": 2}]},
    ...         {"title": "Price", "plots": [{"sensor": 3}]},
    ...     ],
    ... }
    >>> format_json_field_change(**json)
    'Updated sensors_to_show:\\n1. Changed graph 1 (Power): added plot 2: {"sensor": 2}\\n2. Added graph 2: "Price" (sensors [3])'
    """
    try:
        if field_name == "sensors_to_show" and new_value is None:
            return f"Updated {field_name}: not set, so graphs are suggested"
        if field_name == "sensors_to_show" and new_value == []:
            return f"Updated {field_name}: no graphs"
        if field_name == "sensors_to_show":
            detail = _describe_sensors_to_show_changes(old_value, new_value)
        elif isinstance(old_value, dict) and isinstance(new_value, dict):
            detail = _describe_dict_changes(old_value, new_value)
        else:
            return f"Updated {field_name}: {old_value} → {new_value}"

        return f"Updated {field_name}:\n{detail}"
    except Exception as e:
        current_app.logger.error(
            f"Error formatting JSON field change for {field_name}: {e}"
        )
        return f"Updated {field_name}: {old_value} → {new_value}"


def check_parent_asset_access(parent: GenericAsset, account_id: int | None) -> None:
    """Check that the current user may put an asset of the given account under this parent asset.

    A parent in the same account needs nothing more than the caller already checks.
    A parent in another account (asset trees may span organisations) needs permission to add children
    under the parent, and to create assets in the child's account (only admins may for public assets).
    The CLI may do anything.

    :raises Forbidden or Unauthorized: if the user may not.
    """
    from flask_security import current_user
    from werkzeug.exceptions import Forbidden

    from flexmeasures.auth.policy import user_has_admin_access
    from flexmeasures.cli import is_running as running_as_cli
    from flexmeasures.data.models.user import Account

    if parent.account_id == account_id or running_as_cli():
        return
    check_access(parent, "create-children")
    if account_id is not None:
        check_access(db.session.get(Account, account_id), "edit-assets")
    elif not user_has_admin_access(current_user, "update"):
        raise Forbidden("Only site admins may create public assets (account_id=None).")


def cross_account_parent_warning(
    asset: GenericAsset, parent: GenericAsset | None, account_id: int | None
) -> str | None:
    """Describe placing an asset of the given account under a parent asset of another organisation.

    The CLI may do this without the checks of check_parent_asset_access, so it warns instead.
    A parent in the same account, no parent and a public parent need no warning;
    a public asset under a parent of an account does (it shows up in that account's tree).

    :param asset:       the asset placed under the parent (its name and id are used)
    :param parent:      its (new) parent asset, if any
    :param account_id:  the (new) account of the asset (None for a public asset)
    :returns:           the warning text, or None if nothing crosses organisations
    """
    from flexmeasures.data.models.user import Account

    if parent is None or parent.account_id is None or parent.account_id == account_id:
        return None
    parent_account = db.session.get(Account, parent.account_id)
    parent_text = f"parent '{parent.name}' (id {parent.id})"
    parent_account_text = f"'{parent_account.name}' (id {parent_account.id})"
    tree_text = f"Users of '{parent_account.name}' will see it in their asset tree"
    if account_id is None:
        return (
            f"Warning: public asset '{asset.name}' (id {asset.id}) gets {parent_text}"
            f" from organisation {parent_account_text}. {tree_text}."
        )
    account = db.session.get(Account, account_id)
    return (
        f"Warning: asset '{asset.name}' (id {asset.id}) of organisation '{account.name}' (id {account.id})"
        f" gets {parent_text} from another organisation, {parent_account_text}."
        f' {tree_text} (as "(another organisation)" where they may not read it).'
    )


def validate_parent_asset_access(
    parent: GenericAsset, account_id: int | None, field_name: str = "parent_asset_id"
) -> None:
    """As check_parent_asset_access, for validators: refusal is a validation error.

    :raises ValidationError: if the user may not put an asset of this account under the parent.
    """
    from werkzeug.exceptions import Forbidden, Unauthorized

    try:
        check_parent_asset_access(parent, account_id)
    except (Forbidden, Unauthorized):
        raise ValidationError(
            f"Asset {parent.id} belongs to another organisation. Placing an asset under it needs permission"
            " to add assets under it, and to create assets in the organisation of the asset placed under it.",
            field_name,
        )


def _validate_updated_parent_account(db_asset: GenericAsset, asset_data: dict):
    """Check a new parent asset (or a new account under the same parent), whichever caller patches the asset.

    :raises ValidationError: if the new parent does not exist, or belongs to another account
                             and the user may not place the asset under it (see check_parent_asset_access).
    """
    parent_changed = (
        "parent_asset_id" in asset_data
        and asset_data["parent_asset_id"] != db_asset.parent_asset_id
    )
    account_changed = (
        "account_id" in asset_data and asset_data["account_id"] != db_asset.account_id
    )
    if not (parent_changed or account_changed):
        return
    parent_id = asset_data.get("parent_asset_id", db_asset.parent_asset_id)
    if parent_id is None:
        return
    parent = db.session.get(GenericAsset, parent_id)
    if parent is None:
        raise ValidationError(
            f"Parent GenericAsset with id {parent_id} doesn't exist.",
            "parent_asset_id",
        )
    validate_parent_asset_access(
        parent, asset_data.get("account_id", db_asset.account_id)
    )


def _validate_sensors_to_show(sensors_to_show: list | None) -> None:
    """Validate a new sensors_to_show, where None (not set, so graphs are suggested) needs no validation."""
    if sensors_to_show is not None:
        # we use `deserialize here because the `SensorsToShowSchema` is a "fields.Field" object rather than a "Schema" object
        SensorsToShowSchema().deserialize(sensors_to_show)


def patch_asset(db_asset: GenericAsset, asset_data: dict) -> GenericAsset:
    """
    Patch an asset.

    Throws validation error as it checks JSON fields (e.g. attributes) for validity explicitly.
    Does not commit the session.
    Creates an audit log.
    """
    audit_log_data = list()
    attribute_changes = list()
    _validate_updated_kpi_sensors(db_asset, asset_data)
    _validate_updated_parent_account(db_asset, asset_data)

    # first special content
    schema_map = dict(
        flex_context=DBFlexContextSchema,
        flex_model=DBStorageFlexModelSchema,
        sensors_to_show=SensorsToShowSchema,
    )

    for k, v in asset_data.items():
        if getattr(db_asset, k) == v:
            continue
        if k == "attributes":
            # One entry per namespace (top-level key) added, changed or removed, in full
            attribute_changes = attribute_namespace_changes(getattr(db_asset, k), v)
            continue
        if k in schema_map:
            # Validate the JSON field against the given schema
            if k != "sensors_to_show":
                schema_map[k]().load(v)
                _validate_updated_flex_config_sensors(getattr(db_asset, k), v)
            else:
                _validate_sensors_to_show(v)

        if k.lower() in {"sensors_to_show", "flex_context", "flex_model"}:
            audit_log_data.append(format_json_field_change(k, getattr(db_asset, k), v))
        else:
            audit_log_data.append(
                f"Updated: {k}, From: {getattr(db_asset, k)}, To: {v}"
            )

    _refuse_parent_cycle(db_asset, asset_data)

    # Iterate over each field or attribute updates and create a separate audit log entry for each.
    for event in audit_log_data:
        AssetAuditLog.add_record(db_asset, event)
    for event in attribute_changes:
        AssetAuditLog.add_record(db_asset, event, truncate=False)

    for k, v in asset_data.items():
        if k == "external_id" and str(v).strip() == "":
            if db_asset.external_id is None:
                continue  # no change
            v = None  # set to None to remove external_id
        setattr(db_asset, k, v)

    return db_asset


def delete_asset(asset: GenericAsset):
    """
    Delete an asset.

    Does not commit the session.
    Creates an audit log.
    """
    asset_name, asset_id = asset.name, asset.id
    cleanup_asset_references_in_assets(asset_id, asset_name)
    AssetAuditLog.add_record(asset, f"Deleted asset '{asset_name}': {asset_id}")
    # the statement below deletes the asset, its offspring and their sensors without a flush, which is where group changes are noted otherwise
    note_group_membership_deletion(asset)

    db.session.execute(delete(GenericAsset).filter_by(id=asset.id))
    current_app.logger.info("Deleted asset '%s'." % asset_name)


def _refuse_parent_cycle(db_asset: GenericAsset, asset_data: dict):
    """Refuse a new parent that is the asset itself or one of its descendants.

    Such a parent would make the asset tree a cycle, which code walking up or down the tree would follow forever.

    :raises ValidationError: if the new parent would close a cycle.
    """
    parent_id = asset_data.get("parent_asset_id")
    if parent_id is None or parent_id == db_asset.parent_asset_id:
        return
    seen: set[int] = set()
    ancestor_id: int | None = parent_id
    while ancestor_id is not None and ancestor_id not in seen:
        if ancestor_id == db_asset.id:
            raise ValidationError(
                "The parent asset cannot be the asset itself or one of its descendants.",
                "parent_asset_id",
            )
        seen.add(ancestor_id)
        ancestor_id = db.session.execute(
            sa.select(GenericAsset.parent_asset_id).filter_by(id=ancestor_id)
        ).scalar_one_or_none()
