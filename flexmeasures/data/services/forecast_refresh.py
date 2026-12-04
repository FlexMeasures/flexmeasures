"""Refresh the forecasts of a schedule's inflexible devices with nowcasts, right before computing a schedule that reacts.

A schedule computed from the same forecasts as the one before it is the same schedule.
So a client that retriggers a schedule because the measured load departs from its forecast
only gets a better plan if the near term of the forecasts first takes the latest measurements into account.
When a device in the flex-model of an asset's schedule has ``react`` set,
the scheduling job first records a nowcast on each inflexible device in the flex-context (see `PersistenceNowcaster`),
and then lets the scheduler read those nowcasts, also through sensor references with source filters.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import datetime
from typing import Any, Callable, Type

from flask import current_app

from flexmeasures.data.models.data_sources import DataSource
from flexmeasures.data.models.forecasting.nowcasting import PersistenceNowcaster
from flexmeasures.data.models.generic_assets import GenericAsset as Asset
from flexmeasures.data.models.planning import Scheduler
from flexmeasures.data.models.planning.devices import INFLEXIBLE_DEVICE_FIELDS
from flexmeasures.data.models.time_series import Sensor
from flexmeasures.data.schemas.scheduling import (
    FlexContextSchema,
    MultiSensorFlexModelSchema,
)
from flexmeasures.data.schemas.sensors import SensorReference
from flexmeasures.data.services.generator_results import save_generator_results
from flexmeasures.data.services.utils import get_scheduler_instance

#: Key under which a scheduling job's result (and meta data), and the trigger's response, report on the nowcasts.
FORECAST_REFRESH_KEY = "forecast-refresh"


def _collect_flex_config(
    asset_or_sensor: Asset | Sensor,
    scheduler_class: Type[Scheduler],
    start: datetime,
    end: datetime,
    flex_context: dict | list | None,
    flex_model: list | dict | None = None,
) -> Scheduler:
    """Set up a scheduler and let it merge the passed flex config with the one stored on the asset tree, as it does when computing."""
    scheduler = get_scheduler_instance(
        scheduler_class=scheduler_class,
        asset_or_sensor=asset_or_sensor,
        scheduler_params=dict(
            start=start,
            end=end,
            flex_context=deepcopy(flex_context or {}),
            flex_model=deepcopy(flex_model or []),
        ),
    )
    scheduler.collect_flex_config()
    return scheduler


def _inflexible_references(flex_context: dict) -> dict[int, Sensor | SensorReference]:
    """List the inflexible devices of an (effective, serialized) flex-context, top-level and per commodity, each sensor once.

    :returns: Per sensor id, the first reference to it, through which a scheduler reads it.
    :raises ValidationError: If the flex-context is invalid.
    """
    loaded = FlexContextSchema().load(deepcopy(flex_context))
    references: dict[int, Sensor | SensorReference] = {}
    for context in [loaded, *loaded.get("commodity_contexts", [])]:
        for field, _ in INFLEXIBLE_DEVICE_FIELDS:
            for entry in context.get(field) or []:
                sensor = entry.sensor if isinstance(entry, SensorReference) else entry
                references.setdefault(sensor.id, entry)
    return references


def find_inflexible_references(
    asset_or_sensor: Asset | Sensor,
    scheduler_class: Type[Scheduler],
    start: datetime,
    end: datetime,
    flex_context: dict | None,
) -> dict[int, Sensor | SensorReference]:
    """List the inflexible devices in the effective flex-context of a schedule, each sensor once.

    The effective flex-context is the one passed, merged with the one stored on the asset and its ancestors,
    per commodity, as the scheduler itself merges them (see `Scheduler.collect_flex_config`).
    Both top-level inflexible devices and those of each commodity context count.

    :param asset_or_sensor: The asset (or, for a device of a sequential schedule, the sensor) to be scheduled.
    :param scheduler_class: The scheduler that is going to compute the schedule.
    :param start:           Start of the schedule.
    :param end:             End of the schedule.
    :param flex_context:    The (serialized) flex-context passed in the trigger message.
    :returns:               Per sensor id, the first reference to it (a sensor, or a sensor reference with source filters).
    :raises ValidationError: If the effective flex-context is invalid.
    """
    scheduler = _collect_flex_config(
        asset_or_sensor, scheduler_class, start, end, flex_context
    )
    return _inflexible_references(scheduler.flex_context)


def flex_model_reacts(flex_model: list | dict | None) -> bool:
    """Tell whether any device in a (serialized) flex-model reacts, that is, has its ``react`` field set."""
    entries = flex_model if isinstance(flex_model, list) else [flex_model or {}]
    return any(
        isinstance(entry, dict) and entry.get("react") is True for entry in entries
    )


def plan_nowcasts(
    asset: Asset,
    scheduler_class: Type[Scheduler],
    scheduler_kwargs: dict,
    may_nowcast: Callable[[Sensor], bool] | None = None,
) -> tuple[list[int], list[dict[str, Any]] | None]:
    """Decide, when a schedule is triggered, on which inflexible devices its job should record a nowcast first.

    A schedule gets nowcasts only if a device in its effective flex-model (passed, and stored on the asset tree) reacts.

    :param asset:               The asset to be scheduled.
    :param scheduler_class:     The scheduler that is going to compute the schedule.
    :param scheduler_kwargs:    The start, end, flex-context (serialized) and flex-model (partially deserialized) of the trigger.
    :param may_nowcast:         Whether a nowcast may be recorded on a sensor, by default on all of them.
    :returns:                   The ids of the sensors to nowcast, and what is planned per sensor;
                                or no sensors and None, if no device reacts.
    :raises ValidationError:    If the effective flex config is invalid.
    """
    flex_model = scheduler_kwargs.get("flex_model") or []
    if isinstance(flex_model, list):
        flex_model = MultiSensorFlexModelSchema(many=True).dump(flex_model)
    scheduler = _collect_flex_config(
        asset,
        scheduler_class,
        scheduler_kwargs["start"],
        scheduler_kwargs["end"],
        scheduler_kwargs.get("flex_context"),
        flex_model,
    )
    if not flex_model_reacts(scheduler.flex_model):
        return [], None
    sensor_ids, entries = [], []
    for sensor_id, reference in _inflexible_references(scheduler.flex_context).items():
        sensor = (
            reference.sensor if isinstance(reference, SensorReference) else reference
        )
        if may_nowcast is not None and not may_nowcast(sensor):
            entries.append(
                {
                    "sensor": sensor_id,
                    "status": "skipped",
                    "message": "You may not trigger forecasts on this sensor.",
                }
            )
            continue
        entries.append({"sensor": sensor_id, "status": "pending"})
        sensor_ids.append(sensor_id)
    return sensor_ids, entries


def refresh_forecasts_with_nowcasts(
    asset_or_sensor: Asset | Sensor,
    scheduler_class: Type[Scheduler],
    start: datetime,
    end: datetime,
    prior: datetime,
    flex_context: dict | None,
    sensor_ids: list[int],
    dry_run: bool = False,
) -> tuple[list[dict[str, Any]], dict[int, DataSource]]:
    """Record a nowcast on each of the given inflexible devices of a schedule, right before the schedule is computed.

    A sensor that is no longer an inflexible device of the schedule is left alone, as is one without recent measurements.
    Nowcasts are recorded even where they repeat a nowcast on record, so that they are the most recent beliefs as of `prior`.

    :param asset_or_sensor: The asset (or, for a device of a sequential schedule, the sensor) to be scheduled.
    :param scheduler_class: The scheduler that is going to compute the schedule.
    :param start:           Start of the schedule.
    :param end:             End of the schedule.
    :param prior:           The belief time of the schedule, which is also that of the nowcasts.
    :param flex_context:    The (serialized) flex-context of the schedule.
    :param sensor_ids:      The sensors to nowcast, as decided when the schedule was triggered (see `plan_nowcasts`).
    :param dry_run:         If True, record nothing, and say so.
    :returns:               What was done per sensor, and the nowcaster's data source per sensor with a nowcast recorded.
    """
    references = find_inflexible_references(
        asset_or_sensor, scheduler_class, start, end, flex_context
    )
    entries: list[dict[str, Any]] = []
    sources: dict[int, DataSource] = {}
    for sensor_id in sensor_ids:
        entry: dict[str, Any] = {"sensor": sensor_id}
        entries.append(entry)
        reference = references.get(sensor_id)
        if reference is None:
            entry["status"] = "skipped"
            entry["message"] = (
                "This sensor is not an inflexible device of the schedule (anymore)."
            )
            continue
        if dry_run:
            entry["status"] = "skipped"
            entry["message"] = "Nothing is recorded on a dry run."
            continue
        sensor = (
            reference.sensor if isinstance(reference, SensorReference) else reference
        )
        nowcaster = PersistenceNowcaster(sensor)
        try:
            bdf, message = nowcaster.nowcast(reference, start=start, prior=prior)
        except ValueError as exc:
            current_app.logger.warning(
                f"Could not nowcast sensor {sensor_id} before scheduling: {exc}"
            )
            bdf, message = None, f"The nowcast failed: {exc}"
        entry["message"] = message
        if bdf is None:
            entry["status"] = "skipped"
            continue
        save_generator_results(
            [
                {
                    "sensor": sensor,
                    "data": bdf,
                    "save_even_if_unchanged": bdf.index.get_level_values(
                        "event_start"
                    ).unique(),
                }
            ]
        )
        entry["status"] = "recorded"
        entry["source"] = nowcaster.data_source.id
        entry["until"] = bdf.event_ends.max().isoformat()
        sources[sensor_id] = nowcaster.data_source
    return entries, sources


def let_scheduler_read_nowcasts(
    scheduler: Scheduler, nowcast_sources: dict[int, DataSource]
) -> bool:
    """Have the scheduler read the nowcasts on its inflexible devices, whatever source filters their references use.

    A nowcast refines the very forecast that the reference selects, so it takes precedence over it for the events it covers.
    Without source filters, it would anyway, being the most recent belief;
    with them, it might not pass the filters (for instance, a ``sources`` filter listing only the sources of posted forecasts).
    Each inflexible device with a nowcast therefore reads through a copy of its reference that names the nowcaster's source as overriding.

    :returns: Whether the scheduler lists its inflexible devices in a way this can work with (a device inventory, see `StorageScheduler`).
    """
    if not scheduler.config_deserialized:
        scheduler.deserialize_config()
    inventory = getattr(scheduler, "device_inventory", None)
    if inventory is None:
        return False
    for device in inventory.inflexible_devices:
        source = nowcast_sources.get(device.sensor_id)
        if source is None:
            continue
        reference = device.sensor_reference or SensorReference(
            sensor=device.power_sensor
        )
        device.sensor_reference = replace(reference, overriding_sources=[source])
    return True
