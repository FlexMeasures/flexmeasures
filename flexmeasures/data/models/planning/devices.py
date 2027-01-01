"""Typed device tracking for schedulers.

Multi-device flex-models describe several kinds of entries (schedulable devices,
stock-only entries carrying SoC parameters for a shared stock,
group entries carrying constraints on the aggregate power of a set of member devices,
and — in the future — converter ports). Historically, each scheduling feature re-derived
an entry's kind from the raw dicts and kept parallel lists aligned by integer position,
which is where several alignment bugs crept in.

This module classifies every entry exactly once, right after flex-config
deserialization, into a :class:`DeviceInventory`: the single source of truth for

- which entries are schedulable devices, and their canonical solver indices,
- which entries only carry SoC parameters for a shared stock (stock-only entries),
- which entries are group entries, and which devices belong to each group,
- which entries are ignored, as they name nothing to record a schedule on, or are a group of only such entries,
- the inflexible devices from the flex-context, in canonical solver order, and
- the stock groups (devices sharing a state-of-charge sensor).

The raw (deserialized) flex-model dicts are kept as-is on each :class:`FlexDevice`,
so downstream code and new flex-model fields need no dataclass changes.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum
from functools import cached_property
from typing import Any

from marshmallow import ValidationError

from flexmeasures.data.models.time_series import Sensor
from flexmeasures.data.models.generic_assets import GenericAsset as Asset
from flexmeasures.utils.unit_utils import parse_share

#: The flex-context keys (as stored/passed, i.e. with hyphens) that together define
#: the inflexible devices. They form one field family: the deprecated key must not
#: be mixed with the newer sign-explicit keys in a single flex-context, and a
#: definition of any of them shadows definitions from other sources (e.g. an
#: ancestor asset's flex-context) for the whole family.
INFLEXIBLE_DEVICE_KEYS = (
    "inflexible-device-sensors",
    "inflexible-consumption",
    "inflexible-production",
)

#: The same field family as deserialized (with underscores), in canonical order,
#: together with the sign convention of each field's data: True means positive
#: values denote consumption, False means positive values denote production, and
#: None means the sign convention is read from each sensor's
#: ``consumption_is_positive`` attribute (the deprecated field's behavior).
INFLEXIBLE_DEVICE_FIELDS: tuple[tuple[str, bool | None], ...] = (
    ("inflexible_device_sensors", None),
    ("inflexible_consumption", True),
    ("inflexible_production", False),
)


class DeviceRole(Enum):
    """The role a flex-model (or flex-context) entry plays in the scheduling problem.

    Converter ports (the commodity ports of a multi-commodity converter,
    such as a CHP unit) are DEVICE entries carrying a ``coupling`` field;
    see :attr:`DeviceInventory.coupling_groups`.
    GROUP entries constrain the aggregate power of a set of member devices.
    """

    #: A schedulable flexible device (usually with a power sensor).
    DEVICE = "device"
    #: An entry carrying SoC parameters for a shared stock; not itself scheduled.
    STOCK_ONLY = "stock-only"
    #: An entry constraining the aggregate power of a set of member devices; not itself scheduled.
    GROUP = "group"
    #: An inflexible device from the flex-context (scheduled with a fixed profile).
    INFLEXIBLE = "inflexible"
    #: An entry that is not a device, as it names nothing to record a schedule on (see :func:`_classify_ignored_entry`),
    #: or a group whose members are all ignored; left out of the problem.
    IGNORED = "ignored"


@dataclass
class FlexDevice:
    """A single classified flex-model (or flex-context) entry.

    Note that ``flex_model`` references the original deserialized dict (it is not a
    copy); code that mutates per-device parameters should work on copies.
    """

    role: DeviceRole
    #: Canonical solver device index; None for entries that are not scheduled themselves (stock-only, group and ignored entries).
    index: int | None
    #: The deserialized flex-model entry (with underscore keys). Set for flexible,
    #: stock-only, group and flex-model-sourced inflexible entries; None only for the
    #: flat-list inflexible devices that come from the flex-context.
    flex_model: dict | None
    #: The device's power sensor, resolved from the entry's top-level "sensor" key, else from a nested consumption/production output reference.
    #: None for entries that reference no power sensor at all (e.g. asset-only entries).
    power_sensor: Sensor | None
    #: The device's asset, resolved from the power sensor or the entry's "asset" key.
    asset: Asset | None
    commodity: str = "electricity"
    #: Key of the stock this device draws from: the id of its state-of-charge sensor, or a unique negative synthetic key for devices without one.
    #: None for inflexible devices.
    stock_key: int | None = None
    #: Name of the coupling group this device belongs to (converter ports of one converter share a coupling name).
    #: None for uncoupled devices.
    coupling: str | None = None
    #: Signed internal coupling coefficient: positive for input (consuming) ports, negative for output (producing) ports.
    #: Meaningless (1.0) for uncoupled devices.
    coupling_coefficient: float = 1.0
    #: For inflexible devices: whether positive sensor values mean consumption,
    #: as determined by the flex-context field the device was listed under
    #: (``inflexible-consumption`` → True, ``inflexible-production`` → False).
    #: None means the sign convention is read from the sensor's
    #: ``consumption_is_positive`` attribute (deprecated ``inflexible-device-sensors``).
    consumption_is_positive: bool | None = None
    #: For inflexible devices given as a sensor reference with source filters:
    #: the SensorReference (a schema-layer object, hence untyped here); None otherwise.
    sensor_reference: Any | None = None

    @property
    def sensor_id(self) -> int | None:
        if self.power_sensor is not None:
            return getattr(self.power_sensor, "id", None)
        return None

    @property
    def state_of_charge(self) -> Any:
        # A flex-model entry always has a dict; this None check is a precaution for inflexible devices, which have no flex-model entry.
        if self.flex_model is None:
            return None
        return self.flex_model.get("state_of_charge")

    @property
    def consumption_sensor(self) -> Sensor | None:
        return _resolve_output_sensor(self.flex_model, "consumption")

    @property
    def production_sensor(self) -> Sensor | None:
        return _resolve_output_sensor(self.flex_model, "production")

    @property
    def group_shares(self) -> dict[tuple[str, int], float]:
        """The key of each group this entry belongs to (via its "group" field), with the share of its power that counts there.

        Every kind of entry that can join a group carries its groups inside
        ``flex_model["group"]`` (including flex-model-sourced inflexible devices).
        Flat-list inflexible devices from the flex-context have no flex-model entry, so
        they never belong to a group.
        """
        return resolve_group_shares(self.flex_model)


def _resolve_output_sensor(flex_model: dict | None, output_field: str) -> Sensor | None:
    """Resolve the sensor of a nested consumption/production output reference."""
    if flex_model is None:
        return None
    output_ref = flex_model.get(output_field)
    if isinstance(output_ref, dict):
        output_sensor = output_ref.get("sensor")
        if isinstance(output_sensor, Sensor):
            return output_sensor
        # Tolerate SensorReference-like objects without importing schema modules.
        if isinstance(getattr(output_sensor, "sensor", None), Sensor):
            return output_sensor.sensor
    return None


def _resolve_power_sensor(flex_model: dict) -> Sensor | None:
    """Resolve a flex-model entry's power sensor.

    The top-level "sensor" key takes precedence. Devices that reference their power
    sensor only via a nested output reference (e.g. ``{"consumption": {"sensor": N}}``)
    resolve to that output sensor, so they are recognized as schedulable devices
    (rather than being misclassified as stock-only entries and silently dropped).
    """
    sensor = flex_model.get("sensor")
    if sensor is not None:
        return sensor
    for output_field in ("consumption", "production"):
        output_sensor = _resolve_output_sensor(flex_model, output_field)
        if output_sensor is not None:
            return output_sensor
    return None


def _resolve_stock_key(state_of_charge: Any) -> int | None:
    """Resolve a state-of-charge reference to a stock key (the SoC sensor id).

    Only a sensor reference can link devices into a shared stock. A
    state-of-charge given as a value or time series (e.g. a list of timed values)
    resolves to None: the device keeps a stock of its own.
    """
    if state_of_charge is None:
        return None
    if hasattr(state_of_charge, "id"):
        return state_of_charge.id
    key = state_of_charge
    if isinstance(state_of_charge, dict) and "sensor" in state_of_charge:
        sensor = state_of_charge["sensor"]
        key = sensor.id if hasattr(sensor, "id") else sensor
    try:
        hash(key)
    except TypeError:
        return None
    return key


def _is_zero_capacity(value: Any) -> bool:
    """Return True if the capacity value is numerically zero."""
    if value is None:
        return False
    # Pint quantities expose ``magnitude``.
    magnitude = getattr(value, "magnitude", value)
    try:
        return math.isclose(float(magnitude), 0.0, abs_tol=1e-08)
    except (TypeError, ValueError):
        return False


def _resolve_coupling_coefficient(flex_model: dict) -> float:
    """Resolve a coupled device's internal signed coupling coefficient.

    Coupling coefficients in flex-models are user-facing positive magnitudes.
    The internal sign is inferred from which directional capacity allows flow
    (mirroring how a missing directional site/device capacity defaults to zero):

    - only a (non-zero) ``consumption_capacity`` flows: an input device, internally positive coefficient.
    - only a (non-zero) ``production_capacity`` flows: an output device, internally negative coefficient.

    The unspecified direction is assumed to be zero,
    so the user no longer needs to set the opposite direction to a fixed 0 (though doing so still works).
    """
    coefficient = abs(float(flex_model.get("coupling_coefficient", 1.0)))
    consumption = flex_model.get("consumption_capacity")
    production = flex_model.get("production_capacity")
    consumption_flows = consumption is not None and not _is_zero_capacity(consumption)
    production_flows = production is not None and not _is_zero_capacity(production)
    consumption_blocked = _is_zero_capacity(consumption)
    production_blocked = _is_zero_capacity(production)
    # A direction is active if it flows itself,
    # or if the opposite direction is explicitly pinned to zero (the legacy way of marking a direction).
    consumption_active = consumption_flows or production_blocked
    production_active = production_flows or consumption_blocked
    if production_active and not consumption_active:
        # Output (producing) device -> internally negative coefficient.
        coefficient = -coefficient
    return coefficient


def _ref_id(value: Any) -> int | None:
    """Return the id of a sensor/asset reference, which may be a model object or a raw id."""
    if value is None:
        return None
    return value.id if hasattr(value, "id") else value


def resolve_group_reference(group: Any | None) -> tuple[str, int] | None:
    """Return a normalized ("sensor", id) or ("asset", id) key for a "group" reference, or None.

    The reference may be a ``{"sensor": ...}``/``{"asset": ...}`` dict (as produced by
    :class:`~flexmeasures.data.schemas.scheduling.groups.GroupReferenceSchema`, used by
    flex-model entries' ``group`` field), or -- for backwards compatibility -- a raw
    sensor id/object.
    """
    if not group:
        return None
    if isinstance(group, dict):
        group_sensor_id = _ref_id(group.get("sensor"))
        group_asset_id = _ref_id(group.get("asset"))
    else:
        # Backwards compatibility: a raw sensor id/object.
        group_sensor_id = _ref_id(group)
        group_asset_id = None
    if group_sensor_id is not None:
        return ("sensor", group_sensor_id)
    if group_asset_id is not None:
        return ("asset", group_asset_id)
    return None


def resolve_group_shares(flex_model: dict | None) -> dict[tuple[str, int], float]:
    """Return a normalized ("sensor", id) or ("asset", id) key for each group a flex-model entry's "group" field references, with the entry's share in it.

    The field holds one reference, or a list of them for an entry that belongs to several groups.
    A reference without a ``share`` counts in full.
    The flex-model may be deserialized or as stored, with a share such as "1/3".
    The result is empty for an entry that belongs to no group.

    >>> resolve_group_shares({"group": {"asset": 7}})
    {('asset', 7): 1.0}
    >>> resolve_group_shares({"group": [{"asset": 7, "share": 0.5}, {"asset": 8, "share": 0.5}]})
    {('asset', 7): 0.5, ('asset', 8): 0.5}
    """
    if flex_model is None:
        return {}
    group = flex_model.get("group")
    shares: dict[tuple[str, int], float] = {}
    for reference in group if isinstance(group, list) else [group]:
        key = resolve_group_reference(reference)
        if key is None:
            continue
        share = reference.get("share") if isinstance(reference, dict) else None
        shares[key] = 1.0 if share is None else float(parse_share(share))
    return shares


def group_key_label(group_key: tuple[str, int]) -> str:
    """Return a human-readable label for a group key, for use in error messages."""
    kind, gid = group_key
    return f"{kind} {gid}"


def _join_labels(group_keys) -> str:
    """Return the labels of several group keys, for use in error messages."""
    return ", ".join(group_key_label(key) for key in group_keys)


def _match_own_group_key(
    flex_model: dict, referenced_group_keys: set[tuple[str, int]]
) -> tuple[str, int] | None:
    """Return the group key under which this entry is referenced as a group, if any.

    An entry is a group entry when its own "sensor" matches the sensor referenced by
    another entry's "group" field, or when its own "asset" matches the asset referenced
    by another entry's "group" field.

    :raises ValueError: When an asset-referenced group entry also carries a "sensor" field.
    """
    own_sensor_id = _ref_id(flex_model.get("sensor"))
    if own_sensor_id is not None and ("sensor", own_sensor_id) in referenced_group_keys:
        return ("sensor", own_sensor_id)
    own_asset_id = _ref_id(flex_model.get("asset"))
    if own_asset_id is not None and ("asset", own_asset_id) in referenced_group_keys:
        if own_sensor_id is not None:
            raise ValueError(
                f"Group entry for asset {own_asset_id} is referenced by asset,"
                " but also carries a 'sensor' field;"
                " an asset-referenced group entry must not define its own power sensor."
            )
        return ("asset", own_asset_id)
    return None


def _collect_referenced_group_keys(
    flex_model_list: list[dict], is_single_sensor_mode: bool
) -> set[tuple[str, int]]:
    """Collect the group keys referenced by entries' "group" fields.

    :raises ValueError: When a single-sensor flex-model carries a "group" field
                        (groups are only supported in multi-device mode).
    """
    if is_single_sensor_mode:
        if any(isinstance(fm, dict) and fm.get("group") for fm in flex_model_list):
            raise ValueError(
                "The 'group' field is only supported in multi-device flex-models."
            )
        return set()
    referenced_group_keys: set[tuple[str, int]] = set()
    for fm in flex_model_list:
        referenced_group_keys.update(resolve_group_shares(fm))
    return referenced_group_keys


def _classify_group_entry(inventory: DeviceInventory, fm: dict) -> bool:
    """Classify a flex-model entry as a group entry, if its own sensor/asset is referenced as a group.

    Group entries are not schedulable devices;
    they carry constraints on the summed power of their member devices,
    so they must be classified before their power sensor or output sensors could make them pass for devices.

    :returns: True if the entry was classified (and registered) as a group entry.
    """
    if inventory.is_single_sensor_mode:
        return False
    own_group_key = _match_own_group_key(fm, inventory.referenced_group_keys)
    if own_group_key is None:
        return False
    own_sensor = fm.get("sensor")
    entry = FlexDevice(
        role=DeviceRole.GROUP,
        index=None,
        flex_model=fm,
        power_sensor=own_sensor if isinstance(own_sensor, Sensor) else None,
        asset=(own_sensor.asset if isinstance(own_sensor, Sensor) else fm.get("asset")),
    )
    inventory.entries.append(entry)
    inventory.group_entries[own_group_key] = fm
    return True


def _classify_ignored_entry(inventory: DeviceInventory, fm: dict) -> bool:
    """Classify a flex-model entry as ignored, if it has nothing to record a schedule on, so that it cannot be a device.

    Such an entry only has settings, such as a ``power-capacity`` stored on an asset that is not a device,
    or the limits of a group none of whose members take part in the schedule.
    Scheduling it would make up a device that other devices would then be planned around.

    A port of a converter does count as a device without recording anything, as the converter's other ports depend on it.
    In single-sensor mode, the schedule is recorded on the scheduler's target sensor, which the entry does not name.

    :returns: True if the entry was classified (and registered) as ignored.
    """
    if (
        inventory.is_single_sensor_mode
        or _resolve_power_sensor(fm) is not None
        or fm.get("state_of_charge") is not None
        or fm.get("coupling") is not None
    ):
        return False
    inventory.entries.append(
        FlexDevice(
            role=DeviceRole.IGNORED,
            index=None,
            flex_model=fm,
            power_sensor=None,
            asset=fm.get("asset"),
        )
    )
    return True


def _classify_flex_model_inflexible_entry(fm: dict) -> "FlexDevice | None":
    """Classify a flex-model entry that declares an inflexible device, or return None.

    An inflexible device is declared by a single ``inflexible-consumption`` or ``inflexible-production`` sensor reference on its own flex-model entry,
    typically the flex-model of the inflexible device's asset.
    Its fixed power is accounted for but not scheduled;
    its group membership (if any) is read from its own ``group`` field, exactly like a flexible member.
    Schema validation guarantees at most one of the two fields is present,
    and that the entry carries no schedulable-device fields.

    The returned device's ``index`` is None;
    it is assigned into the inflexible tail (after the flexible devices) once their count is known.
    """
    for field_name, consumption_is_positive in (
        ("inflexible_consumption", True),
        ("inflexible_production", False),
    ):
        entry_ref = fm.get(field_name)
        if entry_ref is None:
            continue
        # Tolerate SensorReference-like objects (with a `.sensor`) and plain Sensors.
        reference_sensor = getattr(entry_ref, "sensor", None)
        if reference_sensor is not None:
            sensor, sensor_reference = reference_sensor, entry_ref
        else:
            sensor, sensor_reference = entry_ref, None
        return FlexDevice(
            role=DeviceRole.INFLEXIBLE,
            index=None,
            flex_model=fm,
            power_sensor=sensor,
            asset=(getattr(sensor, "asset", None) or fm.get("asset")),
            commodity=fm.get("commodity", "electricity"),
            consumption_is_positive=consumption_is_positive,
            sensor_reference=sensor_reference,
        )
    return None


def _register_flex_model_inflexible(
    inventory: DeviceInventory,
    pending: list,
    fm: dict,
    is_single_sensor_mode: bool,
) -> bool:
    """Classify and register a flex-model inflexible-device entry, if this is one.

    Inflexible-device fields need a multi-device flex-model, so a single-sensor flex-model
    that declares one is rejected (rather than being silently scheduled as a normal device),
    mirroring how the ``group`` field is handled.
    The registered device is appended to ``inventory.entries`` now,
    and to ``pending`` for index assignment into the inflexible tail once the flexible-device count is known.

    :returns: True if the entry was an inflexible device (and got registered).
    :raises ValueError: When a single-sensor flex-model declares an inflexible device.
    """
    device = _classify_flex_model_inflexible_entry(fm)
    if device is None:
        return False
    if is_single_sensor_mode:
        raise ValueError(
            "The 'inflexible-consumption'/'inflexible-production' fields are only"
            " supported in multi-device flex-models."
        )
    inventory.entries.append(device)
    pending.append(device)
    return True


#: Flex-model fields that make a device entry (with a state-of-charge sensor)
#: also carry the SoC parameters of its stock.
SOC_PARAM_FIELDS = ("soc_at_start", "soc_min", "soc_max", "soc_targets")


@dataclass
class DeviceInventory:
    """All devices of a scheduling problem, classified once, in canonical solver order.

    The canonical device enumeration is:

    1. flexible devices (flex-model entries with role DEVICE), in flex-model order,
    2. inflexible devices declared in the flex-model (as their own asset), in
       flex-model order,
    3. electricity inflexible devices from the flex-context: the electricity
       commodity context when one is listed, otherwise the top-level fields,
       in order,
    4. each other commodity context's inflexible devices, in the order the
       commodity contexts are given.

    Within each context, inflexible devices are enumerated per field in
    INFLEXIBLE_DEVICE_FIELDS order (the deprecated ``inflexible-device-sensors``
    first, then ``inflexible-consumption``, then ``inflexible-production``), each
    field's entries in the order they are given.

    This is the one enumeration both `_prepare()` and the result mapping rely on,
    so they cannot drift apart.
    """

    #: All flex-model entries, in their original order (including stock-only entries).
    entries: list[FlexDevice] = field(default_factory=list)
    #: The schedulable devices; ``devices[d].index == d``.
    devices: list[FlexDevice] = field(default_factory=list)
    #: The inflexible devices (flex-model-declared and flex-context), with indices following the devices.
    inflexible_devices: list[FlexDevice] = field(default_factory=list)
    #: SoC parameters per stock key. Keys are shared with :attr:`stock_groups`.
    stock_entries: dict[int, dict] = field(default_factory=dict)
    #: Group entries (raw flex-model dicts) per group key: ("sensor", id) or ("asset", id).
    group_entries: dict[tuple[str, int], dict] = field(default_factory=dict)
    #: The group keys referenced by entries' "group" fields (used to detect dangling references).
    referenced_group_keys: set[tuple[str, int]] = field(default_factory=set)
    is_single_sensor_mode: bool = False

    @classmethod
    def from_flex_config(
        cls,
        flex_model: list[dict] | dict,
        flex_context: dict | None = None,
        sensor: Sensor | None = None,
    ) -> "DeviceInventory":
        """Classify a deserialized flex-model (and flex-context) into an inventory.

        :param flex_model: The deserialized flex-model: a dict (single-sensor mode,
                           in which case ``sensor`` is the device's power sensor)
                           or a list of entry dicts (multi-device mode).
        :param flex_context: The deserialized flex-context, used for the inflexible
                             devices (top-level and per commodity context).
        :param sensor: The scheduler's target sensor (single-sensor mode only).
        """
        flex_context = flex_context or {}
        is_single_sensor_mode = not isinstance(flex_model, list)
        flex_model_list = [flex_model] if is_single_sensor_mode else flex_model

        inventory = cls(is_single_sensor_mode=is_single_sensor_mode)

        # Collect the group keys referenced by flex-model entries' "group" fields; the
        # entries whose own sensor/asset matches a referenced key are classified as group
        # entries below. Flex-model-sourced inflexible devices carry their "group" the
        # same way, so this one scan covers them too.
        inventory.referenced_group_keys = _collect_referenced_group_keys(
            flex_model_list, is_single_sensor_mode
        )

        # One counter yields the synthetic stock keys for devices without a
        # state-of-charge sensor, so stock_entries and stock_groups always share keys.
        synthetic_stock_key = -len(flex_model_list)

        def register_stock_params(stock_key: int, fm: dict) -> None:
            """Register the flex-model entry holding a stock's SoC parameters, failing fast on conflicts."""
            existing = inventory.stock_entries.get(stock_key)
            if existing is not None and existing is not fm:
                raise ValidationError(
                    f"Multiple flex-model entries define state-of-charge parameters for the same stock"
                    f" (state-of-charge sensor {stock_key}). Please define them on a single entry."
                )
            inventory.stock_entries[stock_key] = fm

        # Inflexible devices declared in the flex-model (as their own asset), collected
        # here and assigned indices in the inflexible tail once the flexible-device count
        # is known (see below).
        pending_inflexible: list[FlexDevice] = []

        for fm in flex_model_list:
            # Group entry (multi-device mode only): this entry's own sensor/asset is
            # the aggregate sensor/asset referenced by another entry's "group" field.
            if _classify_group_entry(inventory, fm):
                continue

            # Inflexible-device entry (multi-device mode only): declares a single
            # inflexible-consumption/production reference, so it is an inflexible device
            # (fixed power), not a schedulable one. Classify before the device logic so
            # its power sensor doesn't make it pass for a schedulable device.
            # An entry with only settings is not a device at all, and is left out.
            if _register_flex_model_inflexible(
                inventory, pending_inflexible, fm, is_single_sensor_mode
            ) or _classify_ignored_entry(inventory, fm):
                continue

            if is_single_sensor_mode:
                power_sensor = sensor
            else:
                power_sensor = _resolve_power_sensor(fm)
            state_of_charge = fm.get("state_of_charge")
            stock_key = _resolve_stock_key(state_of_charge)

            # Stock-only entry: SoC parameters for a shared stock, but no power sensor
            # (only in multi-device mode; in single-sensor mode the power sensor is the
            # scheduler's target sensor rather than a flex-model field).
            if (
                not is_single_sensor_mode
                and power_sensor is None
                and state_of_charge is not None
            ):
                if stock_key is None:
                    stock_key = synthetic_stock_key
                    synthetic_stock_key += 1
                entry = FlexDevice(
                    role=DeviceRole.STOCK_ONLY,
                    index=None,
                    flex_model=fm,
                    power_sensor=None,
                    asset=fm.get("asset"),
                    stock_key=stock_key,
                )
                inventory.entries.append(entry)
                register_stock_params(stock_key, fm)
                continue

            # Device entry.
            if stock_key is None:
                stock_key = synthetic_stock_key
                synthetic_stock_key += 1
                # A device without a state-of-charge *sensor* (it may still define a
                # state of charge as a value or time series) keeps its own SoC
                # parameters, under its synthetic stock key.
                register_stock_params(stock_key, fm)
            elif any(param in fm for param in SOC_PARAM_FIELDS):
                # A device entry may also carry the SoC parameters of its stock itself,
                # as long as only one entry per stock does.
                register_stock_params(stock_key, fm)

            device = FlexDevice(
                role=DeviceRole.DEVICE,
                index=len(inventory.devices),
                flex_model=fm,
                power_sensor=power_sensor,
                asset=(
                    power_sensor.asset if power_sensor is not None else fm.get("asset")
                ),
                commodity=fm.get("commodity", "electricity"),
                stock_key=stock_key,
                coupling=fm.get("coupling"),
                coupling_coefficient=_resolve_coupling_coefficient(fm),
            )
            inventory.entries.append(device)
            inventory.devices.append(device)

        # Inflexible devices, in canonical order: those declared in the flex-model (in
        # flex-model order) first, then the flat flex-context lists -- top-level
        # (electricity) sensors, then each commodity context's own sensors, in context
        # order (per-field in INFLEXIBLE_DEVICE_FIELDS order within each).
        index = len(inventory.devices)
        for device in pending_inflexible:
            device.index = index
            inventory.inflexible_devices.append(device)
            index += 1
        commodity_contexts = flex_context.get("commodity_contexts", [])
        lists_electricity = any(
            context.get("commodity") == "electricity" for context in commodity_contexts
        )
        # Top-level inflexible devices describe electricity. When an electricity
        # commodity context is listed, only that entry counts (see merge_flex_contexts
        # and GH-2848); otherwise the top level serves as the electricity context.
        if lists_electricity:
            for commodity_context in commodity_contexts:
                index = inventory._register_inflexible_devices(
                    commodity_context, commodity_context["commodity"], index
                )
        else:
            index = inventory._register_inflexible_devices(
                flex_context, "electricity", index
            )
            for commodity_context in commodity_contexts:
                index = inventory._register_inflexible_devices(
                    commodity_context, commodity_context["commodity"], index
                )

        assert all(
            device.index == d for d, device in enumerate(inventory.devices)
        ), "Device indices must match their position among the schedulable devices."
        assert all(
            device.index == len(inventory.devices) + i
            for i, device in enumerate(inventory.inflexible_devices)
        ), "Inflexible device indices must follow the flexible devices contiguously."
        inventory._ignore_groups_without_devices()
        inventory._refuse_unsupported_group_overlaps()
        return inventory

    def _ignore_groups_without_devices(self) -> None:
        """Also ignore the groups whose members are all ignored, and in turn the groups with only such groups as members.

        For instance, a phase of the connection with only a hub on it, which has no devices itself.
        Such a group may name an output sensor: having members, it is known to be a group, rather than a device.
        """
        found_one = True
        while found_one:
            found_one = False
            for key, fm in list(self.group_entries.items()):
                members = [
                    entry
                    for entry in self.entries
                    if key in resolve_group_shares(entry.flex_model)
                ]
                if any(member.role is not DeviceRole.IGNORED for member in members):
                    continue
                group = next(entry for entry in self.entries if entry.flex_model is fm)
                group.role = DeviceRole.IGNORED
                del self.group_entries[key]
                self.referenced_group_keys.discard(key)
                found_one = True

    def _refuse_unsupported_group_overlaps(self) -> None:
        """Refuse what is not supported (yet) for an entry that belongs to several groups.

        - Its groups may not belong to a group themselves, nor may the entry be a group itself:
          with groups that both overlap and nest, a device's power could count towards the same group more than once.
        - Its groups may not have breach-priced limits if it reacts to deviations.
          The curve that says how far a group pays to go past such a limit (see ``StorageScheduler._group_curves``) looks at one group at a time,
          while a device in several groups goes past a limit only where that pays for the breaches in all of them.

        :raises ValidationError: When an entry in several groups runs into one of these.
        """
        for key, entry in self.group_entries.items():
            groups = resolve_group_shares(entry)
            if len(groups) > 1:
                raise ValidationError(
                    f"The group on {group_key_label(key)} belongs to several groups itself ({_join_labels(groups)}), which is not supported."
                    " Only a device can belong to several groups, so set the `group` field of the group's devices instead.",
                    field_name="group",
                )
        for device in (*self.devices, *self.inflexible_devices):
            groups = device.group_shares
            if len(groups) < 2:
                continue
            name = (
                f"sensor {device.sensor_id}"
                if device.sensor_id is not None
                else f"asset {device.asset.id}"
            )
            for key in groups:
                entry = self.group_entries.get(key)
                parents = resolve_group_shares(entry)
                if parents:
                    raise ValidationError(
                        f"The device on {name} belongs to several groups ({_join_labels(groups)}), of which {group_key_label(key)} belongs to a group itself ({_join_labels(parents)})."
                        " A device can only belong to several groups if none of them belongs to another group.",
                        field_name="group",
                    )
                breach_priced = [
                    capacity.replace("_", "-")
                    for capacity in ("consumption_capacity", "production_capacity")
                    if (entry or {}).get(capacity) is not None
                ]
                if breach_priced and (device.flex_model or {}).get("react"):
                    raise ValidationError(
                        f"The device on {name} sets `react` and belongs to several groups ({_join_labels(groups)}), of which {group_key_label(key)} has a breach-priced limit (its {' and '.join(breach_priced)})."
                        " How far such a group should give way to a reaction is not worked out yet for devices in several groups."
                        " Limit the group with a `power-capacity` only, or leave out the device's `react`.",
                        field_name="group",
                    )

    def _register_inflexible_devices(
        self, context: dict, commodity: str, index: int
    ) -> int:
        """Register one (commodity) context's inflexible devices, in canonical field order.

        Entries of the newer sign-explicit fields are either plain Sensors or
        SensorReference objects (carrying source filters); the underlying sensor
        becomes the device's power sensor either way.
        """
        for field_name, consumption_is_positive in INFLEXIBLE_DEVICE_FIELDS:
            for entry in context.get(field_name, []):
                # Tolerate SensorReference-like objects without importing schema
                # modules (and plain sensor stand-ins, as some unit tests use).
                reference_sensor = getattr(entry, "sensor", None)
                if reference_sensor is not None:
                    sensor, sensor_reference = reference_sensor, entry
                else:
                    sensor, sensor_reference = entry, None
                self.inflexible_devices.append(
                    FlexDevice(
                        role=DeviceRole.INFLEXIBLE,
                        index=index,
                        flex_model=None,
                        power_sensor=sensor,
                        asset=getattr(sensor, "asset", None),
                        commodity=commodity,
                        consumption_is_positive=consumption_is_positive,
                        sensor_reference=sensor_reference,
                    )
                )
                index += 1
        return index

    @property
    def ignored_entries(self) -> list[FlexDevice]:
        """The entries left out of the scheduling problem, as they name nothing to record a schedule on, or are a group without devices."""
        return [entry for entry in self.entries if entry.role is DeviceRole.IGNORED]

    @property
    def num_flexible(self) -> int:
        """The number of schedulable (flexible) devices."""
        return len(self.devices)

    @property
    def num_scheduled(self) -> int:
        """The number of devices in the optimization problem (flexible + inflexible)."""
        return len(self.devices) + len(self.inflexible_devices)

    def by_index(self, d: int) -> FlexDevice:
        """Return the device with canonical solver index ``d`` (flexible or inflexible)."""
        if d < len(self.devices):
            return self.devices[d]
        return self.inflexible_devices[d - len(self.devices)]

    def by_sensor_id(self, sensor_id: int) -> list[FlexDevice]:
        """Return the flexible devices whose power sensor has the given id."""
        return [device for device in self.devices if device.sensor_id == sensor_id]

    def scheduled_devices_by_sensor_id(self, sensor_id: int) -> list[FlexDevice]:
        """Return all devices (flexible and inflexible) whose power sensor has the given id.

        Unlike :meth:`by_sensor_id`, this includes inflexible (fixed-power) devices,
        so a commitment scoped to a sensor list can bind an inflexible device's flow too.
        """
        return [
            device
            for device in (*self.devices, *self.inflexible_devices)
            if device.sensor_id == sensor_id
        ]

    @cached_property
    def stock_groups(self) -> dict[int, list[int]]:
        """Map each stock key to the indices of the devices drawing from that stock.

        Devices sharing a state-of-charge sensor are grouped together; devices without
        one form singleton groups under their synthetic (negative) stock key.
        """
        groups: dict[int, list[int]] = {}
        for device in self.devices:
            groups.setdefault(device.stock_key, []).append(device.index)
        return groups

    def stock_params(self, stock_key: int) -> dict | None:
        """Return the flex-model entry holding the SoC parameters of the given stock."""
        return self.stock_entries.get(stock_key)

    def stock_constraint_device(self, stock_key: int) -> int | None:
        """Return the device that applies the given stock's SoC constraints.

        Hard SoC constraints (and the device-indexed remains of softened ones) land on
        the first device of the stock group, whose stock represents the group's stock
        in the solver. Use :attr:`stock_groups` to look up all member devices instead.
        """
        group_devices = self.stock_groups.get(stock_key)
        return group_devices[0] if group_devices else None

    @cached_property
    def coupling_groups(self) -> dict[str, list[tuple[int, float]]]:
        """Map each coupling-group name to its ports' (device index, signed coefficient) pairs.

        Devices sharing a coupling name are the commodity ports of one converter (e.g. a CHP unit's gas input, heat output and electricity output).
        The optimization model introduces a decision variable ``alpha`` per group per time step,
        and constrains every port by ``P[d] == coeff_d * alpha``.
        The coefficient signs follow the internal convention (see :func:`_resolve_coupling_coefficient`):
        positive for inputs, negative for outputs.
        The result is suitable for passing to ``device_scheduler(coupling_groups=...)``;
        it is empty when no device defines a ``coupling`` field.
        """
        groups: dict[str, list[tuple[int, float]]] = {}
        for device in self.devices:
            if device.coupling is None:
                continue
            groups.setdefault(device.coupling, []).append(
                (device.index, device.coupling_coefficient)
            )
        return groups

    @property
    def group_to_devices(self) -> dict[tuple[str, int], list[int]]:
        """Map each group key to the indices of the (leaf) member devices of that group (see :attr:`group_device_shares`)."""
        return {key: list(shares) for key, shares in self.group_device_shares.items()}

    @cached_property
    def group_device_shares(self) -> dict[tuple[str, int], dict[int, float]]:
        """Map each group key to the (leaf) member devices of that group: their indices, each with the share of its power that counts towards the group.

        Members are the flexible devices *and* the flex-model-declared inflexible
        devices that reference the group. Including the latter is what lets a group's
        intermediate power constraint also account for inflexible (measured) load
        sitting behind the same node. (Flat-list inflexible devices from the
        flex-context have no flex-model entry, so they never belong to a group.)

        Membership is resolved transitively:
        a group entry may itself belong to another group (via its own "group" field),
        in which case its member devices count as members of the outer group, too,
        for their share in the inner group times the inner group's share in the outer one.
        A device may belong to several groups, so groups may overlap without one holding the other
        (but not both overlap and nest, see :meth:`_refuse_unsupported_group_overlaps`).

        :raises ValueError: When group entries reference each other cyclically.
        """
        resolved: dict[tuple[str, int], dict[int, float]] = {}

        def resolve_leaf_devices(
            group_key: tuple[str, int], path: tuple[tuple[str, int], ...] = ()
        ) -> dict[int, float]:
            if group_key in path:
                raise ValueError(
                    f"Cyclic 'group' reference detected involving group "
                    f"{group_key_label(group_key)}."
                )
            if group_key in resolved:
                return resolved[group_key]
            leaves: dict[int, float] = {}
            for device in (*self.devices, *self.inflexible_devices):
                share = device.group_shares.get(group_key)
                if share is not None:
                    leaves[device.index] = share
            # Also resolve members that are themselves groups pointing at this group.
            for other_key, other_entry in self.group_entries.items():
                if other_key == group_key:
                    continue
                group_share = resolve_group_shares(other_entry).get(group_key)
                if group_share is not None:
                    for leaf, share in resolve_leaf_devices(
                        other_key, path + (group_key,)
                    ).items():
                        leaves.setdefault(leaf, share * group_share)
            resolved[group_key] = leaves
            return leaves

        for group_key in self.group_entries:
            resolve_leaf_devices(group_key)
        return resolved

    @cached_property
    def commodity_to_devices(self) -> dict[str, list[int]]:
        """Map each commodity to its device indices, in canonical solver order."""
        mapping: dict[str, list[int]] = {}
        for device in self.devices:
            mapping.setdefault(device.commodity, []).append(device.index)
        # Inflexible devices are electricity by default, so the electricity group
        # exists even when empty.
        mapping.setdefault("electricity", [])
        for device in self.inflexible_devices:
            mapping.setdefault(device.commodity, []).append(device.index)
        return mapping

    @property
    def inflexible_sensors(self) -> list[Sensor]:
        """The inflexible devices' power sensors, in canonical solver order.

        Inflexible devices are constructed from the flex-context's sensors, so their power sensor is always set.
        """
        return [device.power_sensor for device in self.inflexible_devices]

    @property
    def power_sensors(self) -> list[Sensor | None]:
        """The flexible devices' power sensors, by device index."""
        return [device.power_sensor for device in self.devices]

    @property
    def assets(self) -> list[Asset | None]:
        """The flexible devices' assets, by device index."""
        return [device.asset for device in self.devices]

    @property
    def device_flex_models(self) -> list[dict]:
        """The flexible devices' flex-model entries, by device index."""
        return [device.flex_model for device in self.devices]
